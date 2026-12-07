"""Scorecard delivery survives reload and updates status without replacing address drafts."""

import pytest
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect
from registration.models import EventTeamAssignment
from scoring.models import ScorecardAttempt

from core.tests.roles import role_user
from team.models import SchoolInfo

from .conftest import create_session_context
from .table_data import seed_table_data

pytestmark = [pytest.mark.browser, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def delivery_page(live_server, pw_browser):
    operator = role_user("gold_team")
    data = seed_table_data(operator)
    event, team = data["packet"].event, data["team"]
    info = SchoolInfo.objects.get(team=team)
    info.secondary_email = "alternate@example.edu"
    info.save(update_fields=["secondary_email"])
    EventTeamAssignment.objects.get_or_create(event=event, team=team, defaults={"school": info.school})
    context = create_session_context(pw_browser, live_server, operator)
    page = context.new_page()
    page.on("dialog", lambda dialog: dialog.accept())
    try:
        yield page, live_server.url, event, info
    finally:
        context.close()


def test_delivery_progress_after_reload_and_resend_only_the_selected_address(delivery_page):
    page, origin, event, info = delivery_page
    page.goto(origin + reverse("scoring:email_scorecards"))
    page.get_by_label("Advisory message").fill("Review the scoring notes.")
    page.get_by_role("button", name="Send Unsent Scorecards").click()
    expect(page).to_have_url(origin + reverse("scoring:event_scorecard_delivery", args=[event.pk]))
    page.reload()
    expect(page.get_by_text("Scorecard delivery in progress", exact=False)).to_be_visible()
    team_url = origin + reverse(
        "scoring:event_team_scorecard_delivery", args=[event.pk, info.team.team_number, info.school_id]
    )
    page.get_by_role("link", name="Manage Team 01").click()
    expect(page).to_have_url(team_url)
    draft = page.get_by_label("New delivery address")
    draft.fill("draft@example.edu")
    status = page.locator("#scorecard-delivery-status")
    expect(status).to_have_attribute("hx-trigger", "load delay:2s")
    original = ScorecardAttempt.objects.get(address=info.contact_email)
    assert "Review the scoring notes." in original.payload.text_body

    # Complete the pre-seeded jobs in the ledger; the browser sees exactly what a worker update would show.
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.ACCEPTED, finished_at=timezone.now())
    target = page.get_by_role("row").filter(has_text=info.contact_email)
    expect(target.get_by_role("cell").nth(1)).to_contain_text("Accepted by mail relay")
    expect(page.locator("#scorecard-delivery-status[hx-trigger]")).to_have_count(0)
    expect(draft).to_have_value("draft@example.edu")
    target.get_by_role("button", name=f"Resend to {info.contact_email}").click()
    expect(page.get_by_text("Queued scorecard delivery.", exact=True)).to_be_visible()
    resend = ScorecardAttempt.objects.get(address=info.contact_email, status=ScorecardAttempt.Status.QUEUED)
    assert resend.payload_id == original.payload_id
    assert ScorecardAttempt.objects.filter(address=info.secondary_email).count() == 1
    assert not ScorecardAttempt.objects.filter(address="draft@example.edu").exists()
