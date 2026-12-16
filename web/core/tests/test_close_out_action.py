"""The competition page's Close Out Event: typed confirmation, streamed progress, and the module it shows."""

import json
import re
from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.test import Client
from django.urls import reverse
from registration.models import Event, EventResult, EventRosterLockedError, Season
from registration.services import SchoolChange, set_team_school
from registration.tests.shown import close_reviewed_event
from scoring.models import InjectScore, ScorecardDispatch, ServiceScore

from core.admin_views.competition import CLOSE_OUT_CHECK_FAILED
from core.models import CompetitionConfig, QueuedTask
from core.tests.detached import join_detached_runs
from team.models import Team

# Outside a transaction, as production runs it: run_detached runs the close-out in its own thread, and close_out_event
# must be the outermost transaction
pytestmark = pytest.mark.django_db(transaction=True)

BUTTON = '@click="closeOutEvent"'


@pytest.fixture
def client(gold_team_user):
    client = Client()
    client.force_login(gold_team_user)
    return client


def _close_out(client, **data):
    if "preview" not in data:
        data["preview"] = _check(client, data.get("event")).json().get("preview", "")
    response = client.post(reverse("admin_competition_action"), {"action": "close_out_event", **data})
    lines = [json.loads(line) for line in b"".join(response.streaming_content).decode().splitlines()]
    join_detached_runs()
    return lines


def _team_with_school(number=1):
    team = Team.objects.create(team_number=number, team_name=f"Team {number:02d}", is_active=True)
    set_team_school(team, f"School {number}", contact_email="c@example.edu")
    QueuedTask.objects.all().delete()  # the new school's Nextcloud reset: these tests watch what Close Out queues
    ServiceScore.objects.create(team=team, service_points=Decimal(100))
    return team


def _season():
    return Season.objects.create(name="2026", year=2026, is_active=True)


def _open_event():
    return Event.objects.create(
        season=_season(), name="Inv", event_type="invitational", date=date(2026, 10, 3), is_active=True
    )


def _assert_nothing_happened(event=None):
    assert not EventResult.objects.exists()
    assert not QueuedTask.objects.exists()
    assert ServiceScore.objects.exists()
    if event is not None:
        event.refresh_from_db()
        assert event.is_active


def test_close_out_streams_each_step_and_closes_the_open_event(client):
    event = _open_event()
    _team_with_school()
    Event.objects.filter(pk=event.pk).update(roster_state=Event.RosterState.FROZEN)

    lines = _close_out(client, event=event.pk, confirm="yolo")

    assert [line.get("step") for line in lines[:-1]] == [
        "Closing out: freezing the results, then clearing the live data"
    ]
    assert lines[-1] == {
        "done": True,
        "success": True,
        "message": "Closed out Inv: archived 1 school result(s), deleted 1 ServiceScore. "
        "Next: Open the next event from Seasons to set up its roster.",
    }
    event.refresh_from_db()
    assert not event.is_active and event.is_finalized
    assert QueuedTask.objects.filter(task_type="reconcile_teams").count() == 1


@pytest.mark.parametrize("typed", [None, "", "no"])
def test_close_out_needs_the_typed_confirmation(client, typed):
    event = _open_event()
    _team_with_school()

    lines = _close_out(client, event=event.pk, **({} if typed is None else {"confirm": typed}))

    assert lines == [{"done": True, "success": False, "message": 'Type "yolo" to confirm.'}]
    _assert_nothing_happened(event)


def test_refused_while_the_competition_runs(client):
    event = _open_event()
    _team_with_school()
    preview = _check(client, event.pk).json()["preview"]
    CompetitionConfig.objects.update_or_create(pk=1, defaults={"applications_enabled": True})

    assert _close_out(client, event=event.pk, confirm="yolo", preview=preview)[-1] == {
        "done": True,
        "success": False,
        "message": (
            "The competition is running. When the competition ends, stop it with Stop Competition on the "
            "Competition page."
        ),
    }
    _assert_nothing_happened(event)


@pytest.mark.parametrize("user", ["nobody", "red"])
def test_close_out_needs_admin_or_gold_access(create_user_with_groups, user):
    event = _open_event()
    _team_with_school()
    client = Client()
    client.force_login(create_user_with_groups(user, ["WCComps_RedTeam"] if user == "red" else []))

    response = client.post(
        reverse("admin_competition_action"), {"action": "close_out_event", "event": event.pk, "confirm": "yolo"}
    )

    assert response.status_code == 403
    _assert_nothing_happened(event)


