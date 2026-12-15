"""Refusals in the event flow say what to do next and where."""

from decimal import Decimal

import pytest
from packets.services import EARLIER_EVENT_PACKET, NO_EVENT_OPEN, NO_OPEN_EVENT, UNRECORDED_EVENT_PACKET
from scoring.models import ServiceScore

from registration.models import Season
from registration.services import (
    CloseOutError,
    TeamFix,
    cancel_event_problem,
    clear_leftovers_problem,
    close_out_capture,
    close_out_problem,
    set_team_school,
)
from registration.stage import event_stage
from team.models import Team

pytestmark = pytest.mark.django_db


def test_packet_refusals_about_the_open_event_say_what_to_do():
    assert (
        NO_OPEN_EVENT
        == "No event is open. Open the next event from Seasons to set up its roster. Then send the packet."
    )
    assert "Upload the packet again" in NO_EVENT_OPEN
    assert EARLIER_EVENT_PACKET.endswith("upload it again as a new packet for the open event.")
    assert UNRECORDED_EVENT_PACKET.endswith("upload it again as a new packet for the open event.")


def test_with_no_event_cancel_and_clear_point_at_seasons():
    stage = event_stage()

    assert cancel_event_problem(stage) == (
        "No event is open, so there is nothing to cancel. Open the next event from Seasons to set up its roster."
    )
    assert clear_leftovers_problem(stage) == (
        "There is no leftover data to clear. Open the next event from Seasons to set up its roster."
    )


def _refusal(event):
    with pytest.raises(CloseOutError) as refused:
        close_out_capture(event)
    return refused.value


def test_a_scored_team_with_no_school_says_where_to_add_it(current_event):
    listed = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    set_team_school(listed, "School 1", contact_email="c@example.edu")
    unlisted = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    ServiceScore.objects.create(team=unlisted, service_points=Decimal(1))

    assert str(_refusal(current_event)) == (
        "Team 2 has scores but no school. Enter its school on its School Info page first."
    )


def test_an_event_with_no_schools_says_how_to_list_them(current_event):
    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    ServiceScore.objects.create(team=team, service_points=Decimal(1))

    assert str(_refusal(current_event)) == (
        "Invitational (2026) has no schools on its list, so there are no results to keep. Enter its school on its "
        "School Info page first."
    )


def test_an_inactive_scored_team_with_no_school_needs_roster_reconciliation(current_event):
    listed = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    set_team_school(listed, "School 1", contact_email="c@example.edu")
    team = Team.objects.create(team_number=2, team_name="Team 02", is_active=False)
    ServiceScore.objects.create(team=team, service_points=Decimal(1))

    refusal = _refusal(current_event)
    assert str(refusal) == (
        "Team 2 has scores but no school. Have the event roster owner reconcile the inactive scored slots."
    )
    assert not refusal.fixes


def _scored(number, *, active=True):
    team = Team.objects.create(team_number=number, team_name=f"Team {number:02d}", is_active=active)
    ServiceScore.objects.create(team=team, service_points=Decimal(1))
    return team


@pytest.mark.parametrize(
    ("unschooled", "named"), [(3, "Team 2, Team 3, Team 4"), (4, "Team 2, Team 3, Team 4 and 1 more")]
)
def test_scored_teams_with_no_school_are_named_up_to_three_and_each_told_to_enter_theirs(
    current_event, unschooled, named
):
    set_team_school(_scored(1), "School 1", contact_email="c@example.edu")
    for number in range(2, 2 + unschooled):
        _scored(number)

    refusal = _refusal(current_event)
    assert str(refusal) == (
        f"{named} have scores but no school. Enter each team's school on its School Info page first."
    )
    assert refusal.fixes == [
        TeamFix(number, activate=False, enter_school=True, remove_school=False) for number in (2, 3, 4)
    ]


def test_with_nothing_played_there_is_no_team_to_fix(current_event):
    """An inactive listed team holds back no Close Out while nothing was played: the page offers it no fix."""
    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    set_team_school(team, "School 1", contact_email="c@example.edu")
    Team.objects.update(is_active=False)

    assert "Nothing to close out" in close_out_problem(event_stage())


def test_the_school_checks_wait_for_the_close_out_itself(current_event):
    """The competition page asks without them, so it offers Close Out; the close-out's own check refuses."""
    set_team_school(_scored(1), "School 1", contact_email="c@example.edu")
    current_event.team_assignments.all().delete()

    stage = event_stage()
    assert close_out_problem(stage) == ""
    assert str(_refusal(current_event)).startswith(f"{current_event} has no schools")


def test_with_no_event_open_and_no_active_season_close_out_points_at_the_seasons_page():
    _scored(1)

    assert close_out_problem(event_stage()) == (
        "No season is active. Make the season this competition belongs to active on the Seasons page "
        "before choosing its event for Close Out."
    )


def test_mixed_unassigned_scores_never_offer_activation(current_event):
    set_team_school(_scored(1), "School 1", contact_email="c@example.edu")
    _scored(2)
    _scored(3, active=False)

    refusal = _refusal(current_event)
    assert str(refusal) == (
        "Team 2, Team 3 have scores but no school. Have the event roster owner reconcile the inactive scored slots."
    )
    assert not refusal.fixes


def test_with_no_event_open_and_an_empty_school_list_the_scores_have_nowhere_to_go():
    Season.objects.create(name="2026", year=2026, is_active=True)
    _scored(1)

    assert str(_refusal(None)) == (
        "The school list is empty, so there are no results to keep. Enter its school on its School Info page first."
    )


def test_no_event_recovery_offers_removal_only_for_inactive_slots_without_scores():
    Season.objects.create(name="2026", year=2026, is_active=True)
    scored = _scored(1, active=False)
    unscored = Team.objects.create(team_number=2, team_name="Team 02", is_active=False)
    set_team_school(scored, "School 1", contact_email="c@example.edu")
    set_team_school(unscored, "School 2", contact_email="c@example.edu")

    assert _refusal(None).fixes == [
        TeamFix(1, activate=True, enter_school=False, remove_school=False),
        TeamFix(2, activate=True, enter_school=False, remove_school=True),
    ]
