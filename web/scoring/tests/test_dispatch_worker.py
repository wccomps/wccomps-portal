"""Exercise the worker queue and SMTP transport against a synthetic loopback relay."""

import asyncio
import os
import ssl
import sys
from datetime import date, timedelta
from email import message_from_bytes, policy
from io import DEFAULT_BUFFER_SIZE
from socket import socketpair

import pytest
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.mail.backends.smtp import EmailBackend
from django.db import OperationalError
from django.db.models import QuerySet
from django.test import override_settings
from django.utils import timezone
from registration.models import Event, EventTeamAssignment, School, Season
from registration.services import set_team_school

from core import heartbeat
from core.models import QueuedTask
from core.queued_tasks import SendScorecardTeam, SyncQuotientMetadata
from core.worker_tasks import WorkerQueueProcessor
from scoring import dispatch_worker
from scoring.dispatch import delivery_action, dispatch_overview, resume_dispatch, scorecard_wire_address
from scoring.models import ScorecardAttempt, ScorecardDelivery, ScorecardDispatch, ScorecardPayload, ScorecardRecipient
from team.models import Team

pytestmark = pytest.mark.django_db(transaction=True)
Status = ScorecardAttempt.Status


class _Relay:
    """Record payloads at DATA separately from the reply observed by the worker."""

    def __init__(self):
        self.port = 0
        self.advertise_auth = True
        self.logins = 0
        self.reject_auth = False
        self.login_arrived = asyncio.Event()
        self.release_login = asyncio.Event()
        self.release_login.set()
        self.data_arrived = asyncio.Event()
        self.release_354 = asyncio.Event()
        self.release_354.set()
        self.message_arrived = asyncio.Event()
        self.release_data = asyncio.Event()
        self.release_data.set()
        self.two_in_data = asyncio.Event()
        self.active_data = 0
        self.peak_data = 0
        self.received = []
        self.senders = []

    async def serve(self, reader, writer):
        async def reply(line):
            writer.write(line + b"\r\n")
            await writer.drain()

        authenticated = False
        address = b""
        try:
            await reply(b"220 fixture ESMTP")
            while line := (await reader.readline()).strip():
                verb, _, arg = line.partition(b" ")
                verb = verb.upper()
                if verb == b"EHLO":
                    await reply(b"250-fixture\r\n250 AUTH PLAIN" if self.advertise_auth else b"250 fixture")
                elif verb == b"AUTH":
                    self.logins += 1
                    self.login_arrived.set()
                    await self.release_login.wait()
                    authenticated = not self.reject_auth
                    await reply(b"235 authenticated" if authenticated else b"535 fixture authentication denied")
                elif verb == b"QUIT":
                    await reply(b"221 goodbye")
                    return
                elif not authenticated:
                    await reply(b"530 authentication required")
                elif verb == b"MAIL":
                    keyword, _, path = arg.partition(b":")
                    assert keyword.upper() == b"FROM"
                    self.senders.append(path.removeprefix(b"<").split(b">", 1)[0])
                    await reply(b"250 sender accepted")
                elif verb == b"RCPT":
                    address = arg.split(b"<", 1)[1].split(b">", 1)[0]
                    refused = address.startswith(b"refused@")
                    await reply(b"550 fixture recipient refused" if refused else b"250 recipient accepted")
                elif verb == b"DATA":
                    if address.startswith(b"before-data@"):
                        return
                    self.data_arrived.set()
                    await self.release_354.wait()
                    await reply(b"354 enter body")
                    lines = []
                    while (body := await reader.readline()) not in (b".\r\n", b""):
                        lines.append(body[1:] if body.startswith(b"..") else body)
                    if not body:
                        return
                    self.received.append((address.decode(), b"".join(lines)))
                    self.message_arrived.set()
                    self.active_data += 1
                    try:
                        self.peak_data = max(self.peak_data, self.active_data)
                        if self.active_data == 2:
                            self.two_in_data.set()
                        await self.release_data.wait()
                    finally:
                        self.active_data -= 1
                    if address.startswith(b"lost-ack@"):
                        return
                    code = b"554 fixture body refused" if address.startswith(b"rejected-data@") else b"250 accepted"
                    await reply(code)
                else:
                    await reply(b"500 unsupported fixture command")
        finally:
            writer.close()
            await writer.wait_closed()


