"""Gold can add schools to an open roster and correct contacts on a locked roster."""

from datetime import date

import pytest
from django.urls import reverse
from playwright.sync_api import expect
from registration.models import Event, Season
from registration.services import set_team_school
from scoring.models import ServiceScore

from core.tests.roles import role_user
from team.models import Team

from .conftest import create_session_context

pytestmark = [pytest.mark.browser, pytest.mark.django_db(transaction=True)]


def test_gold_can_add_a_school_to_an_open_roster(live_server, pw_browser):
    season = Season.objects.create(name="Example season", year=2026, is_active=True)
    Event.objects.create(
        season=season, name="Example event", event_type="invitational", date=date(2026, 1, 10), is_active=True
    )
    Team.objects.create(team_number=1, team_name="Team 01", is_active=False)
    context = create_session_context(pw_browser, live_server, role_user("gold_team"))
    page = context.new_page()
    try:
        page.goto(live_server.url + reverse("school_info"))
        page.get_by_role("link", name="Add school", exact=True).click()
        expect(page.get_by_role("link", name="Cancel", exact=True)).to_have_attribute("href", reverse("school_info"))
        page.get_by_role("textbox", name="School Name:", exact=True).fill("Example School")
        page.get_by_role("textbox", name="Contact Email:", exact=True).fill("coach@example.edu")
        page.get_by_role("button", name="Add School", exact=True).click()
        expect(page.get_by_role("row").filter(has_text="Example School")).to_contain_text("coach@example.edu")
    finally:
        context.close()


def test_gold_can_correct_a_contact_but_not_replace_the_school_on_a_legacy_roster(live_server, pw_browser):
    operator = role_user("gold_team")
    season = Season.objects.create(name="Example season", year=2026, is_active=True)
    event = Event.objects.create(
        season=season, name="Example event", event_type="invitational", date=date(2026, 1, 10), is_active=True
    )
    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    info = set_team_school(
        team, "Example School", contact_email="coach@example.edu", secondary_email="alternate@example.edu"
    ).info
    ServiceScore.objects.create(team=team, service_points=100)
    event.roster_state = Event.RosterState.LEGACY
    event.save(update_fields=["roster_state"])
    context = create_session_context(pw_browser, live_server, operator)
    page = context.new_page()
    origin = live_server.url
    school_id = info.school_id
    try:
        page.goto(origin + reverse("scoring:email_scorecards"))
        row = page.get_by_role("row").filter(has_text="Example School")
        expect(row.get_by_role("button", name="Send", exact=True)).to_be_enabled()
        page.goto(origin + reverse("registration_event_detail", args=[event.pk]))
        expect(page.get_by_text("Team numbers are locked for this event.", exact=False)).to_be_visible()
        expect(page.get_by_role("button", name="Unassign")).to_have_count(0)
        expect(page.get_by_role("row").filter(has_text="Example School")).to_contain_text("Team 01")
        page.goto(origin + reverse("school_info"))
        expect(page.get_by_role("link", name="Add school", exact=True)).to_have_count(0)
        expect(page.get_by_role("link", name="Clear All", exact=True)).to_have_count(0)
        page.get_by_role("link", name=f"Team {info.team.team_number}", exact=True).click()
        expect(page.get_by_role("textbox", name="School Name:", exact=True)).not_to_be_editable()
        expect(page.get_by_role("link", name="Remove", exact=True)).to_have_count(0)
        page.get_by_role("textbox", name="Contact Email:", exact=True).fill("corrected@example.edu")
        page.get_by_role("button", name="Save School Information").click()
        expect(page.get_by_text("corrected@example.edu", exact=True)).to_be_visible()
        info.refresh_from_db()
        assert info.school_id == school_id
        assert info.contact_email == "corrected@example.edu"
    finally:
        context.close()
