"""Unfinished work shown before a close-out: each kind with its count and the page that finishes it, and whether the
scorecards went out as they stand now. Warnings never block."""

from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.urls import reverse
from orange_team.models import OrangeAssignment, OrangeCheck
from scoring.models import IncidentReport, InjectScore, OrangeTeamScore, RedTeamScore, ServiceScore
from scoring.scorecard import build_scorecard_context

from registration.close_out_checks import (
    CloseOutWarning,
    close_out_warnings,
    scorecards_fingerprint,
)
from registration.models import Event, Season
from registration.services import close_out_capture, set_team_school
from registration.stage import ScorecardsEmailed
from registration.tests.shown import close_reviewed_event, legacy_bulk_receipt
from team.models import Team
from ticketing.models import Ticket

pytestmark = pytest.mark.django_db

EMAIL = "scoring:email_scorecards"
NOT_EMAILED = CloseOutWarning("No bulk scorecard send is recorded for this event.", EMAIL)


@pytest.fixture
def setup_event():
    season = Season.objects.create(name="2026", year=2026, is_active=True)
    event = Event.objects.create(
        season=season, name="Inv", event_type="invitational", date=date(2026, 10, 3), is_active=True
    )
    for number, points in ((1, 300), (2, 200)):
        team = Team.objects.create(team_number=number, team_name=f"Team {number:02d}", is_active=True)
        set_team_school(team, f"School {number}", contact_email=f"c{number}@example.edu")
        ServiceScore.objects.create(team=team, service_points=Decimal(points))
    return event


@pytest.fixture
def event(setup_event):
    setup_event.roster_state = Event.RosterState.FROZEN
    setup_event.save(update_fields=["roster_state"])
    return setup_event


def _emailed(event, sent=2, failed=0):
    legacy_bulk_receipt(event, sent, failed, scorecards_fingerprint(event))


def _team(number=1):
    return Team.objects.get(team_number=number)


def test_finished_work_emailed_and_unchanged_has_no_warnings(event):
    _emailed(event)

    assert close_out_warnings(event) == []


@pytest.mark.django_db(transaction=True)
def test_one_tracked_send_does_not_complete_the_event_and_changed_cards_still_warn(event):
    from scoring.dispatch import delivery_action, dispatch_overview, queue_unsent
    from scoring.models import ScorecardAttempt

    from registration.stage import Action, event_stage

    row = dispatch_overview().rows[0]
    delivery_action(
        event_id=event.pk,
        team_number=row.team_number,
        school_id=row.school_id,
        token=row.token,
        action="send_team",
        actor="gold",
        confirm=True,
        addresses=tuple(r.address if r else "" for r in row.email_slots),
    )
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.ACCEPTED)
    assert event_stage().next_action == Action.FINISH
    assert close_out_warnings(event)
    assert queue_unsent(event_id=event.pk, roster_token=dispatch_overview().roster_token, actor="gold") == 1
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.ACCEPTED)
    assert event_stage().next_action == Action.CLOSE_OUT
    assert close_out_warnings(event) == []
    ServiceScore.objects.filter(team=_team()).update(service_points=Decimal(500))
    assert close_out_warnings(event, close_out_capture(event)) == [
        CloseOutWarning("An accepted scorecard differs from the card being closed out.", EMAIL)
    ]


@pytest.mark.django_db(transaction=True)
def test_delivery_coverage_counts_newly_ranked_school(setup_event):
    from scoring.dispatch import dispatch_overview, queue_unsent
    from scoring.models import ScorecardAttempt

    from registration.stage import Action, event_stage

    later = Team.objects.create(team_number=3, team_name="Team 03", is_active=True)
    set_team_school(later, "School 3", contact_email="c3@example.edu")
    event = setup_event
    event.roster_state = Event.RosterState.FROZEN
    event.save(update_fields=["roster_state"])
    assert queue_unsent(event_id=event.pk, roster_token=dispatch_overview().roster_token, actor="gold") == 2
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.ACCEPTED)
    assert event_stage().next_action == Action.CLOSE_OUT

    ServiceScore.objects.create(team=later, service_points=Decimal(125))
    assert event_stage().next_action == Action.FINISH
    assert CloseOutWarning("1 ranked school has no delivery record.", EMAIL) in close_out_warnings(event)


