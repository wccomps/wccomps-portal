"""CSV Replace rechecks and opens an existing event without changing earlier events."""

from datetime import date

import pytest

from registration.models import Event, Season
from registration.services import (
    ImportBlockedError,
    SchoolListRow,
    add_to_school_list,
    import_school_list,
    school_list_revision,
)
from team.models import SchoolInfo, Team

pytestmark = pytest.mark.django_db


@pytest.fixture
def season():
    return Season.objects.create(name="2026", year=2026, is_active=True)


def _event(season, name, active=False):
    return Event.objects.create(
        season=season, name=name, event_type="invitational", date=date(2026, 10, 3), is_active=active
    )


def _rows():
    Team.objects.create(team_number=1, team_name="Team 01")
    return [SchoolListRow(team_number=1, school_name="Example University", contact_email="c@example.edu")]


def test_the_import_refuses_under_the_lock_when_another_event_opened_first(season):
    _event(season, "First", active=True)
    second = _event(season, "Second")
    rows = _rows()

    with pytest.raises(ImportBlockedError, match=r"First \(2026\) is still open"):
        import_school_list(second, rows, "gold", reviewed_roster=school_list_revision(second))

    assert not SchoolInfo.objects.exists()
    assert list(Event.objects.filter(is_active=True).values_list("name", flat=True)) == ["First"]


@pytest.mark.parametrize("apply", [import_school_list, add_to_school_list])
def test_existing_event_from_an_earlier_season_cannot_change_the_list(season, apply):
    event = _event(season, "First", active=apply is add_to_school_list)
    rows = _rows()
    Season.objects.create(name="Next", year=2027).activate()

    with pytest.raises(ImportBlockedError, match="active season changed"):
        if apply is import_school_list:
            import_school_list(event, rows, "gold", reviewed_roster=school_list_revision(event))
        else:
            add_to_school_list(event, rows, "gold")

    assert not SchoolInfo.objects.exists()
    assert Event.objects.open() == (event if apply is add_to_school_list else None)


def test_a_new_event_is_saved_only_when_the_import_goes_ahead(season):
    _event(season, "First", active=True)
    new = Event(season=season, name="New", event_type="qualifier", date=date(2026, 11, 7), registration_open=False)
    rows = _rows()

    with pytest.raises(ImportBlockedError):
        import_school_list(new, rows, "gold", reviewed_roster=school_list_revision(new))

    assert not Event.objects.filter(name="New").exists()


def test_import_opens_the_existing_event_without_changing_registration(season):
    event = _event(season, "New")

    rows = _rows()
    counts = import_school_list(event, rows, "gold", reviewed_roster=school_list_revision(event))

    assert counts["created"] == 1
    assert Event.objects.open() == event
    assert Event.objects.get(pk=event.pk).registration_open


def test_opening_an_event_queues_the_teardown_of_what_earlier_events_left_in_discord(season):
    """Once, when the import opens the event: a second import into the open event opens nothing."""
    from core.models import QueuedTask

    event = _event(season, "New")
    rows = _rows()
    import_school_list(event, rows, "gold", reviewed_roster=school_list_revision(event))
    opened = Event.objects.get(name="New")
    import_school_list(opened, rows, "gold", reviewed_roster=school_list_revision(opened))

    tasks = [task.payload for task in QueuedTask.objects.filter(task_type="reconcile_teams")]
    assert tasks == [{"requested_by": "gold", "open_event_id": opened.pk}]


def test_opening_an_event_queues_the_discord_and_nextcloud_reconciles_together(season):
    from core.models import QueuedTask

    event = _event(season, "New")
    rows = _rows()
    import_school_list(event, rows, "gold", reviewed_roster=school_list_revision(event))
    opened = Event.objects.get(name="New")

    queued = QueuedTask.objects.filter(task_type__startswith="reconcile_").order_by("pk")
    rows = queued.values_list("task_type", "backend", "payload__open_event_id")
    assert list(rows) == [("reconcile_teams", "discord", opened.pk), ("reconcile_nextcloud", "worker", opened.pk)]


def test_opening_an_event_without_discord_queues_only_the_worker_tasks(season, settings):
    from core.models import QueuedTask

    settings.DISCORD_BOT_TOKEN = ""
    event = _event(season, "New")
    rows = _rows()
    import_school_list(event, rows, "gold", reviewed_roster=school_list_revision(event))
    opened = Event.objects.get(name="New")

    queued = QueuedTask.objects.order_by("pk").values_list("task_type", "backend", "payload")
    assert list(queued) == [
        ("reconcile_nextcloud", "worker", {"requested_by": "gold", "open_event_id": opened.pk}),
        ("reset_nextcloud_team", "worker", {"team_number": 1}),  # team 1's new school
    ]


