"""Starting and stopping from the ops page streams the shared service and tells Discord."""

import json
import re
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.authentik_manager import AuthentikAPIError
from core.models import CompetitionConfig, QueuedTask
from core.tests.detached import join_detached_runs

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _team_accounts_through_the_manager():
    def switch(manager: MagicMock, username: str, is_active: bool) -> None:
        ok, why = manager.team_account(username, is_active=is_active)
        if not ok:
            raise AuthentikAPIError(why)

    with patch("core.services.competition.set_team_account_active", side_effect=switch):
        yield


@pytest.fixture
def admin_client(admin_user):
    client = Client()
    client.force_login(admin_user)
    return client


def _post(client, action, **data):
    return client.post(reverse("admin_competition_action"), {"action": action, **data})


def test_start_streams_progress_and_posts_to_ops(admin_client):
    CompetitionConfig.objects.update_or_create(pk=1, defaults={"controlled_applications": ["scoring"]})
    event = _open_event()
    _team_with_school()
    manager = MagicMock()
    manager.__enter__.return_value = manager
    manager.team_account.return_value = (True, "")

    with (
        patch("core.authentik_manager.AuthentikManager", return_value=manager),
        patch("core.services.user_groups.refresh_user_groups") as refresh,
        patch("scoring.quotient_sync.sync_quotient_metadata"),
    ):
        response = _post(admin_client, "start_competition")
        lines = [json.loads(line) for line in b"".join(response.streaming_content).decode().splitlines()]

    assert lines[-1]["done"] and lines[-1]["success"]
    refresh.assert_called_once()
    assert CompetitionConfig.get_config().applications_enabled
    assert "Competition Started" in QueuedTask.objects.get(task_type="log_to_channel").payload["message"]
    assert QueuedTask.objects.filter(task_type="competition_status_changed").count() == 1
    event.refresh_from_db()
    assert event.roster_state == event.RosterState.FROZEN


@pytest.mark.parametrize("reason", [None, "Missing maximum; previous service scores and maximum retained."])
def test_stop_streams_score_sync_result_and_posts_it_to_ops(admin_client, admin_user, reason):
    CompetitionConfig.objects.update_or_create(
        pk=1, defaults={"controlled_applications": ["scoring"], "applications_enabled": True}
    )
    manager = MagicMock()
    manager.__enter__.return_value = manager
    manager.team_account.return_value = (True, "")

    with (
        patch("core.authentik_manager.AuthentikManager", return_value=manager),
        patch("core.services.user_groups.refresh_user_groups") as refresh,
        patch(
            "scoring.quotient_sync.sync_service_scores",
            return_value={"total": 0},
            side_effect=ValueError(reason) if reason else None,
        ) as sync_scores,
    ):
        response = _post(admin_client, "stop_competition")
        lines = [json.loads(line) for line in b"".join(response.streaming_content).decode().splitlines()]

    assert lines[-2]["ok"] is (reason is None)
    assert lines[-1]["done"] and lines[-1]["success"] is (reason is None)
    refresh.assert_called_once()
    sync_scores.assert_called_once_with(admin_user)
    assert not CompetitionConfig.get_config().applications_enabled
    log = QueuedTask.objects.get(task_type="log_to_channel").payload["message"]
    if reason is None:
        assert lines[-2]["step"] == "Quotient service scores synced"
        assert "Quotient service scores: synced" in log
    else:
        assert reason in lines[-2]["step"]
        assert "Competition Stopped (score sync failed)" in log
        for report in (lines[-1]["message"], log):
            assert reason in report
            assert "Retry Sync Service Scores" in report
            assert "run Stop again" not in report


def test_setting_a_start_time_mid_competition_keeps_it_running(admin_client):
    CompetitionConfig.objects.update_or_create(
        pk=1, defaults={"controlled_applications": ["scoring"], "applications_enabled": True}
    )

    _post(admin_client, "set_schedule", start_datetime="2030-01-01T09:00", start_timezone="UTC")

    config = CompetitionConfig.get_config()
    assert config.applications_enabled
    assert config.competition_start_time is not None


