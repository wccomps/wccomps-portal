"""Adding schools to the open event: new schools get free teams, schools already on the list keep theirs."""

from datetime import date

import pytest

from registration.models import Event, EventTeamAssignment, School, Season
from registration.services import (
    ImportBlockedError,
    SchoolListRow,
    add_to_school_list,
    event_revision,
    free_teams,
    held_schools,
    school_list_revision,
    set_team_school,
)
from team.models import SchoolInfo, Team, default_team_name

pytestmark = pytest.mark.django_db


@pytest.fixture
def season():
    return Season.objects.create(name="2026", year=2026, is_active=True)


@pytest.fixture
def event(season):
    return Event.objects.create(
        season=season, name="Invitational", event_type="invitational", date=date(2026, 10, 3), is_active=True
    )


@pytest.fixture
def teams():
    return [Team.objects.create(team_number=n, team_name=f"Team {n:02d}", is_active=False) for n in range(1, 5)]


def _school_on(team, name):
    set_team_school(team, name, contact_email="c@example.edu", updated_by="gold")


def _row(number, name):
    return SchoolListRow(team_number=number, school_name=name, contact_email="new@example.edu")


def _holders():
    return dict(SchoolInfo.objects.values_list("team__team_number", "school__name"))


def test_new_schools_get_their_teams_and_existing_schools_keep_theirs(event, teams):
    _school_on(teams[0], "School One")
    Team.objects.filter(team_number__in=[3, 4]).update(team_name="Old Name")
    Team.objects.filter(team_number=4).update(is_active=True)
    rows = [
        _row(3, "School Two"),
        SchoolListRow(4, "School Three", "coach@example.edu", "backup@example.edu", "Contact the coach first."),
    ]

    counts = add_to_school_list(event.pk, rows, "gold", reviewed_event=event_revision(event))

    assert counts == {"created": 2, "activated": 1}
    assert _holders() == {1: "School One", 3: "School Two", 4: "School Three"}
    assert dict(event.team_assignments.values_list("team__team_number", "school__name")) == _holders()
    for team in Team.objects.filter(team_number__in=[3, 4]):
        assert team.is_active
        assert team.team_name == default_team_name(team.team_number)
    info = SchoolInfo.objects.get(team=teams[3])
    assert (info.contact_email, info.secondary_email, info.notes, info.updated_by) == (
        "coach@example.edu",
        "backup@example.edu",
        "Contact the coach first.",
        "gold",
    )
    assert event.team_assignments.get(team=teams[3]).registration is None


def test_adding_never_touches_existing_teams_names_or_assignments(event, teams):
    _school_on(teams[0], "School One")
    Team.objects.filter(team_number=1).update(team_name="School One Team")

    add_to_school_list(event.pk, [_row(2, "School Two")], "gold", reviewed_event=event_revision(event))

    assert Team.objects.get(team_number=1).team_name == "School One Team"
    assert EventTeamAssignment.objects.get(event=event, team=teams[0]).school.name == "School One"


def test_adding_is_allowed_after_a_packet_went_out_and_teams_linked_discord(event, teams):
    from django.contrib.auth.models import User
    from packets.models import Packet

    from team.models import DiscordLink

    _school_on(teams[0], "School One")
    Packet.objects.create(
        event=event,
        title="Packet",
        file_data=b"x",
        filename="p.pdf",
        mime_type="application/pdf",
        file_size=1,
        status="completed",
        uploaded_by="gold",
    )
    user = User.objects.create(username="member")
    DiscordLink.objects.create(discord_id=1, discord_username="member", user=user, team=teams[0], is_active=True)

    add_to_school_list(event.pk, [_row(2, "School Two")], "gold", reviewed_event=event_revision(event))

    assert _holders() == {1: "School One", 2: "School Two"}


def test_adding_needs_the_open_event(season, event, teams):
    other = Event.objects.create(season=season, name="Next", event_type="invitational", date=date(2026, 11, 7))

    with pytest.raises(ImportBlockedError, match="Open the event from Seasons before adding schools"):
        add_to_school_list(other.pk, [_row(2, "School Two")], "gold", reviewed_event=event_revision(other))

    event.is_active = False
    event.save()
    with pytest.raises(ImportBlockedError, match="Open the event from Seasons before adding schools"):
        add_to_school_list(event.pk, [_row(2, "School Two")], "gold", reviewed_event=event_revision(event))
    assert not SchoolInfo.objects.exists()


