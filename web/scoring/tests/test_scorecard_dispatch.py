"""Durable Gold scorecard actions do not depend on a mail or worker process."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from html import unescape

import pytest
from django.core.exceptions import ValidationError
from django.db import OperationalError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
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


def _act(event: Event, row: DeliveryRow, recipient: RecipientRow, action: str, *, confirm: bool = False) -> None:
    delivery_action(
        event_id=event.pk,
        team_number=row.team_number,
        school_id=row.school_id,
        token=row.token,
        action=action,
        actor="gold",
        recipient_id=recipient.id,
        attempt_id=recipient.latest.pk if recipient.latest else None,
        confirm=confirm,
    )


def _team_action(
    event: Event,
    row: DeliveryRow,
    *,
    action: str = "send_team",
    addresses: tuple[str, ...] | None = None,
    confirm: bool = True,
    custom_message: str = "",
) -> None:
    delivery_action(
        event_id=event.pk,
        team_number=row.team_number,
        school_id=row.school_id,
        token=row.token,
        action=action,
        actor="gold",
        addresses=tuple(r.address if r else "" for r in row.email_slots) if addresses is None else addresses,
        confirm=confirm,
        custom_message=custom_message,
    )


def _bulk(event: Event, roster_token: str) -> int:
    return queue_unsent(event_id=event.pk, roster_token=roster_token, actor="gold")


def _settle(status: ScorecardAttempt.Status, address: str | None = None) -> ScorecardAttempt:
    queued = ScorecardAttempt.objects.filter(status=ScorecardAttempt.Status.QUEUED)
    attempt = queued.get() if address is None else queued.get(address=address)
    attempt.status = status
    attempt.started_at = attempt.finished_at = timezone.now()
    attempt.save(update_fields=["status", "started_at", "finished_at"])
    return attempt


@pytest.mark.parametrize("flagged", [True, False])
def test_upgrade_keeps_prior_attempts_and_recaptures_only_flagged_bulk_copies(event, flagged):
    assert _bulk(event, dispatch_overview().roster_token) == 1
    first = _settle(ScorecardAttempt.Status.ACCEPTED)
    ServiceScore.objects.update(service_points=250)
    SchoolInfo.objects.update(secondary_email=SECONDARY)

    latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        apps = MigrationExecutor(connection).migrate([("registration", "0020_review_score_owners")]).apps
        assignments = apps.get_model("registration", "EventTeamAssignment").objects
        assignments.filter(event_id=event.pk).update(needs_score_review=flagged)
    finally:
        MigrationExecutor(connection).migrate(latest)

    assert _bulk(event, dispatch_overview().roster_token) == 1
    second = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    assert second.address == SECONDARY
    assert f"Total Score: {250 if flagged else 400}.00" in second.payload.text_body
    original = ScorecardAttempt.objects.get(pk=first.pk)
    assert original.status == ScorecardAttempt.Status.ACCEPTED
    assert original.payload_id == first.payload_id
    assert "Total Score: 400.00" in original.payload.text_body


@pytest.mark.parametrize("roster_state", LOCKED_ROSTER_STATES)
def test_unknown_must_be_reconciled_even_after_same_address_is_edited(
    event: Event, roster_state: Event.RosterState
) -> None:
    Event.objects.filter(pk=event.pk).update(roster_state=roster_state)
    ScorecardDispatch.objects.create(event=event, legacy=True)
    row = _row()
    _team_action(event, row)
    ambiguous = _settle(ScorecardAttempt.Status.UNKNOWN)
    assert _bulk(event, dispatch_overview().roster_token) == 0

    row = _row()
    with pytest.raises(DispatchConflictError, match="Reconcile"):
        _team_action(event, row, addresses=(PRIMARY, CORRECTED))
    assert not ScorecardAttempt.objects.filter(status=ScorecardAttempt.Status.QUEUED).exists()
    _team_action(event, row, action="save_team", addresses=(DOMAIN_CASE_VARIANT, ""))
    edited = _row()
    with pytest.raises(DispatchConflictError, match="Reconcile"):
        _team_action(event, edited)
    _act(event, edited, _recipient(edited, DOMAIN_CASE_VARIANT), "reconcile_failed", confirm=True)
    with pytest.raises(DispatchConflictError, match="changed"):
        _team_action(event, edited)

    _team_action(event, _row())
    retry = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    ambiguous.refresh_from_db()
    assert (ambiguous.status, ambiguous.reconciliation, ambiguous.address) == ("unknown", "failed", PRIMARY)
    assert retry.address == DOMAIN_CASE_VARIANT
    assert retry.recipient_id == ambiguous.recipient_id


def test_removed_unknown_destination_stays_reconcilable_without_blocking_other_addresses(event: Event) -> None:
    _team_action(event, _row())
    original = _settle(ScorecardAttempt.Status.UNKNOWN)

    _team_action(event, _row(), addresses=(CORRECTED, ""))
    queued = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    assert queued.address == CORRECTED and queued.recipient_id != original.recipient_id
    row = _row()
    previous = _recipient(row, enabled=False)
    assert previous.latest == original and previous.can_reconcile
    assert _recipient(row, CORRECTED).latest == queued


def test_case_distinct_local_parts_have_independent_attempts_and_coverage(event: Event) -> None:
    SchoolInfo.objects.update(contact_email=UNICODE_ADDRESS, secondary_email=LOCAL_CASE_VARIANT)
    _team_action(event, _row())
    accepted = _settle(ScorecardAttempt.Status.ACCEPTED, UNICODE_ADDRESS)
    failed = _settle(ScorecardAttempt.Status.FAILED, LOCAL_CASE_VARIANT)
    row = _row()
    assert _recipient(row, UNICODE_ADDRESS).latest == accepted
    assert _recipient(row, LOCAL_CASE_VARIANT).latest == failed
    coverage = dispatch_coverage(event)
    assert coverage is not None and coverage.outstanding == 1 and not coverage.complete
    assert failed.payload_id == accepted.payload_id
    assert failed.recipient_id != accepted.recipient_id


def test_corrected_address_sends_current_card_without_editing_school_contacts(event: Event) -> None:
    _team_action(event, _row(), custom_message="First advisory")
    first = _settle(ScorecardAttempt.Status.ACCEPTED)
    ServiceScore.objects.update(service_points=Decimal(975))

    _team_action(event, _row(), addresses=(CORRECTED, ""), custom_message="Updated advisory")
    corrected = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    assert corrected.address == CORRECTED and corrected.recipient_id != first.recipient_id
    assert corrected.payload.fingerprint != first.payload.fingerprint
    assert "Updated advisory" in corrected.payload.text_body
    assert "First advisory" in first.payload.text_body
    assert SchoolInfo.objects.get().contact_email == PRIMARY
    old = _recipient(_row(), enabled=False)
    assert old.latest == first and old.id == first.recipient_id


@pytest.mark.parametrize("roster_state", LOCKED_ROSTER_STATES)
def test_team_send_and_resend_share_one_current_card_across_all_contacts(
    event: Event, roster_state: Event.RosterState
) -> None:
    Event.objects.filter(pk=event.pk).update(roster_state=roster_state)
    SchoolInfo.objects.update(secondary_email=SECONDARY)
    row = _row()
    assert not row.resend
    _team_action(event, row, addresses=(SECONDARY, PRIMARY, CORRECTED), custom_message="First advisory")
    original = _settle(ScorecardAttempt.Status.ACCEPTED, PRIMARY)
    accepted = _settle(ScorecardAttempt.Status.ACCEPTED, SECONDARY)
    extra = _settle(ScorecardAttempt.Status.ACCEPTED, CORRECTED)
    assert {original.task_id, accepted.task_id, extra.task_id} == {original.task_id}
    assert {original.payload_id, accepted.payload_id, extra.payload_id} == {original.payload_id}
    assert "First advisory" in original.payload.text_body
    ServiceScore.objects.update(service_points=Decimal(975))

    row = _row()
    assert row.resend
    assert [r.address for r in row.email_slots if r] == [PRIMARY, SECONDARY, CORRECTED]
    with pytest.raises(DispatchConflictError, match="changed"):
        _team_action(event, row, addresses=(PRIMARY, SECONDARY))
    _team_action(event, row, action="save_team", addresses=(CORRECTED, SECONDARY, PRIMARY))
    assert _row().token == row.token  # Swapping fields does not replace their recipient identities.
    _team_action(event, row, custom_message="Updated advisory")
    updated = list(ScorecardAttempt.objects.filter(status=ScorecardAttempt.Status.QUEUED))
    assert {attempt.recipient_id for attempt in updated} == {r.recipient_id for r in (original, accepted, extra)}
    assert len(updated) == 3
    assert len({attempt.task_id for attempt in updated}) == len({attempt.payload_id for attempt in updated}) == 1
    assert updated[0].payload.fingerprint != original.payload.fingerprint
    assert "Updated advisory" in updated[0].payload.text_body
    assert QueuedTask.objects.filter(task_type=SendScorecardTeam.task_type).count() == 2


@pytest.mark.parametrize(
    ("addresses", "error", "message"),
    [
        ((PRIMARY,), DispatchConflictError, "changed"),
        ((CORRECTED, "not-an-address"), ValidationError, "valid email"),
        ((UNICODE_ADDRESS, ASCII_ADDRESS), ValidationError, "already on this scorecard"),
        (("", " "), ValidationError, "at least one email address"),
    ],
)
def test_invalid_team_send_does_not_save_any_contact_or_queue_work(
    event: Event, addresses: tuple[str, ...], error: type[Exception], message: str
) -> None:
    row = _row()
    with pytest.raises(error, match=message):
        _team_action(event, row, addresses=addresses)
    assert [r.address if r else "" for r in _row().email_slots] == [PRIMARY, ""]
    assert not ScorecardDelivery.objects.exists()
    assert not ScorecardPayload.objects.exists()
    assert not ScorecardAttempt.objects.exists()
    assert not QueuedTask.objects.filter(task_type=SendScorecardTeam.task_type).exists()


def test_failed_card_capture_rolls_back_the_requested_contact_changes(event: Event, monkeypatch) -> None:
    row = _row()
    _team_action(event, row, action="save_team", addresses=(PRIMARY, SECONDARY))
    row = _row()

    monkeypatch.setattr(dispatch, "render_to_string", lambda *_: "Broken\nsubject")
    with pytest.raises(DispatchConflictError, match="mail subject"):
        _team_action(event, row, addresses=(CORRECTED, ""))

    assert [recipient.address for recipient in _row().email_slots if recipient] == [PRIMARY, SECONDARY]
    assert not ScorecardPayload.objects.exists()
    assert not ScorecardAttempt.objects.exists()


def test_save_allows_clearing_contacts_and_team_send_can_add_them_again(event: Event) -> None:
    row = _row()
    _team_action(event, row, action="save_team", addresses=("", " "))
    row = _row()
    assert row.email_slots == [None, None]
    assert [r.address for r in row.recipients if not r.enabled] == [PRIMARY]
    assert not row.other_recipients
    assert _bulk(event, dispatch_overview().roster_token) == 0
    assert not ScorecardPayload.objects.exists()

    _team_action(event, row, addresses=("", CORRECTED))
    assert ScorecardAttempt.objects.get().address == CORRECTED
    assert SchoolInfo.objects.get().contact_email == PRIMARY


def test_unchanged_address_edit_preserves_registration_contact_updates(event: Event) -> None:
    row = _row()
    _team_action(event, row, action="save_team", addresses=(f" {PRIMARY} ", ""))
    SchoolInfo.objects.update(contact_email=CORRECTED)

    with pytest.raises(DispatchConflictError, match="changed"):
        _team_action(event, row)
    assert _bulk(event, dispatch_overview().roster_token) == 1
    assert ScorecardAttempt.objects.get().address == CORRECTED


@pytest.mark.parametrize("first_action", ["save_team", "send_team"])
def test_correcting_untouched_default_after_edit_or_capture_changes_new_delivery(
    event: Event, first_action: str
) -> None:
    SchoolInfo.objects.update(secondary_email=SECONDARY)
    initial = _row()
    override = "entered@example.edu"
    addresses = (override, SECONDARY) if first_action == "save_team" else (PRIMARY, SECONDARY)
    _team_action(event, initial, action=first_action, addresses=addresses)
    original = None
    if first_action == "send_team":
        original = _settle(ScorecardAttempt.Status.ACCEPTED, PRIMARY)
        _settle(ScorecardAttempt.Status.ACCEPTED, SECONDARY)
    reviewed = dispatch_overview()
    before = reviewed.rows[0]
    SchoolInfo.objects.update(secondary_email=CORRECTED)

    with pytest.raises(DispatchConflictError, match="changed"):
        _team_action(event, before)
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
    _team_action(event, _row())
    SchoolInfo.objects.update(contact_email=ASCII_ADDRESS)
    original = _settle(ScorecardAttempt.Status.ACCEPTED)
    assert original.address == UNICODE_ADDRESS

    row = _row()
    recipient = _recipient(row, ASCII_ADDRESS)
    assert recipient.latest == original
    _team_action(event, row)
    queued = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    assert queued.address == ASCII_ADDRESS and queued.recipient_id == original.recipient_id
    assert queued.payload.fingerprint == original.payload.fingerprint
    original.refresh_from_db()
    assert original.address == UNICODE_ADDRESS


def test_old_default_requires_explicit_opt_in_and_keeps_unresolved_history(event: Event) -> None:
    _team_action(event, _row())
    original = _settle(ScorecardAttempt.Status.UNKNOWN)
    SchoolInfo.objects.update(contact_email=CORRECTED)

    row = _row()
    inactive = _recipient(row, enabled=False)
    assert inactive.can_reconcile
    _team_action(event, row, action="save_team", addresses=(CORRECTED, PRIMARY))

    row = _row()
    restored = _recipient(row)
    assert restored.latest == original and restored.id == original.recipient_id
    with pytest.raises(DispatchConflictError, match="Reconcile"):
        _team_action(event, row)
    assert not ScorecardAttempt.objects.filter(status=ScorecardAttempt.Status.QUEUED).exists()
    _act(event, row, restored, "reconcile_failed", confirm=True)
    _team_action(event, _row())
    queued = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED, address=PRIMARY)
    assert queued.recipient_id == restored.id
    corrected = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED, address=CORRECTED)
    assert corrected.task_id == queued.task_id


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
        assert recipient.address_conflict and row.can_send_team
        with pytest.raises(DispatchConflictError, match="conflicts with another school's contact"):
            _team_action(event, row, addresses=(CORRECTED, recipient.address))
    assert not ScorecardDelivery.objects.exists()
    assert _bulk(event, preview.roster_token) == 0
    assert not ScorecardAttempt.objects.exists()


def test_idna_registered_and_unlisted_overrides(setup_event: Event) -> None:
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(other, "Other Example School", contact_email=ASCII_ADDRESS)
    event = _freeze(setup_event)
    row = _row()
    with pytest.raises(DispatchConflictError, match="conflicts with another school's contact"):
        _team_action(event, row, action="save_team", addresses=(UNICODE_ADDRESS, ""))
    assert not ScorecardDelivery.objects.exists()

    SchoolInfo.objects.filter(team=other).update(contact_email=SECONDARY)
    _team_action(event, row, action="save_team", addresses=(UNICODE_ADDRESS, ""))
    _team_action(event, _row())
    accepted = _settle(ScorecardAttempt.Status.ACCEPTED)
    row = _row()
    _team_action(event, row, action="save_team", addresses=(ASCII_ADDRESS, ""))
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
    _team_action(event, row, action="save_team", addresses=(UNICODE_ADDRESS, SECONDARY))
    stale = dispatch_overview()
    SchoolInfo.objects.filter(team_id=row.team_id).update(contact_email=CORRECTED)
    set_team_school(claimant, "Other Example School", contact_email=LOCAL_CASE_VARIANT)

    with pytest.raises(DispatchConflictError, match="changed"):
        _bulk(event, stale.roster_token)
    preview = dispatch_overview()
    row = preview.rows[0]
    blocked = _recipient(row, UNICODE_ADDRESS)
    assert blocked.address_conflict and row.can_send_team
    assert {r.address_key for r in row.bulk_recipients} == {CORRECTED, SECONDARY}
    with pytest.raises(DispatchConflictError, match="conflicts with another school's contact"):
        _team_action(event, row)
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
    _team_action(event, _row())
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


def test_unranked_school_cannot_send_via_bulk_or_team_action(event: Event) -> None:
    ScoringExclusion.objects.create(team=Team.objects.get(team_number=1))
    overview = dispatch_overview()
    row = overview.rows[0]
    assert not row.can_send_team
    with pytest.raises(DispatchConflictError, match="not ranked"):
        _team_action(event, row)
    assert _bulk(event, overview.roster_token) == 0
    assert not ScorecardAttempt.objects.exists()


@pytest.mark.parametrize("bulk_first", [True, False])
def test_bulk_and_team_actions_cannot_queue_overlapping_attempts(event: Event, bulk_first: bool) -> None:
    SchoolInfo.objects.update(secondary_email=SECONDARY)
    overview = dispatch_overview()
    row = overview.rows[0]
    if bulk_first:
        assert _bulk(event, overview.roster_token) == 1
        with pytest.raises(DispatchConflictError, match="changed"):
            _team_action(event, row)
        assert ScorecardAttempt.objects.values("task_id").distinct().order_by().count() == 1
    else:
        _team_action(event, row)
        with pytest.raises(DispatchConflictError, match="changed"):
            _bulk(event, overview.roster_token)
        assert _bulk(event, dispatch_overview().roster_token) == 0
        _settle(ScorecardAttempt.Status.ACCEPTED, PRIMARY)
        _settle(ScorecardAttempt.Status.ACCEPTED, SECONDARY)
        assert _bulk(event, dispatch_overview().roster_token) == 0
    assert set(ScorecardAttempt.objects.values_list("address", flat=True)) == {PRIMARY, SECONDARY}
    assert ScorecardAttempt.objects.count() == 2


def test_bulk_queues_a_legacy_contact_without_a_delivery_record(event: Event) -> None:
    ScorecardDispatch.objects.create(event=event, legacy=True)
    overview = dispatch_overview()
    assert _recipient(overview.rows[0]).legacy_untracked
    assert _bulk(event, overview.roster_token) == 1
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
def test_team_resend_preserves_earlier_receipts_and_delivers_to_all_current_contacts(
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

    row = _row()
    assert row.resend and row.can_send_team
    with pytest.raises(DispatchConflictError, match="Confirm"):
        _team_action(event, row, confirm=False)
    assert not ScorecardPayload.objects.exists()
    assert not QueuedTask.objects.filter(task_type=SendScorecardTeam.task_type).exists()

    ServiceScore.objects.update(service_points=Decimal(575))
    _team_action(event, row)
    original = _settle(ScorecardAttempt.Status.ACCEPTED, PRIMARY)
    secondary = _settle(ScorecardAttempt.Status.ACCEPTED, SECONDARY)
    assert original.recipient_id == earlier.pk and original.task_id == secondary.task_id
    assert "Total Score: 575.00" in original.payload.text_body
    with pytest.raises(DispatchConflictError, match="changed"):
        _team_action(event, row)

    assert _bulk(event, dispatch_overview().roster_token) == 0
    assert list(receipts.values()) == imported

    SchoolInfo.objects.update(school=School.for_name("New School"))
    row = _row()
    assert not row.can_send_team
    with pytest.raises(DispatchConflictError, match="unavailable"):
        _team_action(event, row)


def _address_status(recipient: RecipientRow) -> str:
    rendered = render_to_string("scoring/_scorecard_recipient_status.html", {"recipient": recipient})
    return " ".join(unescape(strip_tags(rendered)).split())


def test_finish_and_close_out_count_earlier_delivery_but_not_a_new_unconfirmed_send(
    event: Event, legacy_delivery: ScorecardDelivery
) -> None:
    from registration.close_out_checks import CloseOutWarning, close_out_warnings
    from registration.services import close_out_capture
    from registration.stage import Action, event_stage

    earlier = legacy_delivery.recipients.create(address=PRIMARY, address_key=PRIMARY)
    _record_earlier_receipt(event.pk, earlier.pk)
    coverage = dispatch_coverage(event)
    assert coverage is not None and coverage.complete and not coverage.accepted
    assert event_stage().next_action == Action.CLOSE_OUT
    assert close_out_warnings(event, close_out_capture(event)) == []

    _team_action(event, _row())
    _settle(ScorecardAttempt.Status.UNKNOWN)
    assert event_stage().next_action == Action.FINISH
    assert close_out_warnings(event, close_out_capture(event)) == [
        CloseOutWarning("1 address still needs delivery review.", "scoring:email_scorecards")
    ]


@pytest.mark.parametrize("status", [ScorecardAttempt.Status.FAILED, ScorecardAttempt.Status.CANCELED])
def test_an_unsent_resend_preserves_prior_delivery_without_claiming_a_version(
    event: Event, legacy_delivery: ScorecardDelivery, status: ScorecardAttempt.Status
) -> None:
    earlier = legacy_delivery.recipients.create(address=PRIMARY, address_key=PRIMARY)
    _record_earlier_receipt(event.pk, earlier.pk)
    _team_action(event, _row())
    pending = dispatch_coverage(event)
    assert pending is not None and pending.outstanding == 1
    _settle(status)
    coverage = dispatch_coverage(event)
    assert coverage is not None and coverage.complete and not coverage.accepted
    assert _recipient(_row()).latest.status == status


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
        _bulk(event, stale_token)
    overview = dispatch_overview()
    row = overview.rows[0]
    assert _address_status(_recipient(row)) == "Delivered"
    assert _address_status(_recipient(row, SECONDARY)) == "Unknown"
    coverage = dispatch_coverage(event)
    assert coverage is not None and coverage.outstanding == 1 and not coverage.complete
    assert not ScorecardPayload.objects.exists()
    assert not QueuedTask.objects.filter(task_type=SendScorecardTeam.task_type).exists()

    assert _bulk(event, overview.roster_token) == 1
    attempt = _settle(ScorecardAttempt.Status.ACCEPTED)
    assert attempt.address == SECONDARY
    coverage = dispatch_coverage(event)
    assert coverage is not None and coverage.complete
    assert coverage.outstanding == 0 and coverage.accepted == {row.school_id: {attempt.payload.fingerprint}}
    assert _bulk(event, dispatch_overview().roster_token) == 0
    assert ScorecardAttempt.objects.count() == 1
    assert _row().resend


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
    assert _address_status(removed) == "Delivered Inactive address"
    assert _address_status(_recipient(row, LOCAL_CASE_VARIANT)) == "Unknown"
    _team_action(event, row, action="save_team", addresses=(LOCAL_CASE_VARIANT, ASCII_ADDRESS))
    row = _row()
    restored = _recipient(row, ASCII_ADDRESS)
    assert restored.id == earlier.pk and all(r.address_key != wire for r in row.bulk_recipients)
    assert _address_status(restored) == "Delivered"

    with pytest.raises(DispatchConflictError, match="Confirm"):
        _team_action(event, row, confirm=False)
    if send_current:
        _team_action(event, row)
        attempt = _settle(ScorecardAttempt.Status.FAILED, ASCII_ADDRESS)
        _settle(ScorecardAttempt.Status.ACCEPTED, LOCAL_CASE_VARIANT)
        assert attempt.address == ASCII_ADDRESS
        attempt.detail = "550 Recipient rejected"
        attempt.save(update_fields=["detail"])

    event.close()
    archived = dispatch_overview(event.pk).rows[0]
    recipient = _recipient(archived, ASCII_ADDRESS)
    status = _address_status(recipient)
    assert recipient.id == earlier.pk and recipient.legacy_delivered
    if send_current:
        assert recipient.latest == attempt
        assert "Resend failed" in status and attempt.detail in status
    else:
        assert status == "Delivered"
    assert not archived.can_send_team


def test_old_duplicate_keeps_its_receipt_and_accepted_card_when_current_attempt_fails(event: Event) -> None:
    SchoolInfo.objects.update(contact_email=UNICODE_ADDRESS)
    _team_action(event, _row())
    accepted = _settle(ScorecardAttempt.Status.ACCEPTED)
    earlier = accepted.recipient
    earlier.address_key = UNICODE_ADDRESS
    earlier.enabled = False
    earlier.save(update_fields=["address_key", "enabled"])
    current = earlier.delivery.recipients.create(
        address=ASCII_ADDRESS, address_key=dispatch.scorecard_address_key(ASCII_ADDRESS), bulk_eligible=False
    )
    _record_earlier_receipt(event.pk, earlier.pk)

    _team_action(event, _row())
    failed = _settle(ScorecardAttempt.Status.FAILED)
    row = _row()
    recipient = _recipient(row, ASCII_ADDRESS)
    assert (failed.recipient_id, failed.address) == (current.pk, ASCII_ADDRESS)
    assert (recipient.latest, recipient.legacy_delivered) == (failed, True)
    assert _recipient(row, UNICODE_ADDRESS, enabled=False).id == earlier.pk
    coverage = dispatch_coverage(event)
    assert coverage is not None and coverage.complete
    assert coverage.accepted == {row.school_id: {accepted.payload.fingerprint}}

    event.close()
    archived = dispatch_overview(event.pk).rows[0]
    assert _recipient(archived, ASCII_ADDRESS).legacy_delivered
    assert _recipient(archived, UNICODE_ADDRESS, enabled=False).legacy_delivered


def test_team_enqueue_does_not_freeze_other_schools_contacts(setup_event: Event) -> None:
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(other, "Other Example School", contact_email=SECONDARY)
    ServiceScore.objects.create(team=other, service_points=Decimal(275))
    event = _freeze(setup_event)

    _team_action(event, _row())

    SchoolInfo.objects.filter(team=other).update(contact_email=CORRECTED)
    other_row = dispatch_overview().rows[1]
    assert (other_row.email_slots[0], other_row.can_send_team) == (_recipient(other_row, CORRECTED), True)


def test_other_teams_mail_activity_invalidates_bulk_token_but_not_team_token(setup_event: Event) -> None:
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(other, "Other Example School", contact_email=SECONDARY)
    ServiceScore.objects.create(team=other, service_points=Decimal(275))
    event = _freeze(setup_event)

    overview = dispatch_overview()
    first, second = overview.rows
    _team_action(event, first)
    paused = _pause(event)
    assert resume_dispatch(event_id=event.pk, revision=paused.revision) == 1
    _settle(ScorecardAttempt.Status.ACCEPTED, PRIMARY)

    with pytest.raises(DispatchConflictError, match="changed"):
        _bulk(event, overview.roster_token)
    _team_action(event, second)
    assert ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED).address == SECONDARY


@pytest.mark.parametrize("roster_state", LOCKED_ROSTER_STATES)
def test_partial_official_cohort_never_sends_live_cards_for_omitted_schools(
    setup_event: Event, roster_state: Event.RosterState
) -> None:
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(other, "Other Example School", contact_email=SECONDARY)
    ServiceScore.objects.create(team=other, service_points=Decimal(275))
    event = setup_event
    Event.objects.filter(pk=event.pk).update(roster_state=roster_state)
    overview = dispatch_overview()
    assert overview.rows[1].can_send_team
    standings = compute_standings()
    saved, other_row = overview.rows
    _team_action(event, other_row)
    assert _settle(ScorecardAttempt.Status.ACCEPTED).address == SECONDARY
    token_before_result = dispatch_overview().roster_token
    standing = next(score for score in standings if score.team.team_number == saved.team_number)
    EventResult.objects.create(
        event=event,
        school_id=saved.school_id,
        team_number=saved.team_number,
        rank=standing.rank,
        total_score=standing.total_score,
        scorecard=serialize_scorecard(build_scorecard_context(standing, standings)),
    )

    with pytest.raises(DispatchConflictError, match="changed"):
        _bulk(event, token_before_result)
    overview = dispatch_overview()
    omitted = overview.rows[1]
    with pytest.raises(DispatchConflictError, match="no recorded final scorecard"):
        _team_action(event, omitted)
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
        _team_action(event, row)
        attempt = ScorecardAttempt.objects.get()
        assert attempt.address == PRIMARY
        assert "Total Score: 400.00" in attempt.payload.text_body
        _settle(ScorecardAttempt.Status.ACCEPTED)
        _team_action(event, _row())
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
        _team_action(event, row)
    ScorecardDispatch.objects.create(event=event, legacy=True)
    row = _row()
    with pytest.raises(DispatchConflictError, match=error):
        _team_action(event, row)
    assert not ScorecardAttempt.objects.exists()
    assert not ScorecardPayload.objects.exists()


def test_saved_card_remains_authoritative_when_live_scores_change(event: Event) -> None:
    row = _row()
    _team_action(event, row)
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
    _team_action(event, _row())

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
        _team_action(event, row)
    assert ScorecardAttempt.objects.count() == 2


def test_paused_dispatch_refuses_new_work_for_other_schools(setup_event: Event) -> None:
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(other, "Other Example School", contact_email=SECONDARY)
    ServiceScore.objects.create(team=other, service_points=Decimal(300))
    event = _freeze(setup_event)
    _team_action(event, _row())
    ready = next(row for row in dispatch_overview(event.pk).rows if row.team_number == other.team_number)
    assert ready.can_send_team
    _pause(event)

    overview = dispatch_overview(event.pk)
    other_row = next(row for row in overview.rows if row.team_number == other.team_number)
    with pytest.raises(DispatchConflictError, match="changed"):
        _team_action(event, ready)
    with pytest.raises(DispatchConflictError, match="mail is paused"):
        _team_action(event, other_row)
    with pytest.raises(DispatchConflictError, match="mail is paused"):
        _bulk(event, overview.roster_token)
    attempt = ScorecardAttempt.objects.get()
    assert attempt.status == ScorecardAttempt.Status.PAUSED
    assert QueuedTask.objects.filter(task_type=SendScorecardTeam.task_type).count() == 1