# This one tests the detached thread itself, which a test gets only outside a TestCase's transaction
@pytest.mark.django_db(transaction=True)
def test_start_finishes_after_the_browser_disconnects(admin_client):
    """A closed tab or a proxy timeout used to stop the start partway: some accounts enabled, state not saved."""
    import threading

    from team.models import Team

    for number in (1, 2, 3):
        Team.objects.create(team_number=number, team_name=f"Team {number}", is_active=True)
    CompetitionConfig.objects.update_or_create(pk=1, defaults={"controlled_applications": ["scoring"]})
    browser_gone = threading.Event()
    manager = MagicMock()
    manager.__enter__.return_value = manager

    def toggle_once_the_browser_is_gone(username: str, is_active: bool) -> tuple[bool, str]:
        browser_gone.wait(timeout=10)
        return True, ""

    manager.team_account.side_effect = toggle_once_the_browser_is_gone

    with (
        patch("core.authentik_manager.AuthentikManager", return_value=manager),
        patch("core.services.user_groups.refresh_user_groups"),
        patch("scoring.quotient_sync.sync_quotient_metadata"),
    ):
        response = _post(admin_client, "start_competition")
        first = json.loads(next(iter(response.streaming_content)))
        response.close()
        browser_gone.set()
        join_detached_runs()

    assert first["step"] == "Enabled scoring"
    assert [c.args[0] for c in manager.team_account.call_args_list] == ["team01", "team02", "team03"]
    assert CompetitionConfig.get_config().applications_enabled


def _open_event():
    from datetime import date

    from registration.models import Event, Season

    season = Season.objects.create(name="2026", year=2026, is_active=True)
    return Event.objects.create(
        season=season, name="Inv", event_type="invitational", date=date(2026, 10, 3), is_active=True
    )


def _team_with_school(team_number=1):
    from registration.services import set_team_school

    from team.models import Team

    team, _ = Team.objects.get_or_create(team_number=team_number, defaults={"team_name": f"Team {team_number}"})
    set_team_school(team, "Example University", contact_email="c@example.edu")
    return team


@pytest.mark.parametrize("action", ["wipe_competition", "finalize_event", "clear_event", "cleanup_competition"])
def test_the_replaced_actions_are_gone(admin_client, action):
    CompetitionConfig.objects.update_or_create(pk=1, defaults={"applications_enabled": False})
    _open_event()
    _team_with_school()
    queued = list(QueuedTask.objects.values_list("pk", flat=True))  # the school's Nextcloud reset

    response = _post(admin_client, action, confirm="yolo")

    assert response.status_code == 400
    assert "Unknown action" in response.json()["error"]
    assert list(QueuedTask.objects.values_list("pk", flat=True)) == queued


def test_a_partial_start_is_reported_incomplete_not_success(admin_client):
    """Success made the page reload after 2 s, hiding which apps or accounts didn't change."""
    from team.models import Team

    Team.objects.create(team_number=1, team_name="Team 1", is_active=True)
    CompetitionConfig.objects.update_or_create(pk=1, defaults={"controlled_applications": ["scoring"]})
    manager = MagicMock()
    manager.__enter__.return_value = manager
    manager.set_application_enabled.side_effect = AuthentikAPIError("HTTP 502")
    manager.team_account.return_value = (True, "")

    with (
        patch("core.authentik_manager.AuthentikManager", return_value=manager),
        patch("core.services.user_groups.refresh_user_groups"),
        patch("scoring.quotient_sync.sync_quotient_metadata"),
    ):
        response = _post(admin_client, "start_competition")
        done = [json.loads(line) for line in b"".join(response.streaming_content).decode().splitlines()][-1]

    assert done["success"] is False
    assert done["message"].startswith("Incomplete: run Start again.")
    assert "Failed: scoring: HTTP 502" in done["message"]
    log = QueuedTask.objects.get(task_type="log_to_channel").payload["message"]
    assert log.startswith("**Competition Started (incomplete)**")


