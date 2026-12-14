"""Django admin cannot change registration decisions or event assignments."""

from datetime import date

import pytest
from django.urls import reverse

from registration.models import Event, EventTeamAssignment, School, Season, TeamRegistration
from team.models import Team

pytestmark = pytest.mark.django_db


def test_the_event_page_cannot_add_change_or_delete_assignments(admin_client):
    season = Season.objects.create(name="2026", year=2026, is_active=True)
    event = Event.objects.create(
        season=season, name="Inv", event_type="invitational", date=date(2026, 10, 3), is_active=True
    )
    team = Team.objects.create(team_number=4, team_name="Team 04")
    EventTeamAssignment.objects.create(event=event, team=team, school=School.for_name("Example University"))

    page = admin_client.get(reverse("admin:registration_event_change", args=[event.pk])).content.decode()

    assert "Example University" in page
    assert 'name="team_assignments-0-school"' not in page
    assert 'name="team_assignments-0-team"' not in page
    assert 'name="team_assignments-0-DELETE"' not in page
    assert "team_assignments-__prefix__-school" not in page


def test_the_event_page_cannot_open_an_event(admin_client):
    season = Season.objects.create(name="2026", year=2026, is_active=True)
    event = Event.objects.create(season=season, name="Inv", event_type="invitational", date=date(2026, 10, 3))

    page = admin_client.get(reverse("admin:registration_event_change", args=[event.pk])).content.decode()

    assert 'name="is_active"' not in page


def test_registration_admin_can_correct_enrollments_and_contacts_but_not_decide(admin_client, admin_user):
    school = School.for_name("Example University")
    other = School.for_name("Other College")
    registration = TeamRegistration.objects.create(school_name=school.name, status="approved", school=school)
    season = Season.objects.create(name="2026", year=2026)
    event = Event.objects.create(season=season, name="Inv", event_type="invitational", date=date(2026, 10, 3))
    corrected_event = Event.objects.create(
        season=season, name="Regional", event_type="regional", date=date(2026, 10, 10)
    )
    enrollment = registration.event_enrollments.create(event=event)
    contact = registration.contacts.create(role="captain", name="Captain", email="old@example.com")
    prefix = "admin:registration_teamregistration"
    url = reverse(f"{prefix}_change", args=[registration.pk])

    response = admin_client.post(
        url,
        {
            "region": "at_large",
            "school": other.pk,
            "school_name": other.name,
            "status": "rejected",
            "rejection_reason": "Forged rejection",
            "approved_by": admin_user.pk,
            "contacts-TOTAL_FORMS": 1,
            "contacts-INITIAL_FORMS": 1,
            "contacts-0-id": contact.pk,
            "contacts-0-role": contact.role,
            "contacts-0-name": contact.name,
            "contacts-0-email": "corrected@example.com",
            "event_enrollments-TOTAL_FORMS": 1,
            "event_enrollments-INITIAL_FORMS": 1,
            "event_enrollments-0-id": enrollment.pk,
            "event_enrollments-0-event": corrected_event.pk,
        },
    )

    assert response.status_code == 302
    assert admin_client.post(reverse(f"{prefix}_add"), {"school_name": other.name}).status_code == 403
    assert admin_client.post(reverse(f"{prefix}_delete", args=[registration.pk]), {"post": "yes"}).status_code == 403
    admin_client.post(
        reverse(f"{prefix}_changelist"),
        {"action": "delete_selected", "_selected_action": registration.pk, "post": "yes"},
    )
    registration.refresh_from_db()
    assert (registration.school, registration.school_name, registration.region) == (school, school.name, "at_large")
    assert (registration.status, registration.rejection_reason, registration.approved_by_id) == ("approved", "", None)
    enrollment.refresh_from_db()
    contact.refresh_from_db()
    assert enrollment.event_id == corrected_event.pk
    assert contact.email == "corrected@example.com"