@pytest.fixture
async def relay():
    relay = _Relay()
    server = await asyncio.start_server(relay.serve, host="127.0.0.1", port=0)
    relay.port = server.sockets[0].getsockname()[1]
    with override_settings(
        MAILERS={
            "default": {
                "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
                "OPTIONS": {
                    "host": "127.0.0.1",
                    "port": relay.port,
                    "username": "fixture-mailer",
                    "password": "fixture-only",
                },
            },
        },
        DEFAULT_FROM_EMAIL="scorecards@example.test",
        SCORECARD_SEND_CONCURRENCY=2,
        SCORECARD_SMTP_TIMEOUT=3,
    ):
        async with server:
            yield relay


@pytest.fixture
async def dispatch():
    season = await Season.objects.acreate(year=2031, name="Fixture season")
    event = await Event.objects.acreate(
        season=season, name="Fixture event", event_type="regional", date=date(2031, 3, 1), is_active=True
    )
    return await ScorecardDispatch.objects.acreate(event_id=event.pk)


@sync_to_async
def _queue(dispatch, team_number, *names):
    team = Team.objects.create(team_number=team_number, team_name=f"Example slot {team_number}")
    school = School.for_name(f"Example school {team_number}")
    EventTeamAssignment.objects.create(event_id=dispatch.event_id, team=team, school=school)
    card = ScorecardDelivery.objects.create(
        dispatch=dispatch,
        team=team,
        school=school,
        team_number=team_number,
        school_name=school.name,
    )
    payload = ScorecardPayload.objects.create(
        delivery=card,
        subject=f"Approved {school.name}",
        text_body="Approved private note\n.kept intact",
        html_body="<p>Approved private note</p>",
        pdf_html="<p>Approved private card</p>",
        fingerprint="f" * 64,
    )
    (task,) = QueuedTask.enqueue(SendScorecardTeam(card_id=card.pk))
    card.payload = payload
    card.save(update_fields=["payload"])
    for name in names:
        address = name if "@" in name else f"{name}@example.test"
        contact = ScorecardRecipient.objects.create(
            delivery=card, address=address, address_key=scorecard_wire_address(address)
        )
        ScorecardAttempt.objects.create(
            recipient=contact, payload=payload, task=task, address=address, requested_by="fixture"
        )
    return task


async def _statuses():
    return dict([row async for row in ScorecardAttempt.objects.values_list("address", "status")])