def test_a_row_for_a_team_that_no_longer_exists_blocks_the_import(season):
    event = _event(season, "Invitational")

    with pytest.raises(ImportBlockedError, match="These teams no longer exist: 9. Upload the file again."):
        import_school_list(
            event,
            [SchoolListRow(9, "Example University", "c@example.edu")],
            "gold",
            reviewed_roster=school_list_revision(event),
        )

    assert not event.is_active
    assert not SchoolInfo.objects.exists()


def test_importing_into_an_event_that_is_not_open_replaces_the_assignments_it_already_has(season):
    from registration.models import EventTeamAssignment, School

    event = _event(season, "Invitational")
    stale_team = Team.objects.create(team_number=9, team_name="Team 09")
    EventTeamAssignment.objects.create(event=event, team=stale_team, school=School.for_name("Example University"))

    rows = _rows()
    import_school_list(event, rows, "gold", reviewed_roster=school_list_revision(event))

    assert list(event.team_assignments.values_list("team__team_number", "school__name")) == [(1, "Example University")]


def test_a_queued_announcement_is_not_live_data(season):
    """It isn't a team using its number: it neither blocks re-importing the open event's list nor reads as
    leftovers."""
    from django.utils import timezone

    from core.models import QueuedAnnouncement
    from registration.services import import_problem
    from registration.stage import Stage, event_stage

    team = Team.objects.create(team_number=1, team_name="Team 01")
    QueuedAnnouncement.objects.create(team=team, message="Hi", sender_name="gold", delivered_at=timezone.now())

    assert event_stage().stage == Stage.IDLE
    assert import_problem(_event(season, "Open", active=True)) == ""


def test_opening_an_event_drops_announcements_queued_for_the_last_one(season):
    """Queued after the teardown for a team number with no channels, it would reach the new school that links it."""
    from core.models import QueuedAnnouncement

    rows = _rows()
    QueuedAnnouncement.objects.create(team=Team.objects.get(), message="Old event", sender_name="gold")

    event = _event(season, "Next")
    import_school_list(event, rows, "gold", reviewed_roster=school_list_revision(event))

    assert not QueuedAnnouncement.objects.exists()


def test_re_importing_the_list_keeps_a_teams_channels_and_files_while_its_school_stays(season):
    """Replacing the list keeps an unchanged school's channels, files and local sessions."""
    from django.test import Client
    from django.urls import reverse

    from core.models import QueuedTask
    from core.tests.roles import make_user

    event = _event(season, "Open", active=True)
    rows = _rows()
    Team.objects.create(team_number=2, team_name="Team 02")
    rows.append(SchoolListRow(team_number=2, school_name="Other College", contact_email="c@example.edu"))
    Team.objects.create(team_number=3, team_name="Team 03")
    rows.append(SchoolListRow(team_number=3, school_name="Leaving College", contact_email="c@example.edu"))
    import_school_list(event, rows, "gold", reviewed_roster=school_list_revision(event))
    QueuedTask.objects.update(status="completed")  # the first schools' resets
    Team.objects.update(discord_role_id=5, discord_category_id=6)
    sessions = {}
    for team in Team.objects.all():
        account = Client()
        account.force_login(make_user(f"team{team.team_number:02d}", [team.authentik_group]))
        sessions[team.team_number] = account

    rows[1] = SchoolListRow(team_number=2, school_name="Third College", contact_email="c@example.edu")
    rows.pop()
    import_school_list(event, rows, "gold", reviewed_roster=school_list_revision(event))

    marked = Team.objects.filter(channels_need_clearing=True).values_list("team_number", flat=True)
    assert list(marked) == [2]
    queued = QueuedTask.objects.filter(status="pending").order_by("pk").values_list("task_type", "payload__team_number")
    assert list(queued) == [("clear_team_channels", 2), ("reset_nextcloud_team", 2)]
    assert sessions[1].get(reverse("home")).url == reverse("ticket_list")
    for slot in (2, 3):
        response = sessions[slot].get(reverse("home"))
        assert response.status_code == 302
        assert not response.wsgi_request.user.is_authenticated


def test_re_importing_the_list_drops_the_announcements_queued_for_a_team_given_another_school(season):
    from core.models import QueuedAnnouncement

    event = _event(season, "Open", active=True)
    rows = _rows()
    Team.objects.create(team_number=2, team_name="Team 02")
    rows.append(SchoolListRow(team_number=2, school_name="Other College", contact_email="c@example.edu"))
    import_school_list(event, rows, "gold", reviewed_roster=school_list_revision(event))
    for team in Team.objects.all():
        QueuedAnnouncement.objects.create(team=team, message="Before", sender_name="gold")

    rows[1] = SchoolListRow(team_number=2, school_name="Third College", contact_email="c@example.edu")
    import_school_list(event, rows, "gold", reviewed_roster=school_list_revision(event))

    assert list(QueuedAnnouncement.objects.values_list("team__team_number", flat=True)) == [1]
