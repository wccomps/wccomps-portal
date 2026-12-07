"""Exercise the worker queue and real Django SMTP backend against a synthetic loopback relay."""

import asyncio
from datetime import date, timedelta
from email import message_from_bytes, policy

import pytest
from asgiref.sync import sync_to_async
from django.test import override_settings
from django.utils import timezone
from registration.models import Event, EventTeamAssignment, School, Season

from core.models import QueuedTask
from core.queued_tasks import SendScorecardTeam
from core.worker_tasks import WorkerQueueProcessor
from scoring import dispatch_worker
from scoring.dispatch import resume_dispatch
from scoring.models import ScorecardAttempt, ScorecardDelivery, ScorecardDispatch, ScorecardPayload, ScorecardRecipient
from team.models import Team

pytestmark = pytest.mark.django_db(transaction=True)
Status = ScorecardAttempt.Status


class _Relay:
    """Record payloads at DATA separately from the reply observed by the worker."""

    def __init__(self):
        self.logins = 0
        self.reject_auth = False
        self.login_arrived = asyncio.Event()
        self.release_login = asyncio.Event()
        self.release_login.set()
        self.release_data = asyncio.Event()
        self.release_data.set()
        self.two_in_data = asyncio.Event()
        self.active_data = 0
        self.peak_data = 0
        self.received = []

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
                    await reply(b"250-fixture\r\n250 AUTH PLAIN")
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
                    await reply(b"250 sender accepted")
                elif verb == b"RCPT":
                    address = arg.split(b"<", 1)[1].split(b">", 1)[0]
                    refused = address.startswith(b"refused@")
                    await reply(b"550 fixture recipient refused" if refused else b"250 recipient accepted")
                elif verb == b"DATA":
                    if address.startswith(b"before-data@"):
                        return
                    await reply(b"354 enter body")
                    lines = []
                    while (body := await reader.readline()) not in (b".\r\n", b""):
                        lines.append(body[1:] if body.startswith(b"..") else body)
                    if not body:
                        return
                    self.received.append((address.decode(), b"".join(lines)))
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
    with override_settings(
        MAILERS={
            "default": {
                "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
                "OPTIONS": {
                    "host": "127.0.0.1",
                    "port": server.sockets[0].getsockname()[1],
                    "username": "fixture-mailer",
                    "password": "fixture-only",
                },
            },
        },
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
    assignment = EventTeamAssignment.objects.create(event_id=dispatch.event_id, team=team, school=school)
    card = ScorecardDelivery.objects.create(
        dispatch=dispatch,
        team=team,
        school=school,
        team_number=team_number,
        school_name=school.name,
        assignment_id=assignment.pk,
    )
    payload = ScorecardPayload.objects.create(
        delivery=card,
        subject=f"Approved {school.name}",
        text_body="Approved private note\n.kept intact",
        html_body="<p>Approved private note</p>",
        pdf_html="<p>Approved private card</p>",
        from_email="scorecards@example.test",
        fingerprint="f" * 64,
    )
    (task,) = QueuedTask.enqueue(SendScorecardTeam(card_id=card.pk))
    card.task = task
    card.payload = payload
    card.save(update_fields=["task", "payload"])
    for name in names:
        address = f"{name}@example.test"
        contact = ScorecardRecipient.objects.create(delivery=card, address=address, address_key=address)
        ScorecardAttempt.objects.create(
            recipient=contact, payload=payload, task=task, address=address, address_key=address, requested_by="fixture"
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
    for address, raw in relay.received:
        message = message_from_bytes(raw, policy=policy.default)
        assert message["To"] == address
        assert message["From"] == "scorecards@example.test"
        assert message["Subject"] == "Approved Example school 1"
        assert ".kept intact" in message.get_body(preferencelist=("plain",)).get_content()
        (attachment,) = message.iter_attachments()
        assert attachment.get_filename() == "team-01-scorecard.pdf"
        assert attachment.get_payload(decode=True).startswith(b"%PDF-")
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
            assert await ScorecardAttempt.objects.filter(status=Status.SENDING).acount() == 1
            assert await ScorecardAttempt.objects.filter(status=Status.QUEUED).acount() == 2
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

    async def interrupted(job, attempt, outcome):
        if attempt.address == "uncertain@example.test":
            raise RuntimeError("fixture lost the DB write")
        await finish(job, attempt, outcome)

    monkeypatch.setattr(dispatch_worker, "_finish", interrupted)
    processor = WorkerQueueProcessor()
    await processor.process_pending()
    assert (await _statuses())["uncertain@example.test"] == Status.SENDING
    await task.arefresh_from_db()
    assert task.retry_count == 1
    assert task.status == "pending"
    await QueuedTask.objects.filter(pk=task.pk).aupdate(next_retry_at=None)
    await processor.process_pending()
    assert [address for address, _ in relay.received] == ["uncertain@example.test", "next-address@example.test"]
    assert await _statuses() == {"uncertain@example.test": Status.UNKNOWN, "next-address@example.test": Status.ACCEPTED}