def test_a_team_given_a_school_since_the_preview_refuses_the_whole_add(event, teams):
    _school_on(teams[1], "School One")

    with pytest.raises(ImportBlockedError, match="Team 2 is no longer free"):
        add_to_school_list(
            event.pk, [_row(3, "School Two"), _row(2, "School Three")], "gold", reviewed_event=event_revision(event)
        )

    assert _holders() == {2: "School One"}
    assert not Team.objects.get(team_number=3).is_active


def test_a_team_held_at_the_open_event_alone_is_not_free(event, teams):
    EventTeamAssignment.objects.create(event=event, team=teams[1], school=School.for_name("School One"))

    with pytest.raises(ImportBlockedError, match="Team 2 is no longer free"):
        add_to_school_list(event.pk, [_row(2, "School Two")], "gold", reviewed_event=event_revision(event))

    assert EventTeamAssignment.objects.get(event=event, team=teams[1]).school.name == "School One"
    assert 2 not in set(free_teams(event).values_list("team_number", flat=True))


def test_a_school_put_on_the_list_since_the_preview_refuses_the_whole_add(event, teams):
    _school_on(teams[0], "School One")

    with pytest.raises(ImportBlockedError, match="school one is already on the list"):
        add_to_school_list(
            event.pk, [_row(2, "School Two"), _row(3, "school one")], "gold", reviewed_event=event_revision(event)
        )

    assert _holders() == {1: "School One"}


def test_a_row_for_a_team_that_no_longer_exists_refuses_the_add(event, teams):
    with pytest.raises(ImportBlockedError, match="These teams no longer exist: 9"):
        add_to_school_list(event.pk, [_row(9, "School Two")], "gold", reviewed_event=event_revision(event))


def test_free_teams_are_those_no_school_holds(event, teams):
    _school_on(teams[0], "School One")

    assert list(free_teams(event).order_by("team_number").values_list("team_number", flat=True)) == [2, 3, 4]


@pytest.mark.parametrize("leftover", ["discord_link", "ticket", "incident", "ticket_counter"])
def test_a_team_still_carrying_per_team_data_is_not_free(event, teams, leftover):
    from django.contrib.auth.models import User
    from django.utils import timezone
    from scoring.models import IncidentReport

    from team.models import DiscordLink
    from ticketing.models import Ticket

    if leftover == "discord_link":
        user = User.objects.create(username="member")
        DiscordLink.objects.create(discord_id=1, discord_username="member", user=user, team=teams[1], is_active=True)
    elif leftover == "ticket":
        Ticket.objects.create(ticket_number="T002-001", team=teams[1], title="Help")
    elif leftover == "incident":
        IncidentReport.objects.create(team=teams[1], source_ip="192.0.2.1", attack_detected_at=timezone.now())
    else:
        Team.objects.filter(pk=teams[1].pk).update(ticket_counter=1)

    assert 2 not in set(free_teams(event).values_list("team_number", flat=True))
    with pytest.raises(ImportBlockedError, match="Team 2 is no longer free"):
        add_to_school_list(event.pk, [_row(2, "School Two")], "gold", reviewed_event=event_revision(event))


@pytest.mark.parametrize("change", ["replace-school", "remove", "clear", "replace-list"])
def test_started_orange_grading_cannot_pass_to_another_school(event, teams, django_user_model, change):
    from orange_team.models import OrangeAssignment, OrangeCheck

    from registration.models import EventRosterLockedError
    from registration.services import clear_school_list, close_out_problem, import_school_list, remove_team_school
    from registration.stage import event_stage

    team = teams[0]
    _school_on(team, "Original School")
    assignment = OrangeAssignment.objects.create(
        orange_check=OrangeCheck.objects.create(title="Example check"),
        user=django_user_model.objects.create_user(username="grader"),
        team=team,
        status="submitted",
    )

    with pytest.raises(ImportBlockedError if change == "replace-list" else EventRosterLockedError):
        match change:
            case "replace-school":
                _school_on(team, "Next School")
            case "remove":
                remove_team_school(team)
            case "clear":
                clear_school_list()
            case "replace-list":
                import_school_list(
                    event.pk, [_row(1, "Next School")], "gold", reviewed_roster=school_list_revision(event)
                )

    assert event.team_assignments.get().school.name == "Original School"
    assert _holders() == {1: "Original School"}
    assert OrangeAssignment.objects.get(pk=assignment.pk).status == "submitted"
    assert close_out_problem(event_stage()).startswith("Nothing to close out")