async def test_smtp_submission_outcomes_and_frozen_contents(dispatch, relay, caplog):
    task = await _queue(dispatch, 1, "refused", "before-data", "lost-ack", "rejected-data", "original", "second")
    await ScorecardRecipient.objects.filter(address="original@example.test").aupdate(address="replacement@example.test")
    replacement = await School.objects.acreate(name="Replacement school", name_key="replacement school")
    await EventTeamAssignment.objects.filter(event_id=dispatch.event_id).aupdate(school=replacement)
    await Event.objects.filter(pk=dispatch.event_id).aupdate(is_active=False)
    processor = WorkerQueueProcessor()
    with override_settings(DEFAULT_FROM_EMAIL="corrected-sender@example.test"):
        await processor.process_pending()
    assert await _statuses() == {
        "refused@example.test": Status.FAILED,
        "before-data@example.test": Status.FAILED,
        "lost-ack@example.test": Status.UNKNOWN,
        "rejected-data@example.test": Status.FAILED,
        "original@example.test": Status.ACCEPTED,
        "second@example.test": Status.ACCEPTED,
    }
    assert [address for address, _ in relay.received] == [
        "lost-ack@example.test",
        "rejected-data@example.test",
        "original@example.test",
        "second@example.test",
    ]
    ids = {a.address: a.message_id async for a in ScorecardAttempt.objects.exclude(message_id="")}
    assert len(set(ids.values())) == len(ids) == len(relay.received)
    for address, raw in relay.received:
        message = message_from_bytes(raw, policy=policy.default)
        assert message.get_all("Message-ID") == [ids[address]]
        assert message["To"] == address
        assert message["From"] == "corrected-sender@example.test"
        assert message["Subject"] == "Approved Example school 1"
        assert ".kept intact" in message.get_body(preferencelist=("plain",)).get_content()
        (attachment,) = message.iter_attachments()
        assert attachment.get_filename() == "team-01-scorecard.pdf"
        assert attachment.get_payload(decode=True).startswith(b"%PDF-")
    assert set(relay.senders) == {b"corrected-sender@example.test"}
    assert "Approved private" not in caplog.text
    assert "fixture recipient refused" not in caplog.text
    assert "original@example.test" not in caplog.text
    await task.arefresh_from_db()
    assert task.status == "completed"


async def test_real_queue_bounds_concurrent_team_submissions(dispatch, relay):
    for number in range(1, 5):
        await _queue(dispatch, number, f"school-{number}")
    relay.release_data.clear()
    async with asyncio.TaskGroup() as group:
        group.create_task(WorkerQueueProcessor().process_pending())
        try:
            await asyncio.wait_for(relay.two_in_data.wait(), timeout=5)
            assert await ScorecardAttempt.objects.filter(status=Status.SENDING).acount() == 2
            assert await QueuedTask.objects.filter(status="processing").acount() == 2
            assert relay.logins == 2
        finally:
            relay.release_data.set()
    assert len(relay.received) == 4
    assert relay.peak_data == 2
    assert set((await _statuses()).values()) == {Status.ACCEPTED}


async def test_first_login_pauses_batch_and_explicit_resume_preserves_pending(dispatch, relay):
    first = await _queue(dispatch, 1, "already-unknown", "first")
    await _queue(dispatch, 2, "second")
    await _queue(dispatch, 3, "third")
    await ScorecardAttempt.objects.filter(address="already-unknown@example.test").aupdate(status=Status.UNKNOWN)
    relay.reject_auth = True
    relay.release_login.clear()
    processor = WorkerQueueProcessor()
    async with asyncio.TaskGroup() as group:
        group.create_task(processor.process_pending())
        try:
            await asyncio.wait_for(relay.login_arrived.wait(), timeout=5)
            assert await ScorecardAttempt.objects.filter(status=Status.QUEUED, started_at__isnull=True).acount() == 3
        finally:
            relay.release_login.set()
    assert relay.logins == 1
    assert relay.received == []
    await dispatch.arefresh_from_db()
    assert dispatch.paused_at is not None
    assert await ScorecardAttempt.objects.filter(status=Status.PAUSED, started_at__isnull=True).acount() == 3
    await processor.process_pending()
    assert relay.logins == 1

    assert await sync_to_async(resume_dispatch)(event_id=dispatch.event_id, revision=dispatch.revision) == 3
    relay.reject_auth = False
    await processor.process_pending()
    assert sorted(address for address, _ in relay.received) == [
        "first@example.test",
        "second@example.test",
        "third@example.test",
    ]
    assert (await _statuses())["already-unknown@example.test"] == Status.UNKNOWN
    assert await ScorecardAttempt.objects.acount() == 4
    assert await ScorecardAttempt.objects.filter(task_id=first.pk, status=Status.UNKNOWN).aexists()
    await dispatch.arefresh_from_db()
    assert dispatch.paused_at is None