def _leftovers():
    """A closed out event, then a score that arrived after the close-out."""
    from registration.models import Event
    from registration.tests.shown import close_reviewed_event
    from scoring.models import ServiceScore

    CompetitionConfig.objects.update_or_create(pk=1, defaults={"applications_enabled": False})
    event = _open_event()
    team = _team_with_school()
    ServiceScore.objects.create(team=team, service_points=5)
    close_reviewed_event(event, "admin")
    ServiceScore.objects.create(team=team, service_points=3)
    return Event.objects.get(pk=event.pk)


@pytest.mark.django_db(transaction=True)  # close_out_event must be the outermost transaction
def test_advanced_offers_leftovers_with_their_counts(admin_client):
    _leftovers()

    page = " ".join(admin_client.get(reverse("admin_competition")).content.decode().split())
    page = page[page.index('id="advanced"') :]

    assert page.count('@click="clearLeftovers"') == 1
    assert "1 ServiceScore" in page
    assert "permanently deletes unrecorded live data" in page
    assert "To keep scores, use Close Out Event" in page


@pytest.mark.django_db(transaction=True)  # close_out_event must be the outermost transaction
def test_clearing_leftovers_deletes_them(admin_client):
    from scoring.models import ServiceScore

    _leftovers()

    response = _post(admin_client, "clear_leftover_data", confirm="YOLO")

    assert response.json() == {
        "success": True,
        "message": "Leftover data cleared. Deleted: 1 ServiceScore. Next: Open the next event from Seasons to set up "
        "its roster.",
    }
    assert not ServiceScore.objects.exists()


def test_without_a_finalized_event_leftovers_are_hidden_and_refused(admin_client):
    from scoring.models import ServiceScore

    from team.models import Team

    CompetitionConfig.objects.update_or_create(pk=1, defaults={"applications_enabled": False})
    ServiceScore.objects.create(team=Team.objects.create(team_number=1, team_name="Team 1"), service_points=3)

    page = admin_client.get(reverse("admin_competition")).content.decode()
    response = _post(admin_client, "clear_leftover_data", confirm="YOLO")

    assert '@click="clearLeftovers"' not in page
    assert response.status_code == 400
    assert response.json()["error"] == (
        "These scores are not recorded at any event yet and no event was ever closed out. "
        "Use Close Out Event on the Competition page. If none was open, choose the existing event that was played."
    )
    assert ServiceScore.objects.exists()


@pytest.mark.django_db(transaction=True)  # close_out_event must be the outermost transaction
def test_clearing_leftovers_needs_admin_or_gold_access(client, create_user_with_groups):
    from scoring.models import ServiceScore

    _leftovers()
    client.force_login(create_user_with_groups("nobody", []))

    response = client.post(reverse("admin_competition_action"), {"action": "clear_leftover_data", "confirm": "yolo"})

    assert response.status_code == 403
    assert ServiceScore.objects.exists()


@pytest.mark.django_db(transaction=True)  # close_out_event must be the outermost transaction
def test_clearing_leftovers_is_refused_while_running(admin_client):
    from scoring.models import ServiceScore

    _leftovers()
    CompetitionConfig.objects.update_or_create(pk=1, defaults={"applications_enabled": True})

    response = _post(admin_client, "clear_leftover_data", confirm="YOLO")

    assert response.json()["error"] == (
        "The competition is running. When the competition ends, stop it with Stop Competition on the Competition page."
    )
    assert ServiceScore.objects.exists()


@pytest.mark.django_db(transaction=True)  # close_out_event must be the outermost transaction
def test_later_eventless_results_can_be_recovered_into_an_unused_event(admin_client):
    from registration.models import Event
    from registration.services import event_revision

    earlier = _leftovers()
    recovered = Event.objects.create(
        season=earlier.season, name="Qualifier", event_type="qualifier", date=earlier.date + timedelta(weeks=2)
    )

    page = admin_client.get(reverse("admin_competition")).content.decode()

    assert "not recorded at any event yet" in page
    assert '@click="closeOutEvent"' in page
    revision = event_revision(recovered)
    assert re.search(rf'<option value="{recovered.pk}"\s+data-revision="{revision}">Qualifier', page)


