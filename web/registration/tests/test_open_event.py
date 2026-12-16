import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import pytest
from django.db import close_old_connections
from django.urls import reverse
from django.utils import timezone
from scoring.models import ScorecardDelivery, ScorecardDispatch, ServiceScore

from core.models import CompetitionConfig, QueuedAnnouncement, QueuedTask
from core.services.competition import run_lock
from registration.models import Event, EventRosterLockedError, EventTeamAssignment, School, Season
from registration.services import (
    ImportBlockedError,
    SchoolListRow,
    event_revision,
    import_school_list,
    open_event_for_roster,
    recovery_events,
    school_list_revision,
    set_team_school,
)
from registration.stage import event_stage
from team.models import SchoolInfo, Team

pytestmark = pytest.mark.django_db


def _event(season, name="Invitational", **fields):
    return Event.objects.create(season=season, name=name, date=date(2026, 10, 3), event_type="invitational", **fields)


@pytest.fixture
def target():
    return _event(Season.objects.create(name="2026", year=2026, is_active=True))


def _team():
    return Team.objects.create(team_number=1, team_name="Team 01")


def test_gold_post_opens_an_empty_event_and_queues_cleanup_for_it(client, gold_team_user, target):
    QueuedAnnouncement.objects.create(team=_team(), message="Earlier event", sender_name="gold")
    placeholder = ScorecardDispatch.objects.create(event=target, legacy=True)
    client.force_login(gold_team_user)
    url = reverse("registration_event_open", args=[target.pk])
    assert client.get(url).status_code == 405
    assert Event.objects.open() is None
    page = client.get(reverse("registration_event_detail", args=[target.pk])).content.decode()
    assert "Discord channel and role cleanup by team slot" in page
    assert "delete team accounts and files" in page
    assert "Wait for cleanup to finish before canceling, closing out, switching events" in page
    revision = re.search(r'name="revision" value="([^"]+)"', page)[1]

    response = client.post(url, {"revision": revision})

    assert response.url == reverse("registration_event_detail", args=[target.pk])
    assert Event.objects.open() == target
    assert not SchoolInfo.objects.exists() and not target.team_assignments.exists()
    assert not QueuedAnnouncement.objects.exists()
    assert ScorecardDispatch.objects.get(event=target) == placeholder
    tasks = QueuedTask.objects.filter(task_type__in=["reconcile_teams", "reconcile_nextcloud"])
    assert dict(tasks.values_list("task_type", "payload__open_event_id")) == {
        "reconcile_teams": target.pk,
        "reconcile_nextcloud": target.pk,
    }


@pytest.mark.parametrize(
    ("blocker", "error"),
    [
        ("running", "competition is running"),
        ("another event", "Other .* is already open"),
        ("old season", "active season changed"),
        ("frozen", "cannot be reopened"),
        ("occupied", "already has a roster or event records"),
        ("school list", "A school list already exists"),
        ("scores", "scores that are not recorded"),
        ("edited", "event changed since the page loaded"),
        ("season renamed", "event changed since the page loaded"),
        ("deleted", "event changed since the page loaded"),
    ],
)
def test_a_stale_or_occupied_target_does_not_open_or_queue_cleanup(target, blocker, error):
    target_id, revision = target.pk, event_revision(target)
    team = _team()
    if blocker == "running":
        CompetitionConfig.objects.update_or_create(pk=1, defaults={"applications_enabled": True})
    elif blocker == "another event":
        _event(target.season, "Other", is_active=True)
    elif blocker == "old season":
        Season.objects.create(name="2027", year=2027).activate()
    elif blocker == "frozen":
        Event.objects.filter(pk=target_id).update(roster_state=Event.RosterState.FROZEN)
    elif blocker == "occupied":
        EventTeamAssignment.objects.create(event=target, team=team, school=School.for_name("Example University"))
    elif blocker == "school list":
        set_team_school(team, "Example University", contact_email="coach@example.edu")
    elif blocker == "scores":
        ServiceScore.objects.create(team=team, service_points=10)
    elif blocker == "edited":
        target.name = "Changed"
        target.save(update_fields=["name", "updated_at"])
    elif blocker == "season renamed":
        Season.objects.filter(pk=target.season_id).update(name="Renamed season")
    else:
        target.delete()
    announcements = QueuedAnnouncement.objects.create(team=team, message="Earlier event", sender_name="gold")

    with pytest.raises(ImportBlockedError, match=error):
        open_event_for_roster(target_id, revision, "gold")

    assert not Event.objects.filter(pk=target_id, is_active=True).exists()
    assert not QueuedTask.objects.filter(task_type__in=["reconcile_teams", "reconcile_nextcloud"]).exists()
    assert QueuedAnnouncement.objects.filter(pk=announcements.pk).exists()
    if blocker == "school list":
        assert SchoolInfo.objects.get(team=team).school_name == "Example University"


@pytest.mark.parametrize("history", ["placeholder", "delivery", "paused", "revised", "nonlegacy"])
def test_roster_targets_distinguish_empty_legacy_seeds_from_dispatch_history(target, history):
    team = _team()
    dispatch = ScorecardDispatch.objects.create(
        event=target,
        legacy=history != "nonlegacy",
        paused_at=timezone.now() if history == "paused" else None,
        revision=int(history == "revised"),
    )
    if history == "delivery":
        ScorecardDelivery.objects.create(
            dispatch=dispatch,
            team=team,
            school=School.for_name("Earlier School"),
            team_number=team.team_number,
            school_name="Earlier School",
        )

    rows = [SchoolListRow(team.team_number, "Incoming School", "coach@example.edu")]
    replace_revision = school_list_revision(target)
    if history == "placeholder":
        assert recovery_events(event_stage()) == [target]
        import_school_list(target.pk, rows, "gold", reviewed_roster=replace_revision)
        assert Event.objects.open() == target
    else:
        assert recovery_events(event_stage()) == []
        with pytest.raises(ImportBlockedError, match="already has a roster or event records"):
            open_event_for_roster(target.pk, event_revision(target), "gold")
        with pytest.raises(ImportBlockedError, match="already has event records"):
            import_school_list(target.pk, rows, "gold", reviewed_roster=replace_revision)
        assert not Event.objects.open()
        assert not QueuedTask.objects.exists()
        assert not SchoolInfo.objects.exists()

    saved = ScorecardDispatch.objects.get(pk=dispatch.pk)
    assert (saved.event_id, saved.legacy, saved.paused_at, saved.revision) == (
        target.pk,
        dispatch.legacy,
        dispatch.paused_at,
        dispatch.revision,
    )
    assert saved.deliveries.count() == int(history == "delivery")


def test_open_does_not_replace_another_event_even_in_setup(target):
    current = _event(target.season, "Current", is_active=True)

    with pytest.raises(EventRosterLockedError, match="Close or cancel it"):
        target.open()

    assert Event.objects.open() == current


@pytest.mark.django_db(transaction=True)
def test_an_inflight_start_or_stop_refuses_to_open_the_event(target):
    def attempt_open():
        try:
            with pytest.raises(ImportBlockedError, match="start or stop is running"):
                open_event_for_roster(target.pk, event_revision(target), "gold")
        finally:
            close_old_connections()

    with run_lock() as taken, ThreadPoolExecutor(max_workers=1) as pool:
        assert taken
        pool.submit(attempt_open).result(timeout=5)

    assert Event.objects.open() is None