async def test_restart_reconciles_stranded_submission_and_finishes_other_addresses(dispatch, relay):
    task = await _queue(dispatch, 1, "stranded", "not-started")
    await QueuedTask.objects.filter(pk=task.pk).aupdate(
        status="processing", created_at=timezone.now() - timedelta(days=1)
    )
    await ScorecardAttempt.objects.filter(address="stranded@example.test").aupdate(
        status=Status.SENDING, started_at=timezone.now()
    )
    processor = WorkerQueueProcessor()
    await processor.recover_stranded()
    assert (await _statuses())["stranded@example.test"] == Status.UNKNOWN
    await processor.process_pending()
    assert [address for address, _ in relay.received] == ["not-started@example.test"]
    assert (await _statuses())["not-started@example.test"] == Status.ACCEPTED


async def test_queue_retry_after_smtp_acceptance_does_not_submit_again(dispatch, relay, monkeypatch):
    task = await _queue(dispatch, 1, "uncertain", "next-address")
    finish = dispatch_worker._finish

    async def interrupted(job, attempt, previous, outcome):
        if attempt.address == "uncertain@example.test":
            raise RuntimeError("fixture lost the DB write")
        await finish(job, attempt, previous, outcome)

    monkeypatch.setattr(dispatch_worker, "_finish", interrupted)
    processor = WorkerQueueProcessor()
    await processor.process_pending()
    assert (await _statuses())["uncertain@example.test"] == Status.SENDING
    attempt = await ScorecardAttempt.objects.aget(address="uncertain@example.test")
    assert attempt.message_id == message_from_bytes(relay.received[0][1])["Message-ID"]
    await task.arefresh_from_db()
    assert task.retry_count == 1
    assert task.status == "pending"
    await QueuedTask.objects.filter(pk=task.pk).aupdate(next_retry_at=None)
    await processor.process_pending()
    assert [address for address, _ in relay.received] == ["uncertain@example.test", "next-address@example.test"]
    assert await _statuses() == {"uncertain@example.test": Status.UNKNOWN, "next-address@example.test": Status.ACCEPTED}


async def test_lost_outcome_and_retry_writes_recover_only_own_claim_after_batch_drains(dispatch, relay, monkeypatch):
    lost = await _queue(dispatch, 1, "uncertain", "untouched")
    await _queue(dispatch, 2, "sibling")
    other = await _queue(dispatch, 3, "other-claim")
    await QueuedTask.objects.filter(pk=other.pk).aupdate(status="processing")
    await ScorecardAttempt.objects.filter(task_id=other.pk).aupdate(status=Status.SENDING, started_at=timezone.now())
    (ordinary,) = await sync_to_async(QueuedTask.enqueue)(SyncQuotientMetadata(requested_by="fixture"))
    await QueuedTask.objects.filter(pk=ordinary.pk).aupdate(status="processing")
    processor = WorkerQueueProcessor()
    finish = dispatch_worker._finish
    record = processor._record
    retry_failed = asyncio.Event()
    release_sibling = asyncio.Event()

    async def finish_after_outage(job, attempt, previous, outcome):
        if attempt.address == "uncertain@example.test":
            raise OperationalError("fixture lost the outcome write")
        if attempt.address == "sibling@example.test":
            await release_sibling.wait()
        await finish(job, attempt, previous, outcome)

    async def record_after_outage(task, **outcome):
        if task.pk == lost.pk and outcome["status"] == "pending":
            retry_failed.set()
            raise OperationalError("fixture lost the retry write")
        return await record(task, **outcome)

    async def process():
        with pytest.raises(OperationalError, match="lost the retry write"):
            await processor.process_pending()

    monkeypatch.setattr(dispatch_worker, "_finish", finish_after_outage)
    monkeypatch.setattr(processor, "_record", record_after_outage)
    relay.release_data.clear()
    async with asyncio.TaskGroup() as group:
        batch = group.create_task(process())
        try:
            await asyncio.wait_for(relay.two_in_data.wait(), 5)
            relay.release_data.set()
            await asyncio.wait_for(retry_failed.wait(), 5)
            await lost.arefresh_from_db()
            assert lost.status == "processing"
            assert await _statuses() == {
                "uncertain@example.test": Status.SENDING,
                "untouched@example.test": Status.QUEUED,
                "sibling@example.test": Status.SENDING,
                "other-claim@example.test": Status.SENDING,
            }
            assert not batch.done()
        finally:
            relay.release_data.set()
            release_sibling.set()

    settle = processor._on_recover_claims

    def interrupted_recovery(task_ids):
        settle(task_ids)
        raise OperationalError("fixture lost the recovery transaction")

    with monkeypatch.context() as outage:
        outage.setattr(processor, "_on_recover_claims", interrupted_recovery)
        with pytest.raises(OperationalError, match="lost the recovery transaction"):
            await processor.process_pending()
    await lost.arefresh_from_db()
    assert lost.status == "processing"
    assert (await _statuses())["uncertain@example.test"] == Status.SENDING

    await processor.process_pending()
    await lost.arefresh_from_db()
    await other.arefresh_from_db()
    await ordinary.arefresh_from_db()
    assert lost.status == "completed"
    assert other.status == "processing"
    assert ordinary.status == "processing"
    assert await _statuses() == {
        "uncertain@example.test": Status.UNKNOWN,
        "untouched@example.test": Status.ACCEPTED,
        "sibling@example.test": Status.ACCEPTED,
        "other-claim@example.test": Status.SENDING,
    }
    assert sorted(address for address, _ in relay.received) == [
        "sibling@example.test",
        "uncertain@example.test",
        "untouched@example.test",
    ]


