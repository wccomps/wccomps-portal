"""Durable Gold scorecard actions do not depend on a mail or worker process."""

from datetime import date
from decimal import Decimal

import pytest
from django.utils import timezone
from registration.models import Event, Season
from registration.services import set_team_school

from core.models import QueuedTask
from core.queued_tasks import SendScorecardTeam
from scoring.dispatch import (
    DeliveryRow,
    DispatchConflictError,
    RecipientRow,
    delivery_action,
    dispatch_overview,
    queue_unsent,
)
from scoring.models import ScorecardAttempt, ScorecardDelivery, ScorecardDispatch, ServiceScore
from team.models import SchoolInfo, Team

pytestmark = pytest.mark.django_db

PRIMARY = "coach@example.edu"
SECONDARY = "alternate@example.edu"
CORRECTED = "correction@example.edu"


@pytest.fixture
def event(unit_modifiers) -> Event:
    season = Season.objects.create(name="Test season", year=2026, is_active=True)
    event = Event.objects.create(
        season=season, name="Test event", event_type="invitational", date=date(2026, 3, 5), is_active=True
    )
    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    ServiceScore.objects.create(team=team, service_points=Decimal(400))
    set_team_school(team, "Example School", contact_email=PRIMARY)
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
        token=row.edit_token if action == "edit" else row.token,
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
        _act(event, edited, _recipient(edited, PRIMARY.upper()), "send")

    reconciled = _row()
    _act(event, reconciled, _recipient(reconciled, PRIMARY.upper()), "send")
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
    assert overview.legacy_receipt is None
    assert _recipient(overview.rows[0]).legacy_untracked
    assert _bulk(event, overview.roster_token) == 0
    assert not ScorecardAttempt.objects.exists()  # A missing historical receipt is not permission to replay.
    assert _bulk(event, overview.roster_token, confirm_legacy=True) == 1
    assert ScorecardAttempt.objects.get().address == PRIMARY


def test_individual_enqueue_records_the_ranked_cohort_without_freezing_other_contacts(event: Event) -> None:
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    ServiceScore.objects.create(team=other, service_points=Decimal(275))
    set_team_school(other, "Other Example School", contact_email=SECONDARY)
    expected = list(event.team_assignments.order_by("team__team_number").values_list("pk", flat=True))

    row = _row()
    _act(event, row, _recipient(row), "send")

    assert ScorecardDispatch.objects.get(event=event).reviewed_assignments == expected
    assert ScorecardDelivery.objects.get(dispatch__event=event).team_number == row.team_number
    assert _recipient(dispatch_overview().rows[1], SECONDARY).id is None