def test_each_kind_of_unfinished_work_is_counted_with_the_page_that_finishes_it(event):
    user = User.objects.create_user("grader")
    for inject in ("1", "2", "3"):
        InjectScore.objects.create(team=_team(), inject_id=inject, inject_name="Memo", points_awarded=Decimal(5))
    InjectScore.objects.create(
        team=_team(2), inject_id="1", inject_name="Memo", points_awarded=Decimal(5), is_approved=True
    )
    for number, status in enumerate(("open", "claimed", "resolved", "resolved", "cancelled"), start=1):
        Ticket.objects.create(
            ticket_number=f"T001-00{number}", team=_team(), title="Help", status=status, is_approved=number == 4
        )
    for _ in range(2):
        IncidentReport.objects.create(
            team=_team(), attack_description="scan", source_ip="10.0.0.1", attack_detected_at="2026-10-03T10:00Z"
        )
    RedTeamScore.objects.create(points_per_team=Decimal(10), submitted_by=user)
    OrangeTeamScore.objects.create(team=_team(), description="Call", points_awarded=Decimal(5))
    check = OrangeCheck.objects.create(title="Phone call", created_by=user)
    second = OrangeCheck.objects.create(title="Email", created_by=user)
    for orange_check, team, status in (
        (check, _team(1), "pending"),
        (check, _team(2), "submitted"),
        (second, _team(1), "rejected"),
        (second, _team(2), "approved"),
    ):
        OrangeAssignment.objects.create(orange_check=orange_check, user=user, team=team, status=status)
    _emailed(event)

    warnings = close_out_warnings(event)

    assert warnings == [
        CloseOutWarning("3 inject grades are not approved.", "scoring:inject_grades_review"),
        CloseOutWarning("2 tickets are not resolved.", "ticket_list"),
        CloseOutWarning("1 resolved ticket is not approved.", "ops_review_tickets"),
        CloseOutWarning("2 incident reports are not reviewed.", "scoring:review_incidents"),
        CloseOutWarning("1 red team finding is not approved.", "scoring:red_team_findings"),
        CloseOutWarning("1 orange check score is not approved.", "scoring:review_orange"),
        # Rejected is back with its volunteer, as on the orange team's own pages
        CloseOutWarning("3 orange assignments are not scored and reviewed.", "orange_team:check_list"),
    ]
    for warning in warnings:
        reverse(warning.url_name)


def test_scorecards_never_emailed(event):
    assert close_out_warnings(event) == [NOT_EMAILED]


def test_scorecards_emailed_for_another_event_do_not_count(event):
    other = Event.objects.create(season=event.season, name="Earlier", event_type="qualifier", date=date(2026, 9, 1))
    _emailed(other)

    assert close_out_warnings(event) == [NOT_EMAILED]


def test_card_difference_after_bulk_email_can_be_feedback_alone(event):
    grade = InjectScore.objects.create(
        team=Team.objects.get(team_number=2),
        inject_id="1",
        inject_name="Synthetic",
        points_awarded=10,
        is_approved=True,
        feedback="Synthetic feedback",
        feedback_approved=True,
    )
    _emailed(event)
    InjectScore.objects.filter(pk=grade.pk).update(feedback="Updated synthetic feedback")

    assert close_out_warnings(event) == [
        CloseOutWarning("The current scorecards differ from the last recorded bulk send.", EMAIL)
    ]


def test_the_latest_scorecard_email_decides(event):
    stale = scorecards_fingerprint(event)
    ServiceScore.objects.filter(team__team_number=2).update(service_points=Decimal(400))
    legacy_bulk_receipt(event, 2, 0, stale)
    _emailed(event)

    assert close_out_warnings(event) == []


def test_failed_scorecard_emails_are_counted(event):
    _emailed(event, failed=1)

    assert close_out_warnings(event) == [
        CloseOutWarning("1 scorecard email failed in the last recorded bulk send.", EMAIL)
    ]


def test_the_fingerprint_is_stable_with_averaged_decimals_and_int_keys(event):
    """JSON turns int keys into strings and Decimals into tagged values; the same scorecards hash the same."""

    def with_int_keys(score, standings, peer_context=None):
        context = build_scorecard_context(score, standings, peer_context=peer_context)
        by_team = {score.team.team_number: Decimal("0.3333333333"), "all": Decimal("0.5")}
        context["stats"] = {**context["stats"], "by_team": by_team}
        return context

    with patch("registration.services.build_scorecard_context", with_int_keys):
        assert scorecards_fingerprint(event) == scorecards_fingerprint(event)


def test_sends_with_no_event_open_never_count(event):
    """Every event run without an import would share the no-event key, so they can't be told apart."""
    Event.objects.filter(pk=event.pk).update(is_active=False)
    _emailed(None)

    assert close_out_warnings(None) == [
        CloseOutWarning("Finish grading before Close Out. Scorecard delivery needs an open event and a school roster.")
    ]


def test_a_malformed_send_record_is_an_error_not_a_changed_score(event):
    """Every send records all four details; one missing its fingerprint is a bug to surface, not 'scores changed'."""
    from core.models import AuditLog

    AuditLog.objects.create(
        action=ScorecardsEmailed.ACTION,
        admin_user="gold",
        target_entity="event",
        target_id=event.pk,
        details={"event": event.pk, "teams": 2, "failed": 0},
    )

    with pytest.raises(TypeError):
        ScorecardsEmailed.latest(event)


@pytest.mark.django_db(transaction=True)  # close_out_event must be the outermost transaction
def test_warnings_never_block_a_close_out(event):
    InjectScore.objects.create(team=_team(), inject_id="1", inject_name="Memo", points_awarded=Decimal(5))

    assert close_out_warnings(event)
    assert close_reviewed_event(event, "gold").results == 2