@pytest.mark.parametrize("committed", [False, True])
async def test_claim_acknowledgement_loss_does_not_strand_scorecard(dispatch, relay, monkeypatch, committed):
    task = await _queue(dispatch, 1, "one")
    processor = WorkerQueueProcessor()
    update = QuerySet.aupdate

    async def lost_claim_ack(queryset, **changes):
        if changes == {"status": "processing"}:
            if committed:
                await update(queryset, **changes)
            raise OperationalError("fixture claim write interrupted")
        return await update(queryset, **changes)

    with monkeypatch.context() as outage:
        outage.setattr(QuerySet, "aupdate", lost_claim_ack)
        with pytest.raises(OperationalError, match="claim write interrupted"):
            await processor.process_pending()

    assert relay.received == []
    await processor.process_pending()
    await task.arefresh_from_db()
    assert task.status == "completed"
    assert task.retry_count == 0
    assert await _statuses() == {"one@example.test": Status.ACCEPTED}
    assert [address for address, _ in relay.received] == ["one@example.test"]


async def test_relay_without_auth_pauses_all_queued_addresses(dispatch, relay):
    await _queue(dispatch, 1, "one", "two")
    relay.advertise_auth = False
    await WorkerQueueProcessor().process_pending()
    assert set((await _statuses()).values()) == {Status.PAUSED}
    assert relay.logins == 0
    assert relay.senders == []
    await dispatch.arefresh_from_db()
    assert dispatch.paused_at is not None


@pytest.mark.parametrize("misconfiguration", ["remote-cleartext", "unverified-tls", "no-starttls", "no-credentials"])
async def test_fail_closed_without_required_transport_security(dispatch, relay, misconfiguration, monkeypatch):
    await _queue(dispatch, 1, "one")
    options = dict(settings.MAILERS["default"]["OPTIONS"])
    if misconfiguration in ("remote-cleartext", "unverified-tls"):
        options["host"] = "relay.example.test"
        if misconfiguration == "unverified-tls":
            options["use_tls"] = True
            context = ssl.create_default_context()
            context.check_hostname = False
            monkeypatch.setattr(EmailBackend, "ssl_context", context)

        def forbid_network(*_args, **_kwargs):
            pytest.fail("Reject insecure remote SMTP before making a connection")

        monkeypatch.setattr(dispatch_worker._ProgressSMTP, "connect", forbid_network)
    elif misconfiguration == "no-starttls":
        options["use_tls"] = True
    else:
        options["password"] = ""
    with override_settings(MAILERS={"default": {**settings.MAILERS["default"], "OPTIONS": options}}):
        await WorkerQueueProcessor().process_pending()
    assert (await _statuses())["one@example.test"] == Status.PAUSED
    assert not relay.logins
    assert not relay.senders