def test_admin_can_close_out(admin_user):
    event = _open_event()
    _team_with_school()
    client = Client()
    client.force_login(admin_user)

    assert _close_out(client, event=event.pk, confirm="schools verified")[-1]["success"]


def test_setup_refuses_a_scored_slot_handover_then_requires_review_of_the_new_scores(client):
    event = _open_event()
    team = _team_with_school()
    ServiceScore.objects.filter(team=team).delete()
    inject = InjectScore.objects.create(
        team=team, inject_id="1", inject_name="Memo", points_awarded=5, is_approved=True
    )
    with pytest.raises(EventRosterLockedError, match="Team 1 cannot change schools"):
        set_team_school(team, "Replacement School", contact_email="c@example.edu")
    assert event.team_assignments.get(team=team).school.name == "School 1"
    assert team.school_info.school_name == "School 1"
    assert InjectScore.objects.filter(pk=inject.pk, points_awarded=5).exists()

    inject.delete()
    set_team_school(team, "Replacement School", contact_email="c@example.edu")
    ServiceScore.objects.create(team=team, service_points=Decimal(80))
    new_inject = InjectScore.objects.create(
        team=team, inject_id="1", inject_name="Memo", points_awarded=9, is_approved=True
    )
    QueuedTask.objects.all().delete()
    page = _check(client).json()
    [card] = page["selected"]
    assert card.startswith("Replacement School (Team 1): Rank 1,")
    assert page["preview"]

    for confirm, preview, error in (
        ("yolo", page["preview"], "use the roster confirmation"),
        ("schools verified", "", "Review the Close Out preview"),
    ):
        done = _close_out(client, event=event.pk, confirm=confirm, preview=preview)[-1]
        assert not done["success"] and error in done["message"]
        _assert_nothing_happened(event)
        assert InjectScore.objects.filter(pk=new_inject.pk).exists()

    assert page["roster_confirmation"] == "schools verified"
    done = _close_out(client, event=event.pk, confirm="schools verified", preview=page["preview"])[-1]
    assert done["success"]
    result = event.results.get()
    assert (result.school.name, result.team_number) == ("Replacement School", 1)
    assert result.scorecard["scaling"]["inject_raw"] == {"$d": "9"}
    assert not InjectScore.objects.exists()


@pytest.mark.parametrize("changed", ["school", "card", "lock"])
def test_roster_confirmation_only_applies_to_the_exact_preview(client, changed):
    event = _open_event()
    team = _team_with_school()
    old = _check(client).json()
    assert old["preview"] and old["roster_confirmation"] == "schools verified"
    if changed == "school":
        set_team_school(team, "Renamed School", contact_email="c@example.edu", change=SchoolChange.RENAME)
    elif changed == "card":
        ServiceScore.objects.filter(team=team).update(service_points=101)
    else:
        Event.objects.filter(pk=event.pk).update(roster_state=Event.RosterState.FROZEN)
        current = _check(client).json()
        assert current["selected"] == old["selected"] and current["roster_confirmation"] == ""

    done = _close_out(client, event=event.pk, confirm="schools verified", preview=old["preview"])[-1]
    assert not done["success"] and "preview changed" in done["message"]
    _assert_nothing_happened(event)


def _recovery_event(season, name="Invitational 1", **kwargs):
    return Event.objects.create(season=season, name=name, date=date(2026, 10, 3), event_type="invitational", **kwargs)


def test_an_event_draft_cannot_close_out_eventless_scores(client):
    season = _season()
    _team_with_school()

    assert _close_out(
        client,
        confirm="schools verified",
        new_name="Inv",
        new_date="2026-10-03",
        new_type="invitational",
        new_season_name="Crafted",
        new_season_year="2030",
        preview="a" * 64,
    ) == [{"done": True, "success": False, "message": "Choose the event these results belong to."}]
    _assert_nothing_happened()
    assert list(Season.objects.all()) == [season]
    assert not Event.objects.exists()