@pytest.mark.parametrize("saved", ["zero-score", "met", "zero-points"])
def test_pending_assignment_with_saved_grading_cannot_change_schools(event, teams, django_user_model, saved):
    from orange_team.models import OrangeAssignment, OrangeAssignmentResult, OrangeCheck, OrangeCheckCriterion

    from registration.models import EventRosterLockedError

    team = teams[0]
    _school_on(team, "Original School")
    check = OrangeCheck.objects.create(title="Check")
    assignment = OrangeAssignment.objects.create(
        orange_check=check,
        team=team,
        user=django_user_model.objects.create_user(username="grader"),
        score=0 if saved == "zero-score" else None,
    )
    OrangeAssignmentResult.objects.create(
        assignment=assignment,
        criterion=OrangeCheckCriterion.objects.create(orange_check=check, label="Test", points=5),
        met=saved == "met",
        points_awarded=0 if saved == "zero-points" else None,
    )
    with pytest.raises(EventRosterLockedError, match="grading work"):
        _school_on(team, "Next School")
    assert event.team_assignments.get().school.name == "Original School"
    assert _holders() == {1: "Original School"}


@pytest.mark.parametrize("status", ["pending", "in_progress"])
def test_only_started_orange_grading_reserves_an_unassigned_slot(event, teams, django_user_model, status):
    from orange_team.models import OrangeAssignment, OrangeCheck

    team = teams[0]
    OrangeAssignment.objects.create(
        orange_check=OrangeCheck.objects.create(title="Example check"),
        user=django_user_model.objects.create_user(username="grader"),
        team=team,
        status=status,
    )

    if status == "pending":
        add_to_school_list(event.pk, [_row(1, "Late School")], "gold", reviewed_event=event_revision(event))
        assert event.team_assignments.get().school.name == "Late School"
    else:
        with pytest.raises(ImportBlockedError, match="Team 1 is no longer free"):
            add_to_school_list(event.pk, [_row(1, "Late School")], "gold", reviewed_event=event_revision(event))
        assert not event.team_assignments.exists()


def test_held_schools_are_those_on_the_list_or_at_the_event(event, teams):
    _school_on(teams[0], "School One")
    EventTeamAssignment.objects.create(event=event, team=teams[1], school=School.for_name("School Two"))

    assert held_schools(["school one", "school two", "school three"], event) == {"school one", "school two"}


def test_handing_over_a_team_with_old_channels_queues_their_removal_ahead_of_a_link(event, teams):
    """The last school's role and category outlived its teardown (the bot was down, or a delete failed): the team is
    still free, and handing it over queues their removal before any setup a new member's link queues."""
    from core.models import QueuedTask
    from core.queued_tasks import SetupTeamInfrastructure

    Team.objects.filter(pk=teams[1].pk).update(discord_role_id=5, discord_category_id=6)
    assert 2 in set(free_teams(event).values_list("team_number", flat=True))

    add_to_school_list(event.pk, [_row(2, "School Two")], "gold", reviewed_event=event_revision(event))
    QueuedTask.enqueue(SetupTeamInfrastructure(team_number=2))

    queued = QueuedTask.objects.order_by("created_at", "pk").values_list("task_type", "backend", "payload__team_number")
    assert list(queued) == [
        ("clear_team_channels", "discord", 2),
        ("reset_nextcloud_team", "worker", 2),
        ("setup_team_infrastructure", "discord", 2),
    ]
    assert Team.objects.get(pk=teams[1].pk).channels_need_clearing


def test_two_hand_overs_queue_one_removal_and_one_reset(event, teams):
    """The second hand-over finds both still pending."""
    from core.models import QueuedTask

    Team.objects.filter(pk=teams[1].pk).update(discord_role_id=5, discord_category_id=6)
    set_team_school(teams[1], "School Two", contact_email="a@example.com")
    set_team_school(teams[1], "School Three", contact_email="a@example.com")

    queued = QueuedTask.objects.order_by("created_at", "pk").values_list("task_type", flat=True)
    assert list(queued) == ["clear_team_channels", "reset_nextcloud_team"]


def test_hand_overs_of_two_teams_queue_a_removal_and_a_reset_for_each(event, teams):
    """One team's pending removal and reset are no other team's."""
    from core.models import QueuedTask

    Team.objects.filter(pk__in=[teams[1].pk, teams[2].pk]).update(discord_role_id=5, discord_category_id=6)
    set_team_school(teams[1], "School Two", contact_email="a@example.com")
    set_team_school(teams[2], "School Three", contact_email="a@example.com")

    queued = QueuedTask.objects.order_by("created_at", "pk").values_list("task_type", "payload__team_number")
    assert list(queued) == [
        ("clear_team_channels", 2),
        ("reset_nextcloud_team", 2),
        ("clear_team_channels", 3),
        ("reset_nextcloud_team", 3),
    ]