async def test_paused_then_resumed_while_stale_job_waits_to_send_body(dispatch, relay):
    old = await _queue(dispatch, 1, "first", "canceled")
    processor = WorkerQueueProcessor()
    relay.release_354.clear()
    async with asyncio.TaskGroup() as group:
        group.create_task(processor.process_pending())
        try:
            await asyncio.wait_for(relay.data_arrived.wait(), 5)
            assert (await _statuses())["first@example.test"] == Status.QUEUED
            await _queue(dispatch, 2, "second")
            relay.reject_auth = True
            await processor.process_pending()
            await dispatch.arefresh_from_db()
            assert dispatch.paused_at is not None
            assert set((await _statuses()).values()) == {Status.PAUSED}
            overview = await sync_to_async(dispatch_overview)(dispatch.event_id)
            row = next(row for row in overview.rows if row.team_number == 1)
            paused = await ScorecardAttempt.objects.aget(address="canceled@example.test")
            await sync_to_async(delivery_action)(
                event_id=dispatch.event_id,
                team_number=row.team_number,
                school_id=row.school_id,
                token=row.token,
                action="cancel_paused",
                actor="gold",
                recipient_id=paused.recipient_id,
                attempt_id=paused.pk,
                confirm=True,
            )
            assert await sync_to_async(resume_dispatch)(event_id=dispatch.event_id, revision=dispatch.revision) == 2
        finally:
            relay.release_354.set()

    assert relay.received == []
    assert await _statuses() == {
        "first@example.test": Status.QUEUED,
        "canceled@example.test": Status.CANCELED,
        "second@example.test": Status.QUEUED,
    }
    assert await ScorecardAttempt.objects.filter(task_id=old.pk, status=Status.CANCELED).acount() == 1
    relay.reject_auth = False
    await processor.process_pending()
    assert sorted(address for address, _ in relay.received) == ["first@example.test", "second@example.test"]


@pytest.mark.parametrize("case_alias", [False, True], ids=["exact-transfer", "ambiguous-alias"])
async def test_recipient_conflict_after_envelope_withholds_body(dispatch, relay, case_alias):
    transferred = "transferred@例え.test"
    unlisted = "Override@例え.TEST"
    await _queue(dispatch, 1, transferred, unlisted)
    old_team = await Team.objects.aget(team_number=1)
    new_team = await Team.objects.acreate(team_number=2, team_name="Example slot 2")
    set_school = sync_to_async(set_team_school)
    await set_school(old_team, "Example school 1", contact_email=transferred)
    await set_school(new_team, "Example school 2", contact_email="initial@example.test")
    await Event.objects.filter(pk=dispatch.event_id).aupdate(roster_state=Event.RosterState.FROZEN)

    relay.release_354.clear()
    async with asyncio.TaskGroup() as group:
        group.create_task(WorkerQueueProcessor().process_pending())
        try:
            await asyncio.wait_for(relay.data_arrived.wait(), 5)
            if case_alias:
                await set_school(new_team, "Example school 2", contact_email="Transferred@XN--R8JZ45G.test")
            else:
                await set_school(old_team, "Example school 1", contact_email="replacement@example.test")
                await set_school(new_team, "Example school 2", contact_email="transferred@xn--r8jz45g.test")
        finally:
            relay.release_354.set()

    rejected = await ScorecardAttempt.objects.aget(address=transferred)
    assert rejected.status == Status.FAILED
    assert rejected.started_at is None
    assert "conflicts with another school's contact" in rejected.detail
    ((address, body),) = relay.received
    assert address == "Override@xn--r8jz45g.test"
    assert message_from_bytes(body, policy=policy.default)["To"] == address
    assert (await _statuses())[unlisted] == Status.ACCEPTED