def test_eventless_recovery_requires_review_of_the_roster_at_the_chosen_event(client):
    season = _season()
    target = _recovery_event(season)
    placeholder = ScorecardDispatch.objects.create(event=target, legacy=True)
    other = _recovery_event(season, "Invitational 2")
    _team_with_school()

    assert not _check(client).json()["preview"]
    assert not _check(client, target.pk).json()["preview"]
    page = _check(client, target.pk, revision=_shown_revision(client, target)).json()
    assert page["preview"] and page["roster_confirmation"] == "schools verified"
    assert page["recovery_event"] == "Invitational 1 (2026), Oct. 3, 2026"
    [card] = page["selected"]
    assert card.startswith("School 1 (Team 1): Rank 1,")
    for event, confirm, reason in (
        (target, "yolo", "use the roster confirmation"),
        (other, "schools verified", "preview changed"),
    ):
        done = _close_out(client, event=event.pk, confirm=confirm, preview=page["preview"])[-1]
        assert not done["success"] and reason in done["message"]
        _assert_nothing_happened()
        assert not event.team_assignments.exists()

    lines = _close_out(client, event=target.pk, confirm="schools verified", preview=page["preview"])

    assert lines[-1]["success"] and lines[-1]["message"].startswith("Closed out Invitational 1:")
    result = EventResult.objects.get()
    assert result.event == target
    assert not result.event.is_active and result.event.is_finalized
    assert not other.team_assignments.exists()
    assert not ServiceScore.objects.exists()
    assert ScorecardDispatch.objects.get(event=target) == placeholder


@pytest.mark.parametrize("opened_target", [True, False])
def test_a_recovery_preview_cannot_close_an_event_opened_since_the_preview(client, opened_target):
    target = _recovery_event(_season())
    _team_with_school()
    revision = _shown_revision(client, target)
    preview = _check(client, target.pk, revision=revision).json()["preview"]
    assert preview
    event = target if opened_target else _recovery_event(target.season, "Unexpected")
    event.open()

    assert not _check(client, target.pk, revision=revision).json()["preview"]
    lines = _close_out(client, event=target.pk, confirm="schools verified", preview=preview)

    assert not lines[-1]["success"]
    _assert_nothing_happened(event)


@pytest.mark.parametrize(("field", "value"), [("name", "Renamed invitational"), ("date", date(2026, 11, 9))])
def test_recovery_refuses_an_event_edited_before_preview_or_confirm(client, field, value):
    target = _recovery_event(_season())
    _team_with_school()
    revision = _shown_revision(client, target)
    preview = _check(client, target.pk, revision=revision).json()["preview"]
    assert preview

    setattr(target, field, value)
    target.save(update_fields=[field, "updated_at"])

    stale = _check(client, target.pk, revision=revision).json()
    assert not stale["preview"] and "event changed" in stale["problem"]
    done = _close_out(client, event=target.pk, confirm="schools verified", preview=preview)[-1]
    assert not done["success"] and "preview changed" in done["message"]
    _assert_nothing_happened()
    assert not target.team_assignments.exists()


def _page(client):
    return client.get(reverse("admin_competition")).content.decode()


def test_the_page_offers_close_out_for_the_open_event_once_stopped(client):
    _open_event()
    _team_with_school()

    page = _page(client)

    assert BUTTON in page
    assert "Before you close out" in page
    assert 'id="close_out_event"' not in page


def test_the_page_hides_close_out_while_the_competition_runs(client):
    _open_event()
    _team_with_school()
    CompetitionConfig.objects.update_or_create(pk=1, defaults={"applications_enabled": True})

    page = _page(client)

    assert BUTTON not in page
    assert "When the competition ends, stop it with Stop Competition on the Competition page." in page


def test_recovery_offers_only_unused_events_in_the_active_season(client):
    season = _season()
    suitable = _recovery_event(season)
    _recovery_event(season, "Frozen historic event", roster_state=Event.RosterState.FROZEN)
    _recovery_event(Season.objects.create(name="2025", year=2025), "Earlier season event")
    _team_with_school()

    page = _page(client)

    assert BUTTON in page
    assert 'id="close_out_event"' in page
    assert "Choose the event actually played" in page
    assert f'href="{reverse("registration_season_list")}">Manage seasons and events</a>' in page
    assert re.search(rf'<option value="{suitable.pk}"\s+data-revision="[0-9a-f]+">Invitational 1 \(2026\)', page)
    assert "Frozen historic event" not in page and "Earlier season event" not in page


def test_after_closing_out_the_page_points_at_seasons(client):
    event = _open_event()
    _team_with_school()
    close_reviewed_event(event, "gold")

    page = _page(client)

    assert "Open the next event from Seasons to set up its roster." in page
    assert BUTTON not in page


def test_the_pages_no_longer_offer_finalize_clear_or_cleanup(client):
    _open_event()
    _team_with_school()

    page = _page(client)

    for gone in ("finalize_event", "Finalize Results", "clear_event", "Clear Event", "cleanup_competition"):
        assert gone not in page


def _shown_revision(client, event):
    return re.search(rf'<option value="{event.pk}"\s+data-revision="([^"]+)"', _page(client))[1]


