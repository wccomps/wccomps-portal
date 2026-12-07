"""Durable Gold scorecard actions do not depend on a mail or worker process."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal

import pytest
from django.db import connection, transaction
from django.utils import timezone
from orange_team.models import OrangeCheck, OrangeCheckCriterion
from registration.models import Event, EventResult, Season
from registration.services import remove_team_school, set_team_school

from core.models import QueuedTask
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
ASCII_ADDRESS = "coach@xn--bcher-kva.example"


@pytest.fixture
def event(unit_modifiers) -> Event:
    season = Season.objects.create(name="Test season", year=2026, is_active=True)
    event = Event.objects.create(
        season=season, name="Test event", event_type="invitational", date=date(2026, 3, 5), is_active=True
    )
    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    set_team_school(team, "Example School", contact_email=PRIMARY)
    ServiceScore.objects.create(team=team, service_points=Decimal(400))
    return event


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


def test_unknown_must_be_reconciled_even_after_same_address_is_edited(event: Event) -> None:
    row = _row()
    _act(event, row, _recipient(row), "send")
    ambiguous = _settle(ScorecardAttempt.Status.UNKNOWN)

    row = _row()
    with pytest.raises(DispatchConflictError, match="Reconcile"):
        _act(event, row, _recipient(row), "resend", confirm=True)
    _act(event, row, _recipient(row), "edit", address=PRIMARY.upper())
    edited = _row()
    with pytest.raises(DispatchConflictError, match="Reconcile"):
        _act(event, edited, _recipient(edited, PRIMARY.upper()), "resend", confirm=True)
    _act(event, edited, _recipient(edited, enabled=False), "reconcile_failed", confirm=True)
    with pytest.raises(DispatchConflictError, match="changed"):
        _act(event, edited, _recipient(edited, PRIMARY.upper()), "resend", confirm=True)

    reconciled = _row()
    _act(event, reconciled, _recipient(reconciled, PRIMARY.upper()), "resend", confirm=True)
    retry = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    ambiguous.refresh_from_db()
    assert (ambiguous.status, ambiguous.reconciliation, ambiguous.address) == ("unknown", "failed", PRIMARY)
    assert retry.address == PRIMARY.upper()
    assert retry.payload_id == ambiguous.payload_id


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


def test_resending_an_old_version_does_not_replace_the_default_for_new_addresses(event: Event) -> None:
    SchoolInfo.objects.update(secondary_email=SECONDARY)
    row = _row()
    _act(event, row, _recipient(row), "send", custom_message="First advisory")
    original = _settle(ScorecardAttempt.Status.ACCEPTED)
    ServiceScore.objects.update(service_points=Decimal(975))

    row = _row()
    _act(event, row, _recipient(row), "add", address=CORRECTED)
    row = _row()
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
    assert (queued.address, queued.payload_id) == (SECONDARY, updated.payload_id)


def test_unchanged_address_edit_preserves_registration_contact_updates(event: Event) -> None:
    row = _row()
    _act(event, row, _recipient(row), "edit", address=f" {PRIMARY} ")
    SchoolInfo.objects.update(contact_email=CORRECTED)

    with pytest.raises(DispatchConflictError, match="changed"):
        _act(event, row, _recipient(row), "send")
    updated = _row()
    _act(event, updated, _recipient(updated, CORRECTED), "send")
    assert ScorecardAttempt.objects.get().address == CORRECTED


def test_two_idna_spellings_share_one_default_even_when_listed_for_both_schools(event: Event) -> None:
    SchoolInfo.objects.update(contact_email=UNICODE_ADDRESS, secondary_email=ASCII_ADDRESS)
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(other, "Other Example School", contact_email=ASCII_ADDRESS)

    preview = dispatch_overview()
    (recipient,) = preview.rows[0].recipients
    assert not recipient.address_conflict
    assert _bulk(event, preview.roster_token) == 1
    assert ScorecardAttempt.objects.get().address == UNICODE_ADDRESS


def test_idna_registered_and_unlisted_overrides(event: Event) -> None:
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(other, "Other Example School", contact_email=ASCII_ADDRESS)
    row = _row()
    with pytest.raises(DispatchConflictError, match="listed for a different school"):
        _act(event, row, _recipient(row), "edit", address=UNICODE_ADDRESS)
    assert not ScorecardDelivery.objects.exists()

    SchoolInfo.objects.filter(team=other).update(contact_email=SECONDARY)
    _act(event, row, _recipient(row), "edit", address=UNICODE_ADDRESS)
    row = _row()
    _act(event, row, _recipient(row, UNICODE_ADDRESS), "send")
    accepted = _settle(ScorecardAttempt.Status.ACCEPTED)

    # Old attempts retain their original key. An equivalent spelling still has the same history.
    ScorecardAttempt.objects.filter(pk=accepted.pk).update(address_key=UNICODE_ADDRESS.casefold())
    row = _row()
    _act(event, row, _recipient(row, UNICODE_ADDRESS), "edit", address=ASCII_ADDRESS)
    row = _row()
    assert _recipient(row, ASCII_ADDRESS).latest == accepted
    coverage = dispatch_coverage(event)
    assert coverage is not None and coverage.complete


def test_bulk_skips_transferred_address_without_blocking_other_recipients(event: Event) -> None:
    SchoolInfo.objects.update(contact_email=UNICODE_ADDRESS, secondary_email=SECONDARY)
    row = _row()
    _act(event, row, _recipient(row, UNICODE_ADDRESS), "add", address=CORRECTED)
    stale = dispatch_overview()
    recipient_team = Team.objects.get(team_number=1)
    SchoolInfo.objects.filter(team=recipient_team).update(contact_email=CORRECTED)
    claimant = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(claimant, "Other Example School", contact_email=ASCII_ADDRESS)
    unrelated = Team.objects.create(team_number=3, team_name="Team 03", is_active=True)
    unrelated_address = "another@example.test"
    set_team_school(unrelated, "Unrelated Example School", contact_email=unrelated_address)
    ServiceScore.objects.create(team=unrelated, service_points=Decimal(275))

    with pytest.raises(DispatchConflictError, match="changed"):
        _bulk(event, stale.roster_token)
    preview = dispatch_overview()
    row = preview.rows[0]
    blocked = _recipient(row, UNICODE_ADDRESS)
    assert blocked.address_conflict and not blocked.can_send
    assert row.bulk_address_keys == {SECONDARY}
    with pytest.raises(DispatchConflictError, match="listed for a different school"):
        _act(event, row, blocked, "send")
    assert _bulk(event, preview.roster_token) == 2
    assert set(ScorecardAttempt.objects.values_list("address", flat=True)) == {SECONDARY, unrelated_address}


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
    assert not row.ranked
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


def test_old_school_post_cannot_act_on_new_school_and_old_history_survives_close(event: Event) -> None:
    row = _row()
    _act(event, row, _recipient(row), "send")
    accepted = _settle(ScorecardAttempt.Status.ACCEPTED)
    old_row = _row()
    old_recipient = _recipient(old_row)
    team = Team.objects.get(team_number=old_row.team_number)
    set_team_school(team, "A Different Example School", contact_email=CORRECTED)

    new_row = _row()
    assert new_row.school_id != old_row.school_id
    assert _recipient(new_row, CORRECTED).latest is None
    with pytest.raises(DispatchConflictError, match="changed"):
        _act(event, old_row, old_recipient, "resend", confirm=True)
    with pytest.raises(DispatchConflictError, match="ownership"):
        _act(event, new_row, _recipient(new_row, CORRECTED), "send")
    event.close()

    archive = dispatch_overview(event.pk)
    assert not archive.live
    assert archive.rows[0].school_id == old_row.school_id
    assert _recipient(archive.rows[0]).latest == accepted
    with pytest.raises(DispatchConflictError, match="changed"):
        _act(event, archive.rows[0], _recipient(archive.rows[0]), "resend", confirm=True)
    assert ScorecardAttempt.objects.count() == 1


def test_legacy_event_without_a_bulk_receipt_requires_first_contact_opt_in(event: Event) -> None:
    ScorecardDispatch.objects.create(event=event, legacy=True)
    overview = dispatch_overview()
    assert overview.legacy
    assert _recipient(overview.rows[0]).legacy_untracked
    assert _bulk(event, overview.roster_token) == 0
    assert not ScorecardAttempt.objects.exists()  # A missing historical receipt is not permission to replay.
    assert _bulk(event, overview.roster_token, confirm_legacy=True) == 1
    assert ScorecardAttempt.objects.get().address == PRIMARY


def test_individual_enqueue_does_not_freeze_other_schools_contacts(event: Event) -> None:
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(other, "Other Example School", contact_email=SECONDARY)
    ServiceScore.objects.create(team=other, service_points=Decimal(275))

    row = _row()
    _act(event, row, _recipient(row), "send")

    SchoolInfo.objects.filter(team=other).update(contact_email=CORRECTED)
    assert _recipient(dispatch_overview().rows[1], CORRECTED).can_send


def test_partial_official_cohort_never_sends_live_cards_for_omitted_schools(event: Event) -> None:
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(other, "Other Example School", contact_email=SECONDARY)
    ServiceScore.objects.create(team=other, service_points=Decimal(275))
    overview = dispatch_overview()
    assert _recipient(overview.rows[1], SECONDARY).can_send
    standings = compute_standings()
    first, _ = overview.rows
    standing = next(score for score in standings if score.team.team_number == first.team_number)
    EventResult.objects.create(
        event=event,
        school_id=first.school_id,
        team_number=first.team_number,
        rank=standing.rank,
        total_score=standing.total_score,
        scorecard=serialize_scorecard(build_scorecard_context(standing, standings)),
        email_ownership_verified=True,
    )

    with pytest.raises(DispatchConflictError, match="changed"):
        _bulk(event, overview.roster_token)
    overview = dispatch_overview()
    omitted = overview.rows[1]
    with pytest.raises(DispatchConflictError, match="no recorded final scorecard"):
        _act(event, omitted, _recipient(omitted, SECONDARY), "send")
    assert _bulk(event, overview.roster_token) == 1
    assert ScorecardAttempt.objects.get().address == PRIMARY


def test_same_school_returning_to_slot_reuses_delivery_and_sends_the_official_card(event: Event) -> None:
    row = _row()
    _act(event, row, _recipient(row), "send")
    original = _settle(ScorecardAttempt.Status.ACCEPTED)
    team = Team.objects.get(team_number=row.team_number)
    standings = compute_standings()
    standing = standings[0]
    EventResult.objects.create(
        event=event,
        school_id=row.school_id,
        team_number=row.team_number,
        rank=standing.rank,
        total_score=standing.total_score,
        scorecard=serialize_scorecard(build_scorecard_context(standing, standings)),
        email_ownership_verified=True,
    )

    old_row = _row()
    remove_team_school(team)
    set_team_school(team, row.school_name, contact_email=PRIMARY)
    ServiceScore.objects.update(service_points=Decimal(975))
    returned = _row()
    with pytest.raises(DispatchConflictError, match="changed"):
        _act(event, old_row, _recipient(old_row), "resend", confirm=True)
    _act(event, returned, _recipient(returned), "send_current", confirm=True)

    replacement = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    assert replacement.payload.fingerprint == original.payload.fingerprint
    assert ScorecardDelivery.objects.get().pk == original.payload.delivery_id


def test_historical_paused_attempt_can_be_canceled_after_another_school_takes_its_slot(event: Event) -> None:
    row = _row()
    _act(event, row, _recipient(row), "send")
    dispatch = _pause(event)
    team = Team.objects.get(team_number=row.team_number)
    set_team_school(team, "Replacement School", contact_email=CORRECTED)

    overview = dispatch_overview(event.pk)
    (historical,) = overview.historical_rows
    _act(event, historical, _recipient(historical), "cancel_paused", confirm=True)
    assert resume_dispatch(event_id=event.pk, revision=dispatch.revision) == 0
    assert ScorecardAttempt.objects.get().status == ScorecardAttempt.Status.CANCELED


def _pause(event: Event) -> ScorecardDispatch:
    dispatch = ScorecardDispatch.objects.get(event=event)
    dispatch.paused_at = timezone.now()
    dispatch.revision += 1
    dispatch.save(update_fields=["paused_at", "revision"])
    ScorecardAttempt.objects.filter(status=ScorecardAttempt.Status.QUEUED).update(
        status=ScorecardAttempt.Status.PAUSED, detail="Authentication refused"
    )
    return dispatch


def test_resume_checks_destination_of_old_unicode_attempt(event: Event) -> None:
    SchoolInfo.objects.update(contact_email=UNICODE_ADDRESS)
    assert _bulk(event, dispatch_overview().roster_token) == 1
    paused = _pause(event)
    attempt = ScorecardAttempt.objects.get()
    ScorecardAttempt.objects.filter(pk=attempt.pk).update(address_key=UNICODE_ADDRESS.casefold())
    event.close()
    SchoolInfo.objects.update(contact_email=CORRECTED)
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    set_team_school(other, "Other Example School", contact_email=ASCII_ADDRESS)

    overview = dispatch_overview(event.pk)
    assert not overview.can_resume
    assert _recipient(overview.rows[0], UNICODE_ADDRESS).resume_conflict
    with pytest.raises(DispatchConflictError, match="listed for a different school"):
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
        with pytest.raises(DispatchConflictError, match="listed for a different school"):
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


def test_rollout_gate_prevents_new_work_and_resuming_paused_authorizations(event: Event, settings) -> None:
    row = _row()
    _act(event, row, _recipient(row), "send")
    dispatch = _pause(event)
    settings.SCORECARD_DELIVERY_ENABLED = False
    overview = dispatch_overview(event.pk)
    assert not overview.can_resume and not overview.processing
    with pytest.raises(DispatchConflictError, match="delivery is disabled"):
        resume_dispatch(event_id=event.pk, revision=dispatch.revision)
    with pytest.raises(DispatchConflictError, match="delivery is disabled"):
        _bulk(event, overview.roster_token)
    attempt = ScorecardAttempt.objects.get()
    assert attempt.status == ScorecardAttempt.Status.PAUSED
    assert QueuedTask.objects.filter(task_type=SendScorecardTeam.task_type).count() == 1
