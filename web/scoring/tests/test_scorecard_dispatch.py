"""Durable Gold scorecard actions do not depend on a mail or worker process."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from html import unescape

import pytest
from django.db import OperationalError, connection, transaction
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.html import strip_tags
from orange_team.models import OrangeCheck, OrangeCheckCriterion
from registration.models import Event, EventResult, School, Season
from registration.services import set_team_school

from core.models import AuditLog, QueuedTask
from core.queued_tasks import SendScorecardTeam
from scoring import dispatch
from scoring.calculator import compute_standings
from scoring.dispatch import (
    DeliveryRow,
    DispatchConflictError,
    RecipientRow,
    delivery_action,
    dispatch_overview,
    queue_unsent,
    resume_dispatch,
)
from scoring.dispatch_coverage import dispatch_coverage
from scoring.models import (
    AttackType,
    InjectScore,
    OrangeTeamScore,
    RedTeamScore,
    ScorecardAttempt,
    ScorecardDelivery,
    ScorecardDispatch,
    ScorecardPayload,
    ScoringExclusion,
    ServiceScore,
)
from scoring.scorecard import build_scorecard_context
from scoring.snapshot import serialize_scorecard
from team.models import SchoolInfo, Team

pytestmark = pytest.mark.django_db(transaction=True)

PRIMARY = "coach@example.edu"
SECONDARY = "alternate@example.edu"
CORRECTED = "correction@example.edu"
UNICODE_ADDRESS = "Coach@bücher.example"
ASCII_ADDRESS = "Coach@XN--BCHER-KVA.EXAMPLE"
LOCAL_CASE_VARIANT = "coach@xn--bcher-kva.example"
DOMAIN_CASE_VARIANT = "coach@EXAMPLE.EDU"
LOCKED_ROSTER_STATES = [Event.RosterState.FROZEN, Event.RosterState.LEGACY]


@pytest.fixture
def setup_event(unit_modifiers) -> Event:
    season = Season.objects.create(name="Test season", year=2026, is_active=True)
    event = Event.objects.create(
        season=season, name="Test event", event_type="invitational", date=date(2026, 3, 5), is_active=True
    )
    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    set_team_school(team, "Example School", contact_email=PRIMARY)
    ServiceScore.objects.create(team=team, service_points=Decimal(400))
    return event


def _freeze(event: Event) -> Event:
    event.roster_state = Event.RosterState.FROZEN
    event.save(update_fields=["roster_state"])
    return event


@pytest.fixture
def event(setup_event) -> Event:
    return _freeze(setup_event)


def _row() -> DeliveryRow:
    return dispatch_overview().rows[0]


def _recipient(row: DeliveryRow, address: str = PRIMARY, *, enabled: bool = True) -> RecipientRow:
    return next(r for r in row.recipients if r.address == address and r.enabled == enabled)


def _act(
    event: Event,
    row: DeliveryRow,
    recipient: RecipientRow,
    action: str,
    *,
    confirm: bool = False,
    address: str = "",
    custom_message: str = "",
) -> None:
    delivery_action(
        event_id=event.pk,
        team_number=row.team_number,
        school_id=row.school_id,
        token=row.edit_token if action in {"add", "edit", "remove"} else row.token,
        action=action,
        actor="gold",
        recipient_id=recipient.id,
        source_address=recipient.address,
        attempt_id=recipient.latest.pk if recipient.latest else None,
        confirm=confirm,
        address=address,
        custom_message=custom_message,
    )


def _bulk(event: Event, roster_token: str, *, confirm_legacy: bool = False) -> int:
    return queue_unsent(event_id=event.pk, roster_token=roster_token, actor="gold", confirm_legacy=confirm_legacy)


def _settle(status: ScorecardAttempt.Status) -> ScorecardAttempt:
    attempt = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    attempt.status = status
    attempt.started_at = attempt.finished_at = timezone.now()
    attempt.save(update_fields=["status", "started_at", "finished_at"])
    return attempt


@pytest.mark.parametrize("roster_state", LOCKED_ROSTER_STATES)
def test_unknown_must_be_reconciled_even_after_same_address_is_edited(
    event: Event, roster_state: Event.RosterState
) -> None:
    Event.objects.filter(pk=event.pk).update(roster_state=roster_state)
    ScorecardDispatch.objects.create(event=event, legacy=True)
    row = _row()
    _act(event, row, _recipient(row), "send_current", confirm=True)
    ambiguous = _settle(ScorecardAttempt.Status.UNKNOWN)

    row = _row()
    with pytest.raises(DispatchConflictError, match="Reconcile"):
        _act(event, row, _recipient(row), "resend", confirm=True)
    _act(event, row, _recipient(row), "edit", address=DOMAIN_CASE_VARIANT)
    edited = _row()
    for action in ("resend", "send_current"):
        with pytest.raises(DispatchConflictError, match="Reconcile"):
            _act(event, edited, _recipient(edited, DOMAIN_CASE_VARIANT), action, confirm=True)
    _act(event, edited, _recipient(edited, enabled=False), "reconcile_failed", confirm=True)
    with pytest.raises(DispatchConflictError, match="changed"):
        _act(event, edited, _recipient(edited, DOMAIN_CASE_VARIANT), "resend", confirm=True)

    reconciled = _row()
    restored = _recipient(reconciled, DOMAIN_CASE_VARIANT)
    assert restored.can_send_current
    _act(event, reconciled, restored, "resend", confirm=True)
    retry = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    ambiguous.refresh_from_db()
    assert (ambiguous.status, ambiguous.reconciliation, ambiguous.address) == ("unknown", "failed", PRIMARY)
    assert retry.address == DOMAIN_CASE_VARIANT
    assert retry.payload_id == ambiguous.payload_id


def test_case_distinct_local_parts_have_independent_attempts_and_coverage(event: Event) -> None:
    SchoolInfo.objects.update(contact_email=UNICODE_ADDRESS, secondary_email=LOCAL_CASE_VARIANT)
    row = _row()
    _act(event, row, _recipient(row, UNICODE_ADDRESS), "send")
    accepted = _settle(ScorecardAttempt.Status.ACCEPTED)

    row = _row()
    other = _recipient(row, LOCAL_CASE_VARIANT)
    assert other.latest is None
    coverage = dispatch_coverage(event)
    assert coverage is not None and coverage.outstanding == 1 and not coverage.complete
    _act(event, row, other, "send")
    failed = _settle(ScorecardAttempt.Status.FAILED)
    assert (failed.address, failed.payload_id) == (LOCAL_CASE_VARIANT, accepted.payload_id)
    assert failed.recipient_id != accepted.recipient_id

    event.close()
    coverage = dispatch_coverage(event)
    assert coverage is not None and coverage.outstanding == 1 and not coverage.complete


def test_corrected_address_sends_the_original_card_without_editing_school_contacts(event: Event) -> None:
    row = _row()
    _act(event, row, _recipient(row), "send", custom_message="Captured advisory")
    first = _settle(ScorecardAttempt.Status.ACCEPTED)
    ServiceScore.objects.update(service_points=Decimal(975))

    row = _row()
    _act(event, row, _recipient(row), "edit", address=CORRECTED)
    assert _bulk(event, dispatch_overview().roster_token) == 0
    row = _row()
    _act(event, row, _recipient(row, CORRECTED), "send", custom_message="A different advisory")

    corrected = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    assert (corrected.address, corrected.payload_id) == (CORRECTED, first.payload_id)
    assert "Captured advisory" in corrected.payload.text_body
    assert "A different advisory" not in corrected.payload.text_body
    assert SchoolInfo.objects.get().contact_email == PRIMARY
    assert ScorecardAttempt.objects.get(pk=first.pk).address == PRIMARY


@pytest.mark.parametrize("roster_state", LOCKED_ROSTER_STATES)
def test_revising_one_address_does_not_replace_the_default_for_other_addresses(
    event: Event, roster_state: Event.RosterState
) -> None:
    Event.objects.filter(pk=event.pk).update(roster_state=roster_state)
    SchoolInfo.objects.update(secondary_email=SECONDARY)
    row = _row()
    assert not _recipient(row).can_send_current
    _act(event, row, _recipient(row), "send", custom_message="First advisory")
    original = _settle(ScorecardAttempt.Status.ACCEPTED)
    ServiceScore.objects.update(service_points=Decimal(975))

    row = _row()
    _act(event, row, _recipient(row), "add", address=CORRECTED)
    row = _row()
    secondary = _recipient(row, SECONDARY)
    assert secondary.can_send and secondary.can_send_current
    _act(event, row, _recipient(row, CORRECTED), "send_current", confirm=True, custom_message="Updated advisory")
    updated = _settle(ScorecardAttempt.Status.ACCEPTED)
    assert updated.payload.fingerprint != original.payload.fingerprint
    assert "Updated advisory" in updated.payload.text_body

    row = _row()
    _act(event, row, _recipient(row), "resend", confirm=True)
    resend = _settle(ScorecardAttempt.Status.ACCEPTED)
    assert resend.payload_id == original.payload_id
    assert "First advisory" in resend.payload.text_body

    assert _bulk(event, dispatch_overview().roster_token) == 1
    queued = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    assert (queued.address, queued.payload_id) == (SECONDARY, original.payload_id)


def test_unchanged_address_edit_preserves_registration_contact_updates(event: Event) -> None:
    row = _row()
    _act(event, row, _recipient(row), "edit", address=f" {PRIMARY} ")
    SchoolInfo.objects.update(contact_email=CORRECTED)

    with pytest.raises(DispatchConflictError, match="changed"):
        _act(event, row, _recipient(row), "send")
    updated = _row()
    _act(event, updated, _recipient(updated, CORRECTED), "send")
    assert ScorecardAttempt.objects.get().address == CORRECTED


@pytest.mark.parametrize("first_action", ["edit", "send"])
def test_correcting_untouched_default_after_edit_or_capture_changes_new_delivery(
    event: Event, first_action: str
) -> None:
    SchoolInfo.objects.update(secondary_email=SECONDARY)
    initial = _row()
    override = "entered@example.edu"
    _act(event, initial, _recipient(initial), first_action, address=override if first_action == "edit" else "")
    original = _settle(ScorecardAttempt.Status.ACCEPTED) if first_action == "send" else None
    reviewed = dispatch_overview()
    before = reviewed.rows[0]
    SchoolInfo.objects.update(secondary_email=CORRECTED)

    with pytest.raises(DispatchConflictError, match="changed"):
        _act(event, before, _recipient(before, SECONDARY), "send")
    with pytest.raises(DispatchConflictError, match="changed"):
        _bulk(event, reviewed.roster_token)

    fresh = dispatch_overview()
    row = fresh.rows[0]
    assert {r.address for r in row.recipients if r.enabled} == {
        CORRECTED,
        override if original is None else PRIMARY,
    }
    assert {r.address_key for r in row.bulk_recipients} == {CORRECTED}
    if original is not None:
        coverage = dispatch_coverage(event)
        assert coverage is not None and not coverage.complete
    assert _bulk(event, fresh.roster_token) == 1
    queued = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    assert queued.address == CORRECTED
    if original is not None:
        assert queued.payload_id == original.payload_id
        assert _recipient(_row()).latest == original


def test_corrected_default_spelling_changes_new_resend_but_not_the_queued_attempt(event: Event) -> None:
    SchoolInfo.objects.update(contact_email=UNICODE_ADDRESS)
    row = _row()
    _act(event, row, _recipient(row, UNICODE_ADDRESS), "send")
    SchoolInfo.objects.update(contact_email=ASCII_ADDRESS)
    original = _settle(ScorecardAttempt.Status.ACCEPTED)
    assert original.address == UNICODE_ADDRESS

    row = _row()
    recipient = _recipient(row, ASCII_ADDRESS)
    assert recipient.latest == original
    _act(event, row, recipient, "resend", confirm=True)
    queued = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    assert (queued.address, queued.payload_id) == (ASCII_ADDRESS, original.payload_id)
    original.refresh_from_db()
    assert original.address == UNICODE_ADDRESS


def test_old_default_requires_explicit_opt_in_and_keeps_unresolved_history(event: Event) -> None:
    row = _row()
    _act(event, row, _recipient(row), "send")
    original = _settle(ScorecardAttempt.Status.UNKNOWN)
    SchoolInfo.objects.update(contact_email=CORRECTED)

    row = _row()
    inactive = _recipient(row, enabled=False)
    assert inactive.can_reconcile and not inactive.can_resend
    _act(event, row, inactive, "add", address=PRIMARY)

    row = _row()
    restored = _recipient(row)
    assert restored.latest == original and not restored.can_resend
    _act(event, row, _recipient(row, enabled=False), "reconcile_failed", confirm=True)
    row = _row()
    _act(event, row, _recipient(row), "resend", confirm=True)
    queued = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    assert (queued.address, queued.payload_id) == (PRIMARY, original.payload_id)


def test_two_idna_spellings_share_one_default_even_when_listed_for_both_schools(setup_event: Event) -> None:
    SchoolInfo.objects.update(contact_email=UNICODE_ADDRESS, secondary_email=ASCII_ADDRESS)
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(other, "Other Example School", contact_email=ASCII_ADDRESS)
    ServiceScore.objects.create(team=other, service_points=Decimal(275))
    event = _freeze(setup_event)

    preview = dispatch_overview()
    (recipient,) = preview.rows[0].recipients
    assert not recipient.address_conflict
    assert _bulk(event, preview.roster_token) == 2
    with pytest.raises(DispatchConflictError, match="changed"):
        _bulk(event, preview.roster_token)
    assert set(ScorecardAttempt.objects.values_list("address", flat=True)) == {UNICODE_ADDRESS, ASCII_ADDRESS}


@pytest.mark.parametrize("legacy", [False, True], ids=["frozen", "legacy"])
def test_case_distinct_contacts_of_different_schools_both_block_delivery(setup_event: Event, legacy: bool) -> None:
    SchoolInfo.objects.update(contact_email=UNICODE_ADDRESS)
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(other, "Other Example School", contact_email=LOCAL_CASE_VARIANT)
    ServiceScore.objects.create(team=other, service_points=Decimal(275))
    event = _freeze(setup_event)
    if legacy:
        Event.objects.filter(pk=event.pk).update(roster_state=Event.RosterState.LEGACY)

    preview = dispatch_overview()
    for row in preview.rows:
        (recipient,) = row.recipients
        assert recipient.address_conflict and not recipient.can_send
        with pytest.raises(DispatchConflictError, match="conflicts with another school's contact"):
            _act(event, row, recipient, "send")
    assert _bulk(event, preview.roster_token) == 0
    assert not ScorecardAttempt.objects.exists()


def test_idna_registered_and_unlisted_overrides(setup_event: Event) -> None:
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(other, "Other Example School", contact_email=ASCII_ADDRESS)
    event = _freeze(setup_event)
    row = _row()
    with pytest.raises(DispatchConflictError, match="conflicts with another school's contact"):
        _act(event, row, _recipient(row), "edit", address=UNICODE_ADDRESS)
    assert not ScorecardDelivery.objects.exists()

    SchoolInfo.objects.filter(team=other).update(contact_email=SECONDARY)
    _act(event, row, _recipient(row), "edit", address=UNICODE_ADDRESS)
    row = _row()
    _act(event, row, _recipient(row, UNICODE_ADDRESS), "send")
    accepted = _settle(ScorecardAttempt.Status.ACCEPTED)
    row = _row()
    _act(event, row, _recipient(row, UNICODE_ADDRESS), "edit", address=ASCII_ADDRESS)
    row = _row()
    assert _recipient(row, ASCII_ADDRESS).latest == accepted
    coverage = dispatch_coverage(event)
    assert coverage is not None and coverage.complete


def test_bulk_skips_transferred_address_without_blocking_other_recipients(setup_event: Event) -> None:
    SchoolInfo.objects.update(secondary_email=SECONDARY)
    claimant = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(claimant, "Other Example School", contact_email="before-transfer@example.edu")
    unrelated = Team.objects.create(team_number=3, team_name="Team 03", is_active=True)
    unrelated_address = "another@example.test"
    set_team_school(unrelated, "Unrelated Example School", contact_email=unrelated_address)
    ServiceScore.objects.create(team=unrelated, service_points=Decimal(275))
    event = _freeze(setup_event)

    row = _row()
    _act(event, row, _recipient(row), "edit", address=UNICODE_ADDRESS)
    stale = dispatch_overview()
    SchoolInfo.objects.filter(team_id=row.team_id).update(contact_email=CORRECTED)
    set_team_school(claimant, "Other Example School", contact_email=LOCAL_CASE_VARIANT)

    with pytest.raises(DispatchConflictError, match="changed"):
        _bulk(event, stale.roster_token)
    preview = dispatch_overview()
    row = preview.rows[0]
    blocked = _recipient(row, UNICODE_ADDRESS)
    assert blocked.address_conflict and not blocked.can_send
    assert {r.address_key for r in row.bulk_recipients} == {CORRECTED, SECONDARY}
    with pytest.raises(DispatchConflictError, match="conflicts with another school's contact"):
        _act(event, row, blocked, "send")
    assert _bulk(event, preview.roster_token) == 2
    assert set(ScorecardAttempt.objects.values_list("address", flat=True)) == {CORRECTED, SECONDARY, unrelated_address}


def _commit_in_parallel(write: Callable[[], None]) -> None:
    def run() -> None:
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '1s'")
                write()
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(run).result(timeout=5)


@pytest.mark.parametrize("rubric", [False, True], ids=["check-max", "rubric-max"])
def test_live_card_captures_standings_and_details_from_one_score_state(event: Event, monkeypatch, rubric: bool) -> None:
    team = Team.objects.get(team_number=1)
    inject = InjectScore.objects.create(
        team=team,
        inject_id="fixture-memo",
        inject_name="Memo graded during capture",
        points_awarded=Decimal(25),
        is_approved=False,
    )
    finding = RedTeamScore.objects.create(
        attack_type=AttackType.objects.create(name="Finding removed during capture"),
        points_per_team=17,
        is_approved=True,
    )
    finding.affected_teams.add(team)
    check = OrangeCheck.objects.get(title="Orange")
    criterion = OrangeCheckCriterion.objects.create(orange_check=check, label="Evidence", points=20) if rubric else None
    OrangeTeamScore.objects.create(
        team=team, orange_check=check, description="Check edited during capture", points_awarded=12, is_approved=True
    )
    roster_token = dispatch_overview().roster_token

    def update_scores() -> None:
        RedTeamScore.objects.filter(pk=finding.pk).delete()
        InjectScore.objects.filter(pk=inject.pk).update(is_approved=True)
        if criterion is None:
            OrangeCheck.objects.filter(pk=check.pk).update(max_points=40)
        else:
            OrangeCheckCriterion.objects.filter(pk=criterion.pk).update(points=40)

    def standings_during_update():
        standings = compute_standings()
        # The writes must commit before the capture continues to read its breakdowns.
        _commit_in_parallel(update_scores)
        return standings

    with monkeypatch.context() as patch:
        patch.setattr(dispatch, "compute_standings", standings_during_update)
        assert _bulk(event, roster_token) == 1

    old = _settle(ScorecardAttempt.Status.ACCEPTED)
    assert "Total Score: 395.00" in old.payload.text_body
    assert "Orange Team Bonuses: 12.00" in old.payload.text_body
    assert "Red Team Deductions: -17.00" in old.payload.text_body
    assert "Finding removed during capture" in old.payload.pdf_html
    assert inject.inject_name not in old.payload.pdf_html
    assert "Check edited during capture" in old.payload.pdf_html
    assert "12 / 20" in old.payload.pdf_html
    row = _row()
    _act(event, row, _recipient(row), "send_current", confirm=True)
    new = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    # Orange's 40-point maximum at 20% sets a 200-point pool; the two 40% categories double (800 + 50),
    # Orange remains at 12, and the removed finding no longer deducts 17.
    assert "Total Score: 862.00" in new.payload.text_body
    assert "Service Points: 800.00" in new.payload.text_body
    assert "Inject Points: 50.00" in new.payload.text_body
    assert "Orange Team Bonuses: 12.00" in new.payload.text_body
    assert "Red Team Deductions: 0\n" in new.payload.text_body
    assert "Finding removed during capture" not in new.payload.pdf_html
    assert inject.inject_name in new.payload.pdf_html
    assert "12 / 40" in new.payload.pdf_html
    assert new.payload.fingerprint != old.payload.fingerprint


def test_concurrent_dispatch_pause_refuses_capture_without_queuing(event: Event) -> None:
    ledger = ScorecardDispatch.objects.create(event=event)
    roster_token = dispatch_overview().roster_token

    def pause() -> None:
        ScorecardDispatch.objects.filter(pk=ledger.pk).update(paused_at=timezone.now(), revision=ledger.revision + 1)

    def pause_after_snapshot(execute, sql, params, many, context):
        # The event has been read, but the worker can still update the ledger before capture locks it.
        if f'FROM "{ScorecardDispatch._meta.db_table}"' in sql and sql.endswith("FOR UPDATE"):
            _commit_in_parallel(pause)
        return execute(sql, params, many, context)

    with (
        connection.execute_wrapper(pause_after_snapshot),
        pytest.raises(DispatchConflictError, match="Reload the page"),
    ):
        _bulk(event, roster_token)

    ledger.refresh_from_db()
    assert ledger.paused_at is not None
    assert not ScorecardAttempt.objects.exists()
    assert not QueuedTask.objects.filter(task_type=SendScorecardTeam.task_type).exists()


def test_unranked_school_cannot_send_via_bulk_or_individual_action(event: Event) -> None:
    ScoringExclusion.objects.create(team=Team.objects.get(team_number=1))
    overview = dispatch_overview()
    row = overview.rows[0]
    assert not _recipient(row).can_send
    with pytest.raises(DispatchConflictError, match="not ready"):
        _act(event, row, _recipient(row), "send")
    assert _bulk(event, overview.roster_token) == 0
    assert not ScorecardAttempt.objects.exists()


@pytest.mark.parametrize("bulk_first", [True, False])
def test_bulk_and_individual_cannot_queue_overlapping_attempts(event: Event, bulk_first: bool) -> None:
    SchoolInfo.objects.update(secondary_email=SECONDARY)
    overview = dispatch_overview()
    row = overview.rows[0]
    if bulk_first:
        assert _bulk(event, overview.roster_token) == 1
        with pytest.raises(DispatchConflictError, match="changed"):
            _act(event, row, _recipient(row), "send")
        assert ScorecardAttempt.objects.values("task_id").distinct().order_by().count() == 1
    else:
        _act(event, row, _recipient(row), "send")
        with pytest.raises(DispatchConflictError, match="changed"):
            _bulk(event, overview.roster_token)
        assert _bulk(event, dispatch_overview().roster_token) == 0
        _settle(ScorecardAttempt.Status.ACCEPTED)
        assert _bulk(event, dispatch_overview().roster_token) == 1
        assert QueuedTask.objects.filter(task_type=SendScorecardTeam.task_type).count() == 2
    assert set(ScorecardAttempt.objects.values_list("address", flat=True)) == {PRIMARY, SECONDARY}
    assert ScorecardAttempt.objects.count() == 2


def test_legacy_event_without_a_bulk_receipt_requires_first_contact_opt_in(event: Event) -> None:
    ScorecardDispatch.objects.create(event=event, legacy=True)
    overview = dispatch_overview()
    assert overview.legacy
    assert _recipient(overview.rows[0]).legacy_untracked
    assert _bulk(event, overview.roster_token) == 0
    assert not ScorecardAttempt.objects.exists()  # A missing historical receipt is not permission to replay.
    assert _bulk(event, overview.roster_token, confirm_legacy=True) == 1
    assert ScorecardAttempt.objects.get().address == PRIMARY


@pytest.fixture
def legacy_delivery(event: Event) -> ScorecardDelivery:
    row = _row()
    return ScorecardDelivery.objects.create(
        dispatch=ScorecardDispatch.objects.create(event=event, legacy=True),
        team_id=row.team_id,
        team_number=row.team_number,
        school_id=row.school_id,
        school_name=row.school_name,
    )


def _record_earlier_receipt(event_id: int, recipient_id: int) -> None:
    AuditLog.objects.create(
        action="legacy_scorecard_delivered",
        target_entity="scorecard_recipient",
        target_id=recipient_id,
        admin_user="gold",
        details={"event": event_id, "source_sha256": "a" * 64, "message_sha256": "b" * 64},
    )


@pytest.mark.parametrize("roster_state", LOCKED_ROSTER_STATES)
def test_revising_an_earlier_delivery_captures_only_the_reviewed_address(
    event: Event, legacy_delivery: ScorecardDelivery, roster_state: Event.RosterState
) -> None:
    Event.objects.filter(pk=event.pk).update(roster_state=roster_state)
    SchoolInfo.objects.update(secondary_email=SECONDARY)
    earlier = legacy_delivery.recipients.create(address=PRIMARY, address_key=PRIMARY)
    inactive = legacy_delivery.recipients.create(address=CORRECTED, address_key=CORRECTED, enabled=False)
    for recipient in (earlier, inactive):
        _record_earlier_receipt(event.pk, recipient.pk)
    receipts = AuditLog.objects.filter(action="legacy_scorecard_delivered").order_by("pk")
    imported = list(receipts.values())
    assert legacy_delivery.payload_id is None and not event.results.exists()

    overview = dispatch_overview()
    row = overview.rows[0]
    selected = _recipient(row)
    assert selected.can_send_current and not (selected.can_send or selected.can_resend)
    assert _bulk(event, overview.roster_token) == 0
    with pytest.raises(DispatchConflictError, match="not ready"):
        _act(event, row, _recipient(row, SECONDARY), "send", confirm=True)
    with pytest.raises(DispatchConflictError, match="Confirm sending the current"):
        _act(event, row, selected, "send_current")
    assert not ScorecardPayload.objects.exists()
    assert not QueuedTask.objects.filter(task_type=SendScorecardTeam.task_type).exists()

    ServiceScore.objects.update(service_points=Decimal(575))
    _act(event, row, selected, "send_current", confirm=True)
    original = _settle(ScorecardAttempt.Status.ACCEPTED)
    assert original.recipient_id == earlier.pk and original.task_id is not None
    legacy_delivery.refresh_from_db()
    assert legacy_delivery.payload_id is None
    with pytest.raises(DispatchConflictError, match="changed"):
        _act(event, row, selected, "send_current", confirm=True)

    ServiceScore.objects.update(service_points=Decimal(650))
    overview = dispatch_overview()
    assert _bulk(event, overview.roster_token) == 0
    row = overview.rows[0]
    _act(event, row, _recipient(row), "send_current", confirm=True)
    current = _settle(ScorecardAttempt.Status.ACCEPTED)
    assert "Total Score: 650.00" in current.payload.text_body
    assert "Total Score: 575.00" in original.payload.text_body
    assert current.payload.fingerprint != original.payload.fingerprint
    assert list(ScorecardAttempt.objects.values_list("address", flat=True)) == [PRIMARY, PRIMARY]

    ServiceScore.objects.update(service_points=Decimal(725))
    assert _bulk(event, dispatch_overview().roster_token, confirm_legacy=True) == 1
    default = _settle(ScorecardAttempt.Status.ACCEPTED)
    assert default.address == SECONDARY
    assert "Total Score: 725.00" in default.payload.text_body
    legacy_delivery.refresh_from_db()
    assert legacy_delivery.payload_id == default.payload_id
    assert list(receipts.values()) == imported

    SchoolInfo.objects.update(school=School.for_name("New School"))
    row = _row()
    selected = _recipient(row, enabled=False)
    assert not selected.can_send_current
    with pytest.raises(DispatchConflictError):
        _act(event, row, selected, "send_current", confirm=True)


def _address_status(recipient: RecipientRow) -> str:
    rendered = render_to_string("scoring/_scorecard_recipient_status.html", {"recipient": recipient})
    return " ".join(unescape(strip_tags(rendered)).split())


def test_bulk_roster_token_refuses_to_replay_confirmed_earlier_delivery(
    event: Event, legacy_delivery: ScorecardDelivery
) -> None:
    SchoolInfo.objects.update(secondary_email=SECONDARY)
    earlier = legacy_delivery.recipients.create(address=PRIMARY, address_key=PRIMARY)
    other = legacy_delivery.recipients.create(address=SECONDARY, address_key=SECONDARY)
    stale_token = dispatch_overview().roster_token
    _record_earlier_receipt(event.pk, earlier.pk)
    _record_earlier_receipt(event.pk + 1, other.pk)

    with pytest.raises(DispatchConflictError, match="changed"):
        _bulk(event, stale_token, confirm_legacy=True)
    overview = dispatch_overview()
    row = overview.rows[0]
    assert _address_status(_recipient(row)) == "Delivered (earlier mail)"
    assert _address_status(_recipient(row, SECONDARY)) == "No delivery record"
    assert dispatch_coverage(event) is None
    assert _bulk(event, overview.roster_token) == 0
    assert not ScorecardPayload.objects.exists()
    assert not QueuedTask.objects.filter(task_type=SendScorecardTeam.task_type).exists()

    assert _bulk(event, overview.roster_token, confirm_legacy=True) == 1
    attempt = _settle(ScorecardAttempt.Status.ACCEPTED)
    assert attempt.address == SECONDARY
    coverage = dispatch_coverage(event)
    assert coverage is not None and not coverage.complete
    assert coverage.outstanding == 1 and coverage.accepted == {row.school_id: {attempt.payload.fingerprint}}
    row = _row()
    delivered = _recipient(row)
    with pytest.raises(DispatchConflictError, match="not ready to send"):
        _act(event, row, delivered, "send")
    with pytest.raises(DispatchConflictError, match="previously captured"):
        _act(event, row, delivered, "resend", confirm=True)


@pytest.mark.parametrize("send_current", [False, True], ids=["earlier-only", "newer-attempt"])
def test_archived_status_preserves_earlier_delivery_across_address_changes(
    event: Event, legacy_delivery: ScorecardDelivery, send_current: bool
) -> None:
    SchoolInfo.objects.update(contact_email=LOCAL_CASE_VARIANT)
    wire = dispatch.scorecard_address_key(UNICODE_ADDRESS)
    earlier = legacy_delivery.recipients.create(address=UNICODE_ADDRESS, address_key=wire)
    _record_earlier_receipt(event.pk, earlier.pk)

    row = _row()
    removed = _recipient(row, UNICODE_ADDRESS, enabled=False)
    assert _address_status(removed) == "Delivered (earlier mail) Inactive address"
    assert _address_status(_recipient(row, LOCAL_CASE_VARIANT)) == "No delivery record"
    _act(event, row, removed, "add", address=ASCII_ADDRESS)
    row = _row()
    restored = _recipient(row, ASCII_ADDRESS)
    assert restored.id != earlier.pk and all(r.address_key != wire for r in row.bulk_recipients)
    assert _address_status(restored) == "Delivered (earlier mail)"

    with pytest.raises(DispatchConflictError, match="Confirm sending the current scorecard"):
        _act(event, row, restored, "send_current")
    if send_current:
        _act(event, row, restored, "send_current", confirm=True)
        attempt = _settle(ScorecardAttempt.Status.FAILED)
        assert attempt.address == ASCII_ADDRESS
        attempt.detail = "550 Recipient rejected"
        attempt.save(update_fields=["detail"])
        # Older ledger rows can have stored keys that predate SMTP canonicalization.
        legacy_delivery.recipients.filter(pk=attempt.recipient_id).update(address_key=ASCII_ADDRESS)

    event.close()
    archived = dispatch_overview(event.pk).rows[0]
    for recipient in (_recipient(archived, ASCII_ADDRESS), _recipient(archived, UNICODE_ADDRESS, enabled=False)):
        status = _address_status(recipient)
        if send_current:
            assert "Not accepted by mail relay" in status and "Delivered (earlier mail)" not in status
            assert attempt.detail not in status
        else:
            assert "Delivered (earlier mail)" in status
        assert not (recipient.can_send or recipient.can_resend or recipient.can_send_current)


def test_individual_enqueue_does_not_freeze_other_schools_contacts(setup_event: Event) -> None:
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(other, "Other Example School", contact_email=SECONDARY)
    ServiceScore.objects.create(team=other, service_points=Decimal(275))
    event = _freeze(setup_event)

    row = _row()
    _act(event, row, _recipient(row), "send")

    SchoolInfo.objects.filter(team=other).update(contact_email=CORRECTED)
    assert _recipient(dispatch_overview().rows[1], CORRECTED).can_send


@pytest.mark.parametrize("roster_state", LOCKED_ROSTER_STATES)
def test_partial_official_cohort_never_sends_live_cards_for_omitted_schools(
    setup_event: Event, roster_state: Event.RosterState
) -> None:
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(other, "Other Example School", contact_email=SECONDARY)
    ServiceScore.objects.create(team=other, service_points=Decimal(275))
    event = setup_event
    Event.objects.filter(pk=event.pk).update(roster_state=roster_state)
    event.team_assignments.filter(team__team_number=1).update(prestart_score_evidence=True)
    overview = dispatch_overview()
    assert _recipient(overview.rows[1], SECONDARY).can_send
    standings = compute_standings()
    blocked = overview.rows[0]
    for action in ("send", "send_current"):
        with pytest.raises(DispatchConflictError, match="scoring or grading evidence from before Start"):
            _act(event, blocked, _recipient(blocked), action, confirm=True)
    assert not blocked.bulk_recipients
    assert _bulk(event, overview.roster_token) == 1
    assert _settle(ScorecardAttempt.Status.ACCEPTED).address == SECONDARY
    token_before_result = dispatch_overview().roster_token
    standing = next(score for score in standings if score.team.team_number == blocked.team_number)
    EventResult.objects.create(
        event=event,
        school_id=blocked.school_id,
        team_number=blocked.team_number,
        rank=standing.rank,
        total_score=standing.total_score,
        scorecard=serialize_scorecard(build_scorecard_context(standing, standings)),
    )

    with pytest.raises(DispatchConflictError, match="changed"):
        _bulk(event, token_before_result)
    overview = dispatch_overview()
    omitted = overview.rows[1]
    for action in ("send", "send_current"):
        with pytest.raises(DispatchConflictError, match="no recorded final scorecard"):
            _act(event, omitted, _recipient(omitted, SECONDARY), action, confirm=True)
    assert _bulk(event, overview.roster_token) == 1
    assert ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED).address == PRIMARY


@pytest.mark.parametrize("result_kind", ["valid", "wrong_slot", "wrong_school", "malformed"])
def test_saved_official_record_takes_precedence_over_live_scores(setup_event: Event, result_kind: str) -> None:
    event = setup_event
    event.roster_state = Event.RosterState.LEGACY
    event.save(update_fields=["roster_state"])
    row = _row()
    standings = compute_standings()
    standing = standings[0]
    snapshot = {} if result_kind == "malformed" else serialize_scorecard(build_scorecard_context(standing, standings))
    EventResult.objects.create(
        event=event,
        school_id=School.for_name("Unassigned School").pk if result_kind == "wrong_school" else row.school_id,
        team_number=row.team_number + (result_kind == "wrong_slot"),
        rank=standing.rank,
        total_score=standing.total_score,
        scorecard=snapshot,
    )
    ServiceScore.objects.update(service_points=Decimal(975))
    row = _row()
    if result_kind == "valid":
        _act(event, row, _recipient(row), "send")
        attempt = ScorecardAttempt.objects.get()
        assert attempt.address == PRIMARY
        assert "Total Score: 400.00" in attempt.payload.text_body
        _settle(ScorecardAttempt.Status.ACCEPTED)
        reviewed = _row()
        _act(event, reviewed, _recipient(reviewed), "send_current", confirm=True)
        replacement = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
        assert "Total Score: 400.00" in replacement.payload.text_body
        assert replacement.payload.fingerprint == attempt.payload.fingerprint
        assert ScorecardDelivery.objects.get().payload_id == attempt.payload_id
        return
    error = {
        "wrong_slot": "different team number",
        "wrong_school": "no recorded final scorecard",
        "malformed": "saved scorecard cannot be read",
    }[result_kind]
    with pytest.raises(DispatchConflictError, match=error):
        _act(event, row, _recipient(row), "send")
    ScorecardDispatch.objects.create(event=event, legacy=True)
    row = _row()
    with pytest.raises(DispatchConflictError, match=error):
        _act(event, row, _recipient(row), "send_current", confirm=True)
    assert not ScorecardAttempt.objects.exists()
    assert not ScorecardPayload.objects.exists()


def test_saved_card_remains_authoritative_when_live_scores_change(event: Event) -> None:
    row = _row()
    _act(event, row, _recipient(row), "send")
    original = _settle(ScorecardAttempt.Status.ACCEPTED)
    standings = compute_standings()
    standing = standings[0]
    EventResult.objects.create(
        event=event,
        school_id=row.school_id,
        team_number=row.team_number,
        rank=standing.rank,
        total_score=standing.total_score,
        scorecard=serialize_scorecard(build_scorecard_context(standing, standings)),
    )

    ServiceScore.objects.update(service_points=Decimal(975))
    reviewed = _row()
    _act(event, reviewed, _recipient(reviewed), "send_current", confirm=True)

    replacement = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    assert replacement.payload.fingerprint == original.payload.fingerprint
    assert ScorecardDelivery.objects.get().pk == original.payload.delivery_id


@transaction.atomic
def _pause(event: Event, *, nowait: bool = False) -> ScorecardDispatch:
    dispatch = ScorecardDispatch.objects.select_for_update(nowait=nowait).get(event=event)
    dispatch.paused_at = timezone.now()
    dispatch.revision += 1
    dispatch.save(update_fields=["paused_at", "revision"])
    ScorecardAttempt.objects.filter(status=ScorecardAttempt.Status.QUEUED).update(
        status=ScorecardAttempt.Status.PAUSED, detail="Authentication refused"
    )
    return dispatch


@pytest.mark.parametrize("closed", [False, True], ids=["open", "closed"])
def test_status_poll_keeps_resume_and_cancel_available_after_a_concurrent_pause(event: Event, closed: bool) -> None:
    assert _bulk(event, dispatch_overview().roster_token) == 1
    if closed:
        event.close()

    def pause_between_dispatch_and_attempt_reads(execute, sql, params, many, context):
        if f'FROM "{ScorecardAttempt._meta.db_table}"' in sql:
            with pytest.raises(OperationalError, match="could not obtain lock"):
                _commit_in_parallel(lambda: _pause(event, nowait=True))
        return execute(sql, params, many, context)

    with connection.execute_wrapper(pause_between_dispatch_and_attempt_reads):
        before = dispatch_overview(event.pk)
    assert before.processing
    assert before.dispatch is not None and before.dispatch.paused_at is None
    _commit_in_parallel(lambda: _pause(event))

    after = dispatch_overview(event.pk)
    assert not after.processing and after.can_resume
    assert _recipient(after.rows[0]).can_cancel


def test_resume_checks_destination_of_old_unicode_attempt(event: Event) -> None:
    SchoolInfo.objects.update(contact_email=UNICODE_ADDRESS)
    assert _bulk(event, dispatch_overview().roster_token) == 1
    paused = _pause(event)
    attempt = ScorecardAttempt.objects.get()
    event.close()
    SchoolInfo.objects.update(contact_email=CORRECTED)
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(other, "Other Example School", contact_email=ASCII_ADDRESS)

    overview = dispatch_overview(event.pk)
    assert not overview.can_resume
    assert _recipient(overview.rows[0], UNICODE_ADDRESS).resume_conflict
    with pytest.raises(DispatchConflictError, match="conflicts with another school's contact"):
        resume_dispatch(event_id=event.pk, revision=paused.revision)
    attempt.refresh_from_db()
    assert attempt.status == ScorecardAttempt.Status.PAUSED


@pytest.mark.parametrize("conflicting_address", [False, True])
def test_closed_event_can_cancel_one_paused_address_and_resume_the_other(
    event: Event, conflicting_address: bool
) -> None:
    SchoolInfo.objects.update(secondary_email=SECONDARY)
    assert _bulk(event, dispatch_overview().roster_token) == 1
    dispatch = _pause(event)
    original = ScorecardAttempt.objects.get(address=SECONDARY)
    event.close()

    if conflicting_address:
        SchoolInfo.objects.update(contact_email=CORRECTED)
        other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
        set_team_school(other, "Other Example School", contact_email=PRIMARY.upper())
        with pytest.raises(DispatchConflictError, match="conflicts with another school's contact"):
            resume_dispatch(event_id=event.pk, revision=dispatch.revision)
        assert ScorecardAttempt.objects.filter(status=ScorecardAttempt.Status.PAUSED).count() == 2

    overview = dispatch_overview(event.pk)
    row = overview.rows[0]
    assert overview.can_resume is not conflicting_address
    assert overview.resume_conflict is conflicting_address
    assert not overview.processing
    primary = _recipient(row)
    assert primary.can_cancel
    assert primary.resume_conflict is conflicting_address
    with pytest.raises(DispatchConflictError, match="Confirm"):
        _act(event, row, primary, "cancel_paused")
    _act(event, row, primary, "cancel_paused", confirm=True)
    canceled = ScorecardAttempt.objects.get(address=PRIMARY)
    assert canceled.status == ScorecardAttempt.Status.CANCELED
    assert canceled.reconciled_by == "gold"
    assert canceled.reconciled_at is not None
    with pytest.raises(DispatchConflictError, match="changed"):
        _act(event, row, primary, "cancel_paused", confirm=True)

    assert resume_dispatch(event_id=event.pk, revision=dispatch.revision) == 1
    resumed = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    assert (resumed.pk, resumed.address, resumed.payload_id) == (original.pk, SECONDARY, original.payload_id)
    assert not resumed.detail
    assert resumed.task_id != original.task_id
    canceled.refresh_from_db()
    assert canceled.status == ScorecardAttempt.Status.CANCELED

    row = dispatch_overview(event.pk).rows[0]
    with pytest.raises(DispatchConflictError, match="changed"):
        _act(event, row, _recipient(row), "send_current", confirm=True)
    assert ScorecardAttempt.objects.count() == 2


def test_paused_dispatch_refuses_new_work_for_other_schools(setup_event: Event) -> None:
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(other, "Other Example School", contact_email=SECONDARY)
    ServiceScore.objects.create(team=other, service_points=Decimal(300))
    event = _freeze(setup_event)
    row = _row()
    _act(event, row, _recipient(row), "send")
    ready = next(row for row in dispatch_overview(event.pk).rows if row.team_number == other.team_number)
    assert _recipient(ready, SECONDARY).can_send
    _pause(event)

    overview = dispatch_overview(event.pk)
    other_row = next(row for row in overview.rows if row.team_number == other.team_number)
    with pytest.raises(DispatchConflictError, match="not ready to send"):
        _act(event, other_row, _recipient(other_row, SECONDARY), "send")
    with pytest.raises(DispatchConflictError, match="mail is paused"):
        _bulk(event, overview.roster_token)
    attempt = ScorecardAttempt.objects.get()
    assert attempt.status == ScorecardAttempt.Status.PAUSED
    assert QueuedTask.objects.filter(task_type=SendScorecardTeam.task_type).count() == 1
