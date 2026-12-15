from datetime import date

import pytest
from django.urls import reverse

from registration.models import (
    Event,
    EventRosterLockedError,
    RegistrationEventEnrollment,
    School,
    Season,
    TeamRegistration,
)
from registration.services import (
    ImportBlockedError,
    SchoolChange,
    SchoolListRow,
    add_to_school_list,
    cancel_event,
    clear_school_list,
    event_revision,
    import_school_list,
    remove_team_school,
    school_list_revision,
    set_team_school,
)
from team.models import SchoolInfo, Team

pytestmark = pytest.mark.django_db


@pytest.fixture
def roster():
    season = Season.objects.create(name="Season", year=2026, is_active=True)
    event = Event.objects.create(season=season, name="Qualifier", event_type="qualifier", date=date(2026, 1, 1))
    first = Team.objects.create(team_number=1, team_name="Team 01")
    second = Team.objects.create(team_number=2, team_name="Team 02")
    import_school_list(
        event.pk,
        [SchoolListRow(1, "School One", "coach@example.edu")],
        "gold",
        reviewed_roster=school_list_revision(event),
    )
    return event, first, second


@pytest.mark.parametrize("state", [Event.RosterState.FROZEN, Event.RosterState.LEGACY])
def test_locked_roster_allows_only_contact_changes(roster, state):
    event, first, second = roster
    school = event.team_assignments.get(team=first).school
    other = School.for_name("School Two")
    # The preview's Event instance still says Setup.
    Event.objects.filter(pk=event.pk).update(roster_state=state)
    new_row = SchoolListRow(2, other.name, "other@example.edu")

    with pytest.raises(EventRosterLockedError, match="roster .* is locked"):
        set_team_school(first, other.name, contact_email=new_row.contact_email, change=SchoolChange.RENAME)
    with pytest.raises(EventRosterLockedError, match="roster .* is locked"):
        set_team_school(first, other.name, contact_email=new_row.contact_email)
    with pytest.raises(EventRosterLockedError, match="roster .* is locked"):
        set_team_school(second, other.name, contact_email=new_row.contact_email)
    with pytest.raises(EventRosterLockedError, match="roster .* is locked"):
        remove_team_school(first)
    with pytest.raises(EventRosterLockedError, match="roster .* is locked"):
        clear_school_list()
    with pytest.raises(ImportBlockedError, match="roster .* is locked"):
        add_to_school_list(event.pk, [new_row], "gold", reviewed_event=event_revision(event))
    with pytest.raises(ImportBlockedError, match="roster .* is locked"):
        import_school_list(event.pk, [new_row], "gold", reviewed_roster=school_list_revision(event))

    set_team_school(first, "  SCHOOL   ONE ", contact_email="new-coach@example.edu")
    info = SchoolInfo.objects.get()
    assert (info.team, info.school, info.contact_email) == (first, school, "new-coach@example.edu")
    assert list(event.team_assignments.values_list("team_id", "school_id")) == [(first.pk, school.pk)]


def test_the_open_locked_event_cannot_be_replaced_or_reopened_but_the_next_event_can_import(roster):
    event, first, _ = roster
    next_event = Event.objects.create(
        season=event.season, name="Regional", event_type="regional", date=date(2026, 2, 1)
    )
    Event.objects.filter(pk=event.pk).update(roster_state=Event.RosterState.FROZEN)
    with pytest.raises(EventRosterLockedError, match="still open"):
        next_event.open()

    cancel_event(event, "gold")
    with pytest.raises(EventRosterLockedError, match="cannot be reopened"):
        event.open()
    with pytest.raises(ImportBlockedError, match="cannot be reopened"):
        import_school_list(event.pk, [], "gold", reviewed_roster=school_list_revision(event))
    import_school_list(
        next_event.pk,
        [SchoolListRow(1, "School Two", "next@example.edu")],
        "gold",
        reviewed_roster=school_list_revision(next_event),
    )

    assert event.team_assignments.get(team=first).school.name == "School One"
    assert next_event.team_assignments.get(team=first).school.name == "School Two"
    assert Event.objects.open() == next_event
    assert Event.objects.get(pk=next_event.pk).roster_state == Event.RosterState.SETUP


def test_a_finalized_event_cannot_be_reopened_even_if_its_roster_was_never_locked(roster):
    event, _, _ = roster
    event.close()
    Event.objects.filter(pk=event.pk).update(is_finalized=True)

    with pytest.raises(EventRosterLockedError, match="cannot be reopened"):
        event.open()
    with pytest.raises(ImportBlockedError, match="cannot be reopened"):
        import_school_list(event.pk, [], "gold", reviewed_roster=school_list_revision(event))


def test_assign_teams_refuses_a_locked_event_with_an_eligible_registration(roster, client, gold_team_user):
    event, first, _ = roster
    registration = TeamRegistration.objects.create(school_name="School Two", status="approved")
    registration.contacts.create(name="Coach", email="coach2@example.edu", role="coach")
    RegistrationEventEnrollment.objects.create(event=event, registration=registration)
    Event.objects.filter(pk=event.pk).update(roster_state=Event.RosterState.FROZEN)
    client.force_login(gold_team_user)

    response = client.post(reverse("registration_assign_teams", args=[event.pk]), follow=True)

    assert b"is locked" in response.content
    assert event.team_assignments.get().team == first


@pytest.mark.parametrize(
    ("open_now", "assigned", "number_after"),
    [(True, True, 1), (True, False, 2), (False, True, 1), (False, False, 5)],
)
def test_admin_can_change_the_team_name_but_not_its_locked_slot(roster, admin_client, open_now, assigned, number_after):
    event, first, second = roster
    team = first if assigned else second
    if not open_now:
        event.close()
    Event.objects.filter(pk=event.pk).update(roster_state=Event.RosterState.FROZEN)
    url = reverse("admin:team_team_change", args=[team.pk])

    response = admin_client.post(
        url,
        {
            "team_number": 5,
            "team_name": "Renamed Team",
            "authentik_group": team.authentik_group,
            "is_active": "on" if assigned else "",
        },
    )

    assert response.status_code == 302
    team.refresh_from_db()
    assert (team.team_number, team.team_name) == (number_after, "Renamed Team")
