"""Gold can correct contact details without changing a locked event roster."""

from datetime import date

import pytest
from django.urls import reverse
from playwright.sync_api import expect
from registration.models import Event, Season
from registration.services import set_team_school

from core.tests.roles import role_user
from team.models import Team

from .conftest import create_session_context

pytestmark = [pytest.mark.browser, pytest.mark.django_db(transaction=True)]


def test_gold_can_correct_a_contact_but_not_replace_the_started_events_school(live_server, pw_browser):
    operator = role_user("gold_team")
    season = Season.objects.create(name="Example season", year=2026, is_active=True)
    event = Event.objects.create(
        season=season, name="Example event", event_type="invitational", date=date(2026, 1, 10), is_active=True
    )
    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    info = set_team_school(
        team, "Example School", contact_email="coach@example.edu", secondary_email="alternate@example.edu"
    ).info
    other = Team.objects.create(team_number=2, team_name="Team 02")
    set_team_school(other, "Second School", contact_email="second@example.edu")
    event.team_assignments.filter(team=team).update(needs_score_review=True)
    event.roster_state = Event.RosterState.FROZEN
    event.save(update_fields=["roster_state"])
    context = create_session_context(pw_browser, live_server, operator)
    page = context.new_page()
    origin = live_server.url
    school_id = info.school_id
    try:
        page.goto(origin + reverse("scoring:email_scorecards"))
        page.get_by_role("link", name="Verify school").click()
        expect(page).to_have_url(origin + reverse("registration_event_detail", args=[event.pk]))
        expect(page.get_by_text("Team numbers are locked for this event.", exact=False)).to_be_visible()
        expect(page.get_by_role("button", name="Unassign")).to_have_count(0)
        warning = "Verify school"
        flagged = page.get_by_role("row").filter(has_text="Example School")
        unflagged = page.get_by_role("row").filter(has_text="Second School")
        expect(flagged.get_by_text(warning, exact=True)).to_be_visible()
        expect(unflagged).to_be_visible()
        expect(unflagged.get_by_text(warning, exact=True)).to_have_count(0)
        verify = page.get_by_role("button", name="I verified all flagged schools")
        verify.click()
        expect(verify).to_have_count(0)
        expect(flagged).to_be_visible()
        assert not event.team_assignments.get(team=team).needs_score_review
        page.goto(origin + reverse("school_info"))
        expect(page.get_by_text("Add school", exact=True)).to_have_count(0)
        expect(page.get_by_text("Clear All", exact=True)).to_have_count(0)
        page.get_by_role("link", name=f"Team {info.team.team_number}", exact=True).click()
        expect(page.get_by_role("textbox", name="School Name:", exact=True)).not_to_be_editable()
        expect(page.get_by_text("Remove", exact=True)).to_have_count(0)
        page.get_by_role("textbox", name="Contact Email:", exact=True).fill("corrected@example.edu")
        page.get_by_role("button", name="Save School Information").click()
        expect(page.get_by_text("corrected@example.edu", exact=True)).to_be_visible()
        info.refresh_from_db()
        assert info.school_id == school_id
        assert info.contact_email == "corrected@example.edu"
    finally:
        context.close()