@pytest.mark.parametrize(
    "leftover",
    [{"discord_role_id": 5}, {"discord_category_id": 6}, {"channels_need_clearing": True}],
    ids=["role only", "category only", "removal still owed"],
)
def test_any_one_discord_leftover_queues_its_removal_on_a_hand_over(event, teams, leftover):
    """A role without a category, a category without a role, or a removal marked but never queued (its task was
    deleted) is each still on Discord: the hand-over marks the team and queues the removal for it."""
    from core.models import QueuedTask

    Team.objects.filter(pk=teams[1].pk).update(**leftover)

    set_team_school(teams[1], "School Two", contact_email="a@example.com")

    queued = QueuedTask.objects.order_by("created_at", "pk").values_list("task_type", "payload__team_number")
    assert list(queued) == [("clear_team_channels", 2), ("reset_nextcloud_team", 2)]
    assert Team.objects.get(pk=teams[1].pk).channels_need_clearing


def _handed_over_again(team):
    """The team's school changes once its first assignment's queued work is done."""
    from core.models import QueuedTask

    set_team_school(team, "School Two", contact_email="a@example.com")
    QueuedTask.objects.update(status="completed")
    set_team_school(team, "School Three", contact_email="a@example.com")
    return list(QueuedTask.objects.filter(status="pending").values_list("task_type", "backend", "payload__team_number"))


def test_a_hand_over_without_discord_leftovers_resets_the_nextcloud_account(event, teams):
    assert _handed_over_again(teams[1]) == [("reset_nextcloud_team", "worker", 2)]
    assert not Team.objects.get(pk=teams[1].pk).channels_need_clearing


def test_an_implicit_handover_refuses_to_carry_linked_members(event, teams):
    from django.contrib.auth.models import User

    from registration.services import TeamLinkedError
    from team.models import DiscordLink

    _school_on(teams[1], "School Two")
    Team.objects.filter(pk=teams[1].pk).update(discord_role_id=5, discord_category_id=6)
    user = User.objects.create(username="member02")
    DiscordLink.objects.create(discord_id=22, discord_username="m", user=user, team=teams[1], is_active=True)

    with pytest.raises(TeamLinkedError):
        _school_on(teams[1], "School Three")

    assert _holders() == {2: "School Two"}
    assert DiscordLink.objects.filter(user=user, team=teams[1], is_active=True).exists()


def test_a_hand_over_without_discord_resets_the_nextcloud_account(event, teams, settings):
    settings.DISCORD_BOT_TOKEN = ""
    Team.objects.filter(pk=teams[1].pk).update(discord_role_id=5, discord_category_id=6)

    assert _handed_over_again(teams[1]) == [("reset_nextcloud_team", "worker", 2)]


def test_the_same_school_keeping_its_team_queues_no_removal_or_reset(event, teams):
    from core.models import QueuedTask

    set_team_school(teams[1], "School Two", contact_email="a@example.com")
    QueuedTask.objects.update(status="completed")
    Team.objects.filter(pk=teams[1].pk).update(discord_role_id=5, discord_category_id=6)
    set_team_school(teams[1], "School Two", contact_email="b@example.com")

    assert not QueuedTask.objects.filter(status="pending").exists()
    assert not Team.objects.get(pk=teams[1].pk).channels_need_clearing


def test_clearing_the_school_list_is_refused_while_a_team_has_linked_members(event, teams):
    from django.contrib.auth.models import User

    from registration.services import LINKED_TEAMS_CLEAR, TeamLinkedError, clear_school_list, set_team_school
    from team.models import DiscordLink

    set_team_school(teams[0], "School One", contact_email="a@example.com")
    user = User.objects.create(username="member01")
    DiscordLink.objects.create(discord_id=11, discord_username="m", user=user, team=teams[0], is_active=True)

    with pytest.raises(TeamLinkedError, match="Close Out Event or Clear leftover data unlinks them first"):
        clear_school_list()

    assert str(LINKED_TEAMS_CLEAR).startswith("Teams have linked Discord members")
    assert SchoolInfo.objects.exists()