async def test_contact_edit_after_envelope_keeps_the_approved_address_and_payload(dispatch, relay):
    await _queue(dispatch, 1, "coach")
    team = await Team.objects.aget(team_number=1)
    set_school = sync_to_async(set_team_school)
    await set_school(team, "Example school 1", contact_email="coach@example.test")
    await Event.objects.filter(pk=dispatch.event_id).aupdate(roster_state=Event.RosterState.FROZEN)

    relay.release_354.clear()
    async with asyncio.TaskGroup() as group:
        group.create_task(WorkerQueueProcessor().process_pending())
        try:
            await asyncio.wait_for(relay.data_arrived.wait(), 5)
            await set_school(team, "Example school 1", contact_email="updated@example.test")
        finally:
            relay.release_354.set()

    ((address, body),) = relay.received
    assert address == "coach@example.test"
    assert message_from_bytes(body, policy=policy.default)["Subject"] == "Approved Example school 1"
    assert (await _statuses())[address] == Status.ACCEPTED


async def test_worker_heartbeat_advances_between_slow_smtp_phases(dispatch, relay, monkeypatch):
    await _queue(dispatch, 1, "one")
    elapsed = 0
    last_beat = None

    def record(name, _alive):
        nonlocal last_beat
        assert name == heartbeat.QUEUE_WORKER
        last_beat = elapsed

    monkeypatch.setattr(heartbeat, "record", record)

    async def process():
        heartbeat.beat_for(heartbeat.QUEUE_WORKER)
        await WorkerQueueProcessor(on_pass=heartbeat.beat).process_pending()

    relay.release_login.clear()
    relay.release_354.clear()
    relay.release_data.clear()
    async with asyncio.TaskGroup() as group:
        group.create_task(process())
        try:
            await asyncio.wait_for(relay.login_arrived.wait(), 5)
            assert last_beat == 0
            elapsed = 40
            relay.release_login.set()
            await asyncio.wait_for(relay.data_arrived.wait(), 5)
            assert last_beat == 40
            elapsed = 80
            relay.release_354.set()
            await asyncio.wait_for(relay.message_arrived.wait(), 5)
            assert last_beat == 80
            assert (await _statuses())["one@example.test"] == Status.SENDING
        finally:
            relay.release_login.set()
            relay.release_354.set()
            relay.release_data.set()
    assert (await _statuses())["one@example.test"] == Status.ACCEPTED