def test_live_data_without_scores_points_at_advanced(admin_client, admin_user):
    from team.models import DiscordLink

    CompetitionConfig.objects.update_or_create(pk=1, defaults={"applications_enabled": False})
    team = _team_with_school()
    DiscordLink.objects.create(team=team, discord_id=1, discord_username="blue", user=admin_user)

    page = admin_client.get(reverse("admin_competition")).content.decode()

    assert "Clear leftover data under Advanced on the Competition page" in page
    assert page.count('@click="clearLeftovers"') == 1
    assert '@click="closeOutEvent"' not in page


@pytest.mark.django_db(transaction=True)  # close_out_event must be the outermost transaction
@pytest.mark.parametrize("typed", [None, "", "no"])
def test_clearing_leftovers_needs_the_typed_confirmation(admin_client, typed):
    from scoring.models import ServiceScore

    _leftovers()

    response = _post(admin_client, "clear_leftover_data", **({} if typed is None else {"confirm": typed}))

    assert response.status_code == 400
    assert response.json()["error"] == 'Type "yolo" to confirm.'
    assert ServiceScore.objects.exists()


@pytest.mark.django_db(transaction=True)  # close_out_event must be the outermost transaction
def test_clearing_leftovers_keeps_the_schedule(admin_client):
    from django.utils import timezone

    _leftovers()
    now = timezone.now()
    CompetitionConfig.objects.filter(pk=1).update(competition_start_time=now, competition_end_time=now)

    assert _post(admin_client, "clear_leftover_data", confirm="yolo").json()["success"]

    config = CompetitionConfig.get_config()
    assert (config.competition_start_time, config.competition_end_time) == (now, now)


def _scoreless_open_event():
    event = _open_event()
    _team_with_school()
    return event


def test_advanced_offers_cancel_only_for_an_open_event_with_no_scores(admin_client):
    from scoring.models import ServiceScore

    CompetitionConfig.objects.update_or_create(pk=1, defaults={"applications_enabled": False})
    event = _scoreless_open_event()
    offered = admin_client.get(reverse("admin_competition")).content.decode()
    ServiceScore.objects.create(team_id=_team_with_school().pk, service_points=1)
    scored = admin_client.get(reverse("admin_competition")).content.decode()

    assert offered.count('@click="cancelEvent"') == 1
    assert offered.index('@click="cancelEvent"') > offered.index('id="advanced"')
    assert len(re.findall(rf"[oO]penEvent: '{event.pk}'", offered)) == 1
    assert '@click="cancelEvent"' not in scored


def test_cancelling_the_open_event(admin_client):
    from core.models import AuditLog

    CompetitionConfig.objects.update_or_create(pk=1, defaults={"applications_enabled": False})
    event = _scoreless_open_event()

    response = _post(admin_client, "cancel_event", open_event=event.pk, confirm="yolo")

    assert response.json() == {
        "success": True,
        "message": "Inv cancelled. The school list stays. Next: Open the next event from Seasons to set up its roster.",
    }
    event.refresh_from_db()
    assert not event.is_active
    assert AuditLog.objects.filter(action="event_cancelled").exists()


@pytest.mark.parametrize("typed", [None, "", "no"])
def test_cancelling_needs_the_typed_confirmation(admin_client, typed):
    event = _scoreless_open_event()

    response = _post(admin_client, "cancel_event", open_event=event.pk, **({} if typed is None else {"confirm": typed}))

    assert response.status_code == 400
    assert response.json()["error"] == 'Type "yolo" to confirm.'
    event.refresh_from_db()
    assert event.is_active


def test_cancelling_needs_admin_or_gold_access(client, create_user_with_groups):
    event = _scoreless_open_event()
    client.force_login(create_user_with_groups("nobody", []))

    response = client.post(
        reverse("admin_competition_action"), {"action": "cancel_event", "open_event": event.pk, "confirm": "yolo"}
    )

    assert response.status_code == 403
    event.refresh_from_db()
    assert event.is_active