@pytest.mark.parametrize("change", ["remove", "clear"])
def test_a_member_unlinked_before_does_not_hold_back_removing_or_clearing_the_school(event, teams, change):
    """An inactive link does not hold back removal, and the outgoing school's local session ends."""
    from django.contrib.auth.models import User
    from django.test import Client
    from django.urls import reverse

    from core.tests.roles import make_user
    from registration.services import clear_school_list, remove_team_school
    from team.models import DiscordLink

    set_team_school(teams[0], "School One", contact_email="a@example.com")
    Team.objects.filter(pk=teams[0].pk).update(is_active=True)
    user = User.objects.create(username="member01")
    DiscordLink.objects.create(discord_id=11, discord_username="m", user=user, team=teams[0], is_active=False)
    account = Client()
    account.force_login(make_user("team01", [teams[0].authentik_group]))
    assert account.get(reverse("home")).url == reverse("ticket_list")

    match change:
        case "remove":
            remove_team_school(teams[0])
        case "clear":
            clear_school_list()

    assert not SchoolInfo.objects.exists()
    assert not event.team_assignments.exists()
    response = account.get(reverse("home"))
    assert response.status_code == 302
    assert not response.wsgi_request.user.is_authenticated

    # An external sign-in while the slot is vacant must not authorize a session for the next school.
    account.force_login(User.objects.get(username="team01"))
    add_to_school_list(event.pk, [_row(1, "New School")], "gold", reviewed_event=event_revision(event))
    assert not account.get(reverse("home")).wsgi_request.user.is_authenticated


@pytest.mark.django_db(transaction=True)
def test_add_does_not_wait_for_a_new_accounts_lock_after_locking_teams(event, teams, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event as Signal

    from django.db import connection, transaction

    from core.auth_utils import lock_account
    from core.tests.roles import make_user
    from registration import services

    captured, resume = Signal(), Signal()
    lock_batch = services.lock_team_accounts

    def capture(batch):
        accounts = lock_batch(batch)
        captured.set()
        assert resume.wait(timeout=5)
        return accounts

    def add():
        try:
            return add_to_school_list(event.pk, [_row(1, "New School")], "gold", reviewed_event=event_revision(event))
        finally:
            connection.close()

    monkeypatch.setattr(services, "lock_team_accounts", capture)
    with ThreadPoolExecutor(1) as pool:
        adding = pool.submit(add)
        try:
            assert captured.wait(timeout=5)
            user = make_user("team01", [teams[0].authentik_group])
            with transaction.atomic():
                lock_account(user.usergroups.authentik_id)
                resume.set()
                assert adding.result(timeout=5) == {"created": 1, "activated": 1}
        finally:
            resume.set()
    assert _holders() == {1: "New School"}


@pytest.mark.parametrize("remove", [True, False], ids=["remove-one", "clear-list"])
def test_vacating_a_slot_does_not_let_a_successor_inherit_its_tickets(event, teams, remove):
    from registration.services import (
        SchoolHasPrivateRecordsError,
        clear_school_list,
        import_school_list,
        remove_team_school,
    )
    from ticketing.models import Ticket

    team = teams[0]
    _school_on(team, "First School")
    ticket = Ticket.objects.create(team=team, ticket_number="T001-001", title="Private ticket")
    if remove:
        remove_team_school(team)
    else:
        clear_school_list()

    with pytest.raises(SchoolHasPrivateRecordsError, match="Team 1 has tickets or incident reports"):
        _school_on(team, "Next School")
    with pytest.raises(ImportBlockedError, match="Team 1 is no longer free"):
        add_to_school_list(event.pk, [_row(1, "Next School")], "gold", reviewed_event=event_revision(event))
    with pytest.raises(ImportBlockedError, match="Teams have already started using their team numbers"):
        import_school_list(event.pk, [_row(1, "Next School")], "gold", reviewed_roster=school_list_revision(event))

    assert not _holders()
    assert not event.team_assignments.exists()
    assert Ticket.objects.filter(pk=ticket.pk, team=team).exists()
    ticket.delete()
    add_to_school_list(event.pk, [_row(1, "Next School")], "gold", reviewed_event=event_revision(event))
    assert _holders() == {1: "Next School"}


@pytest.mark.django_db(transaction=True)
def test_add_refuses_a_slot_linked_after_selection(event, teams, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from django.db import connection

    from core.services.linking import execute_link
    from core.tests.roles import make_user
    from registration import services
    from team.models import DiscordLink

    team = teams[0]
    Team.objects.filter(pk=team.pk).update(is_active=True)
    user = make_user("team01", [team.authentik_group])
    row = _row(1, "Next School")
    assert free_teams(event).filter(pk=team.pk).exists()
    lock_accounts = services.lock_team_accounts

    def confirm_link():
        try:
            return execute_link(1, "member", user, team)
        finally:
            connection.close()

    def lock_after_link(batch):
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(confirm_link).result(timeout=5) is None
        return lock_accounts(batch)

    monkeypatch.setattr(services, "lock_team_accounts", lock_after_link)
    with pytest.raises(ImportBlockedError, match="Team 1 is no longer free"):
        add_to_school_list(event.pk, [row], "gold", reviewed_event=event_revision(event))
    assert DiscordLink.objects.filter(team=team, user=user, is_active=True).exists()
    assert not event.team_assignments.exists()