def _check(client, event=None, *, revision=None):
    data = {"action": "close_out_check"}
    if revision is None:
        page = client.get(reverse("admin_competition"))
        revision = page.context["close_out_event_revision"] if page.status_code == 200 else ""
        if event is None and revision:
            event = page.context["panel"].stage.event.pk
    if event is not None:
        data["event"] = event
    if revision:
        data["revision"] = revision
    return client.post(reverse("admin_competition_action"), data)


def test_close_out_refuses_an_open_event_renamed_through_its_season(client):
    event = _open_event()
    _team_with_school()
    old_revision = client.get(reverse("admin_competition")).context["close_out_event_revision"]
    preview = _check(client, event.pk, revision=old_revision).json()["preview"]
    assert preview

    Season.objects.filter(pk=event.season_id).update(name="Renamed season")

    stale = _check(client, event.pk, revision=old_revision).json()
    assert not stale["preview"] and "event changed" in stale["problem"]
    done = _close_out(client, event=event.pk, confirm="schools verified", preview=preview)[-1]
    assert not done["success"] and "preview changed" in done["message"]
    _assert_nothing_happened(event)


def test_the_check_lists_unfinished_work_with_links_and_no_problem(client):
    _open_event()
    team = _team_with_school()
    for inject in ("1", "2", "3"):
        InjectScore.objects.create(team=team, inject_id=inject, inject_name="Memo", points_awarded=Decimal(5))

    preview = _check(client).json()
    assert preview["preview"] and preview["selected"]
    assert not preview["problem"] and not preview["fixes"]
    assert preview["warnings"] == [
        {"text": "3 inject grades are not approved.", "url": reverse("scoring:inject_grades_review")},
        {
            "text": "No per-address scorecard history is available for this event.",
            "url": reverse("scoring:email_scorecards"),
        },
    ]


def test_missing_delivery_history_does_not_override_the_roster_refusal(client):
    _open_event()
    _team_with_school()
    team = Team.objects.create(team_number=2, team_name="Unmapped slot", is_active=False)
    ServiceScore.objects.create(team=team, service_points=10)

    preview = _check(client).json()
    assert "reconcile the inactive scored slots" in preview["problem"]
    assert not preview["preview"]
    assert {warning["text"] for warning in preview["warnings"]} == {
        "No per-address scorecard history is available for this event."
    }


def test_the_check_lists_inactive_assignment_without_offering_activation(client):
    _open_event()
    _team_with_school()
    Team.objects.filter(team_number=1).update(is_active=False)

    response = _check(client).json()
    assert not response["problem"] and not response["fixes"]
    assert response["preview"] and response["selected"] == ["School 1 (Team 1): No official card"]


def test_a_failing_check_says_so_and_leaves_the_page_working(client):
    _open_event()
    _team_with_school()

    with patch("core.admin_views.competition.close_out_warnings", side_effect=RuntimeError("scoring broke")):
        response = _check(client)
        page = client.get(reverse("admin_competition"))

    assert response.status_code == 500
    assert response.json() == {"error": CLOSE_OUT_CHECK_FAILED}
    assert page.status_code == 200


def test_the_page_load_does_not_build_scorecards(client):
    _open_event()
    _team_with_school()

    with patch("registration.services.build_scorecard_context") as build_card:
        page = _page(client)

    build_card.assert_not_called()
    assert BUTTON in page
    assert "Couldn&#x27;t preview Close Out" in page


def test_the_check_needs_admin_or_gold_access(create_user_with_groups):
    _open_event()
    client = Client()
    client.force_login(create_user_with_groups("nobody", []))

    assert _check(client).status_code == 403


def test_right_after_an_import_the_page_offers_no_close_out(client, gold_team_user):
    from team.models import DiscordLink

    _open_event()
    team = _team_with_school()
    ServiceScore.objects.all().delete()
    DiscordLink.objects.create(team=team, discord_id=7, discord_username="blue", user=gold_team_user)

    page = _page(client)

    assert BUTTON not in page
    assert 'id="close-out"' not in page


def test_with_no_season_active_close_out_points_at_the_seasons_page(client):
    target = _recovery_event(Season.objects.create(name="2025", year=2025))
    _team_with_school()

    page = _page(client)
    lines = _close_out(client, event=target.pk, confirm="schools verified", preview="a" * 64)

    assert BUTTON not in page
    assert "No season is active" in page and "Seasons page" in page
    assert not lines[-1]["success"]
    assert "No season is active" in lines[-1]["message"]
    _assert_nothing_happened()