@pytest.mark.parametrize(
    "data",
    [
        {"action": "set_max_members", "max_members": "7"},
        {"action": "set_schedule", "end_datetime": "2099-10-03T17:00", "end_timezone": "UTC"},
    ],
    ids=["max-members", "schedule"],
)
def test_a_config_edit_keeps_a_start_the_timer_recorded_meanwhile(admin_client, data):
    """The page's edit loads the config, then the timer records its start: the edit must not write back the stale
    copy, which would mark the competition stopped and bring back the start time it consumed."""
    CompetitionConfig.objects.update_or_create(
        pk=1, defaults={"applications_enabled": False, "competition_start_time": timezone.now() - timedelta(minutes=1)}
    )
    stale = CompetitionConfig.get_config()
    CompetitionConfig.objects.filter(pk=1).update(applications_enabled=True, competition_start_time=None)

    with patch.object(CompetitionConfig, "get_config", return_value=stale):
        response = admin_client.post(reverse("admin_competition_action"), data)

    assert response.status_code == 200, response.content
    config = CompetitionConfig.objects.get(pk=1)
    assert (config.applications_enabled, config.competition_start_time) == (True, None)


@pytest.mark.django_db(transaction=True)  # close_out_event must be the outermost transaction
def test_clearing_leftovers_keeps_the_start_message(admin_client):
    """Like the schedule, it may already be set for the next event."""
    _leftovers()
    CompetitionConfig.objects.update_or_create(pk=1, defaults={"start_message": "Default VM login"})

    assert _post(admin_client, "clear_leftover_data", confirm="yolo").json()["success"]

    assert CompetitionConfig.get_config().start_message == "Default VM login"


@pytest.mark.django_db(transaction=True)  # close_out_event must be the outermost transaction
def test_clearing_leftovers_deletes_queued_announcements(admin_client):
    """A queued copy of the last event's start message must not reach the next event's school."""
    from core.models import QueuedAnnouncement
    from team.models import Team

    _leftovers()
    team, _ = Team.objects.get_or_create(team_number=9, defaults={"team_name": "Team 09"})
    QueuedAnnouncement.objects.create(team=team, message="Default login", sender_name="Black Team")

    assert _post(admin_client, "clear_leftover_data", confirm="yolo").json()["success"]

    assert not QueuedAnnouncement.objects.exists()


@pytest.mark.parametrize("typed", [None, "", "no"])
def test_restarting_a_stopped_played_competition_needs_typed_confirmation(admin_client, typed):
    from scoring.models import ServiceScore

    CompetitionConfig.objects.update_or_create(
        pk=1, defaults={"controlled_applications": ["scoring"], "applications_enabled": False}
    )
    event = _open_event()
    ServiceScore.objects.create(team=_team_with_school(), service_points=1)

    response = _post(admin_client, "start_competition", **({} if typed is None else {"confirm": typed}))
    lines = [json.loads(line) for line in b"".join(response.streaming_content).decode().splitlines()]

    assert lines == [{"done": True, "success": False, "message": 'Type "yolo" to confirm.'}]
    assert not CompetitionConfig.get_config().applications_enabled
    event.refresh_from_db()
    assert event.roster_state == event.RosterState.SETUP


def test_restarting_a_stopped_played_competition_with_typed_confirmation_succeeds(admin_client):
    from scoring.models import ServiceScore

    CompetitionConfig.objects.update_or_create(
        pk=1, defaults={"controlled_applications": ["scoring"], "applications_enabled": False}
    )
    event = _open_event()
    ServiceScore.objects.create(team=_team_with_school(), service_points=1)
    manager = MagicMock()
    manager.__enter__.return_value = manager
    manager.team_account.return_value = (True, "")

    with (
        patch("core.authentik_manager.AuthentikManager", return_value=manager),
        patch("core.services.user_groups.refresh_user_groups"),
        patch("scoring.quotient_sync.sync_quotient_metadata"),
    ):
        response = _post(admin_client, "start_competition", confirm="yolo")
        lines = [json.loads(line) for line in b"".join(response.streaming_content).decode().splitlines()]

    assert lines[-1]["done"] and lines[-1]["success"]
    assert CompetitionConfig.get_config().applications_enabled
    event.refresh_from_db()
    assert event.roster_state == event.RosterState.FROZEN