@pytest.mark.parametrize(("reply_time", "expected"), [(0.5, Status.ACCEPTED), (1.1, Status.UNKNOWN)])
def test_complete_multiline_smtp_ack_must_arrive_before_deadline(settings, monkeypatch, reply_time, expected):
    settings.SCORECARD_SMTP_TIMEOUT = 1
    ticks = iter((0.0, 0.1))
    monkeypatch.setattr(dispatch_worker, "monotonic", lambda: next(ticks, reply_time))
    smtp = dispatch_worker._ProgressSMTP(lambda: None, implicit_tls=None, loopback_only=True)
    line = b"250-continued\r\n"
    reply = line * (DEFAULT_BUFFER_SIZE // len(line) + 1) + b"250 accepted\r\n"
    client, server = socketpair()
    with client, server:
        smtp.sock = client
        try:
            server.sendall(reply)
            outcome = dispatch_worker._send_body(smtp, b"body\r\n.\r\n")
            assert outcome.status == expected
        finally:
            smtp.close()


@pytest.mark.parametrize("after_body", [False, True])
async def test_worker_kill_at_smtp_data_boundary(dispatch, relay, after_body):
    task = await _queue(dispatch, 1, "interrupted", "untouched")
    if after_body:
        relay.release_data.clear()
        reached_boundary = relay.message_arrived
    else:
        relay.release_354.clear()
        reached_boundary = relay.data_arrived

    worker = """
import asyncio
import sys
import django
django.setup()
from django.test import override_settings
from core.worker_tasks import WorkerQueueProcessor
with override_settings(
    MAILERS={"default": {"BACKEND": "django.core.mail.backends.smtp.EmailBackend", "OPTIONS": {
        "host": "127.0.0.1", "port": int(sys.argv[1]), "username": "fixture-mailer", "password": "fixture-only",
    }}},
    DEFAULT_FROM_EMAIL="scorecards@example.test",
    SCORECARD_SMTP_TIMEOUT=10,
):
    asyncio.run(WorkerQueueProcessor().process_pending())
"""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        worker,
        str(relay.port),
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join(sys.path),
            "DB_NAME": str(settings.DATABASES["default"]["NAME"]),
        },
    )
    try:
        await asyncio.wait_for(reached_boundary.wait(), 10)
        await task.arefresh_from_db()
        assert task.status == "processing"
        statuses = await _statuses()
        assert statuses["interrupted@example.test"] == (Status.SENDING if after_body else Status.QUEUED)
        assert statuses["untouched@example.test"] == Status.QUEUED
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()
        relay.release_354.set()
        relay.release_data.set()

    restarted = WorkerQueueProcessor()
    await restarted.recover_stranded()
    await restarted.process_pending()
    final = Status.UNKNOWN if after_body else Status.ACCEPTED
    assert await _statuses() == {"interrupted@example.test": final, "untouched@example.test": Status.ACCEPTED}
    assert [address for address, _ in relay.received] == ["interrupted@example.test", "untouched@example.test"]


async def test_terminal_queue_failure_settles_both_smtp_states(dispatch, relay, monkeypatch, caplog):
    task = await _queue(dispatch, 1, "uncertain", "untouched")
    await QueuedTask.objects.filter(pk=task.pk).aupdate(max_retries=1)

    async def interrupted(*_args):
        raise RuntimeError("Private response text must never get into the queue")

    monkeypatch.setattr(dispatch_worker, "_finish", interrupted)
    await WorkerQueueProcessor().process_pending()
    await task.arefresh_from_db()
    assert task.status == "failed"
    assert await _statuses() == {"uncertain@example.test": Status.UNKNOWN, "untouched@example.test": Status.FAILED}
    assert [address for address, _ in relay.received] == ["uncertain@example.test"]
    assert "Private response text" not in task.error_message
    assert "Private response text" not in caplog.text


async def test_malformed_job_fails_its_attempt_without_disclosing_payload(dispatch, relay, caplog):
    task = await _queue(dispatch, 1, "one")
    unexpected = "Private payload data"
    await QueuedTask.objects.filter(pk=task.pk).aupdate(payload={"card_id": unexpected})
    await WorkerQueueProcessor().process_pending()
    await task.arefresh_from_db()
    assert task.status == "failed"
    assert (await _statuses())["one@example.test"] == Status.FAILED
    assert relay.received == []
    assert "card_id should be" in task.error_message
    assert unexpected not in task.error_message
    assert unexpected not in caplog.text


async def test_restart_settles_attempt_when_old_worker_failed_unknown_job(dispatch, relay):
    task = await _queue(dispatch, 1, "one")
    await QueuedTask.objects.filter(pk=task.pk).aupdate(status="failed", error_message="Unknown task type")
    restarted = WorkerQueueProcessor()
    await restarted.recover_stranded()
    await restarted.process_pending()
    assert (await _statuses())["one@example.test"] == Status.FAILED
    assert relay.received == []
