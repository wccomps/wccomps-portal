"""Scorecard delivery progress, history, and address repair in the browser."""

from datetime import date
from decimal import Decimal

import pytest
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect
from registration.models import Event, School, Season
from registration.services import set_team_school
from scoring.models import ScorecardAttempt, ScorecardDispatch, ScoringTemplate, ServiceScore

from core.models import AuditLog, CompetitionConfig
from core.tests.roles import role_user
from team.models import SchoolInfo, Team

from .conftest import create_session_context

pytestmark = [pytest.mark.browser, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def delivery_page(live_server, pw_browser, settings):
    settings.SCORECARD_DELIVERY_ENABLED = True
    operator = role_user("gold_team")
    season = Season.objects.create(name="Example season", year=2026, is_active=True)
    event = Event.objects.create(
        season=season, name="Example event", event_type="invitational", date=date(2026, 1, 10), is_active=True
    )
    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    info = set_team_school(
        team, "Example School", contact_email="coach@example.edu", secondary_email="alternate@example.edu"
    )
    ScoringTemplate.objects.create(service_max=Decimal("1000"))
    ServiceScore.objects.create(team=team, service_points=Decimal("490"))
    event.roster_state = Event.RosterState.FROZEN
    event.save(update_fields=["roster_state"])
    config = CompetitionConfig.get_config()
    CompetitionConfig.objects.filter(pk=config.pk).update(applications_enabled=True, started_this_window=True)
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
    page.get_by_text("Add an advisory message", exact=True).click()
    page.get_by_label("Advisory message").fill("Review the scoring notes.")
    page.get_by_role("button", name="Queue Scorecards").click()
    expect(page).to_have_url(origin + reverse("scoring:event_scorecard_delivery", args=[event.pk]))
    page.reload()
    expect(page.get_by_text("Scorecard delivery in progress", exact=False)).to_be_visible()
    row = page.locator(f"#team-1-school-{info.school_id}")
    expect(row.get_by_text("Edit delivery addresses", exact=True)).to_have_count(0)
    page.get_by_text("Add an advisory message", exact=True).click()
    advisory = page.get_by_label("Advisory message")
    advisory.fill("Draft for a future capture.")
    expect(page.locator("#scorecard-delivery-status").get_by_role("alert")).to_have_count(0)
    original = ScorecardAttempt.objects.get(address=info.contact_email)
    assert "Review the scoring notes." in original.payload.text_body
    history = row.get_by_label(f"Submission history for {info.contact_email}", exact=True)
    history.press("Enter")

    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.ACCEPTED, finished_at=timezone.now())
    expect(history.locator("..").get_by_text("Accepted by mail relay", exact=False).last).to_be_visible()
    expect(page.locator("#scorecard-delivery-status[hx-trigger]")).to_have_count(0)
    expect(advisory).to_have_value("Draft for a future capture.")
    row.get_by_text("Edit delivery addresses", exact=True).click()
    row.get_by_label("New delivery address").fill("draft@example.edu")
    page.get_by_role("button", name="Add Address").click()
    expect(page.get_by_text("Scorecard delivery addresses updated.", exact=True)).to_be_visible()
    expect(page.get_by_role("row").filter(has_text="draft@example.edu")).to_be_visible()
    ServiceScore.objects.filter(team=info.team).update(service_points=Decimal("500"))
    row.get_by_label(f"Send options for {info.contact_email}", exact=True).click()
    row.get_by_role("button", name=f"Resend Captured Scorecard to {info.contact_email}").click()
    expect(page.get_by_text("Queued scorecard delivery.", exact=True)).to_be_visible()
    resend = ScorecardAttempt.objects.get(address=info.contact_email, status=ScorecardAttempt.Status.QUEUED)
    assert resend.payload_id == original.payload_id
    assert ScorecardAttempt.objects.filter(address=info.secondary_email).count() == 1
    assert not ScorecardAttempt.objects.filter(address="draft@example.edu").exists()
    page.get_by_text("Add an advisory message", exact=True).click()
    advisory.fill("Corrected scores.")

    ScorecardAttempt.objects.filter(pk=resend.pk).update(
        status=ScorecardAttempt.Status.ACCEPTED, finished_at=timezone.now()
    )
    history.press("Enter")
    expect(page.locator("#scorecard-delivery-status[hx-trigger]")).to_have_count(0)
    expect(advisory).to_have_value("Corrected scores.")
    row.get_by_label(f"Send options for {info.contact_email}", exact=True).click()
    row.get_by_role("button", name=f"Send Current Scorecard to {info.contact_email}").click()
    expect(page.get_by_text("Queued the current scorecard for delivery.", exact=True)).to_be_visible()
    corrected = ScorecardAttempt.objects.get(address=info.contact_email, status=ScorecardAttempt.Status.QUEUED)
    assert corrected.payload.fingerprint != original.payload.fingerprint
    assert "Corrected scores." in corrected.payload.text_body
    assert "Review the scoring notes." in original.payload.text_body
    assert ScorecardAttempt.objects.filter(address=info.secondary_email).count() == 1


def test_first_individual_delivery_while_stopped_captures_the_advisory_for_the_selected_address(delivery_page):
    page, origin, event, info = delivery_page
    # The persisted Stop state leaves the event open and the roster frozen.
    config = CompetitionConfig.get_config()
    CompetitionConfig.objects.filter(pk=config.pk).update(applications_enabled=False, started_this_window=False)
    event_path = reverse("scoring:event_scorecard_delivery", args=[event.pk])
    page.goto(origin + reverse("scoring:email_scorecard", args=[info.team.team_number]))
    expect(page).to_have_url(f"{origin}{event_path}#team-1-school-{info.school_id}")
    expect(page.locator(f"#team-1-school-{info.school_id}")).to_contain_text(info.school_name)
    page.get_by_text("Add an advisory message", exact=True).click()
    page.get_by_label("Advisory message").fill("Please review the score breakdown.")
    page.get_by_label(f"Send options for {info.contact_email}", exact=True).click()
    page.get_by_role("button", name=f"Send to {info.contact_email}", exact=True).click()
    expect(page.get_by_text("Queued scorecard delivery.", exact=True)).to_be_visible()
    attempt = ScorecardAttempt.objects.get()
    assert attempt.address == info.contact_email
    assert "Please review the score breakdown." in attempt.payload.text_body


def test_closed_event_poll_offers_cancel_and_resume_for_already_queued_mail(delivery_page):
    page, origin, event, info = delivery_page
    event_url = origin + reverse("scoring:event_scorecard_delivery", args=[event.pk])
    page.goto(event_url)
    page.get_by_role("button", name="Queue Scorecards").click()
    expect(page.get_by_text("Scorecard delivery in progress", exact=False)).to_be_visible()
    expect(page.get_by_role("button", name="Resume Delivery")).to_have_count(0)

    with transaction.atomic():
        Event.objects.filter(pk=event.pk).update(is_active=False, is_finalized=True)
        ScorecardDispatch.objects.filter(event=event).update(paused_at=timezone.now(), revision=1)
        ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.PAUSED)

    expect(page.get_by_text("Event closed", exact=True)).to_be_visible()
    expect(page.locator("#scorecard-delivery-status").get_by_role("alert")).to_contain_text(
        "Scorecard delivery is paused."
    )
    expect(page.get_by_role("button", name="Resume Delivery")).to_be_visible()
    expect(page.locator("#scorecard-delivery-status[hx-trigger]")).to_have_count(0)
    expect(page.get_by_role("button", name="Add Address")).to_have_count(0)
    expect(page.get_by_role("button", name=f"Send Current Scorecard to {info.contact_email}")).to_have_count(0)
    page.get_by_role("button", name=f"Cancel Paused Delivery to {info.contact_email}").click()
    expect(page.get_by_text("Paused delivery canceled.", exact=False)).to_be_visible()
    expect(page.get_by_role("button", name=f"Cancel Paused Delivery to {info.contact_email}")).to_have_count(0)
    expect(page).to_have_url(f"{event_url}#team-1-school-{info.school_id}")
    page.get_by_role("button", name="Resume Delivery").click()
    expect(page.get_by_text("Resumed scorecard delivery for 1 team(s).", exact=True)).to_be_visible()
    assert ScorecardAttempt.objects.get(address=info.contact_email).status == ScorecardAttempt.Status.CANCELED
    assert ScorecardAttempt.objects.get(address=info.secondary_email).status == ScorecardAttempt.Status.QUEUED


def test_earlier_receipt_stays_in_team_history_after_newer_attempt(delivery_page):
    page, origin, event, info = delivery_page
    page.goto(origin + reverse("scoring:event_scorecard_delivery", args=[event.pk]))
    page.get_by_role("button", name="Queue Scorecards").click()
    expect(page.get_by_text("Scorecard delivery in progress", exact=False)).to_be_visible()

    ScorecardDispatch.objects.filter(event=event).update(legacy=True)
    reason = "550 Recipient rejected"
    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.FAILED, finished_at=timezone.now(), detail=reason)
    attempt = ScorecardAttempt.objects.get(address=info.contact_email)
    recipient = attempt.recipient
    AuditLog.objects.create(
        action="legacy_scorecard_delivered",
        target_entity="scorecard_recipient",
        target_id=recipient.pk,
        admin_user="test-gold",
        details={"event": event.pk, "source_sha256": "a" * 64, "message_sha256": "b" * 64},
    )
    team_url = origin + reverse(
        "scoring:event_team_scorecard_delivery", args=[event.pk, info.team.team_number, info.school_id]
    )
    page.goto(team_url)
    expect(page).to_have_url(
        origin + reverse("scoring:event_scorecard_delivery", args=[event.pk]) + f"#team-1-school-{info.school_id}"
    )
    row = page.locator(f"#team-1-school-{info.school_id}")
    history = row.get_by_label(f"Submission history for {info.contact_email}", exact=True)
    expect(row.get_by_text("Not accepted by mail relay", exact=True).first).to_be_visible()
    expect(history.locator("..").get_by_text(reason, exact=False).last).to_be_hidden()
    history.press("Enter")
    expect(history.locator("..").get_by_text(reason, exact=False).last).to_be_visible()
    expect(history.locator("..").get_by_text("Delivered (earlier mail)", exact=True)).to_be_visible()

    # An older spelling can share the address status without owning the latest attempt.
    alias = info.contact_email.replace("@example.edu", "@EXAMPLE.EDU")
    attempt.recipient = recipient.delivery.recipients.create(address=alias, address_key=alias, enabled=False)
    attempt.address = alias
    attempt.save(update_fields=["recipient", "address"])

    page.reload()
    expect(row.get_by_text("Not accepted by mail relay", exact=True).first).to_be_visible()
    history.press("Enter")
    expect(history.locator("..").get_by_text("Delivered (earlier mail)", exact=True)).to_be_visible()
    shared = history.locator("..").get_by_text("Shared mailbox result:", exact=False)
    expect(shared).to_contain_text(alias)
    expect(shared).to_contain_text(reason)


@pytest.mark.parametrize("viewport_width", [390, 1280], ids=["mobile", "desktop"])
def test_conflicting_address_link_opens_the_right_editor_without_leaving_overview(delivery_page, viewport_width):
    page, origin, event, info = delivery_page
    registered_address = info.contact_email
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    SchoolInfo.objects.create(
        team=other, school=School.for_name("Other Example School"), contact_email=registered_address.upper()
    )
    page.set_viewport_size({"width": viewport_width, "height": 850})
    event_url = origin + reverse("scoring:event_scorecard_delivery", args=[event.pk])
    page.goto(event_url)
    row = page.get_by_role("row").filter(has=page.get_by_role("link", name="Team 01", exact=True))
    repair = row.get_by_role("link", name=f"Edit conflicting address {registered_address}", exact=True)
    address = row.get_by_role("textbox", name="Delivery address 1:", exact=True)
    expect(address).to_be_hidden()
    repair.click()
    expect(page).to_have_url(f"{event_url}#team-1-school-{info.school_id}-edit-address-1")
    expect(address).to_be_focused()
    expect(address).to_have_value(registered_address)
    expect(row.get_by_role("textbox", name="Delivery address 2:", exact=True)).to_have_value(info.secondary_email)
    address.fill(info.secondary_email)
    address.locator("xpath=ancestor::form").get_by_role("button", name="Save Address", exact=True).click()
    expect(page).to_have_url(f"{event_url}#team-1-school-{info.school_id}")
    expect(row.get_by_text("That address is already on this scorecard.", exact=True)).to_be_in_viewport()
    expect(page.get_by_text("Reopen the team from Scorecard Delivery", exact=False)).to_have_count(0)
    repair.click()
    expect(address).to_have_value(registered_address)
    address.fill("corrected@example.edu")
    address.locator("xpath=ancestor::form").get_by_role("button", name="Save Address", exact=True).click()
    expect(page).to_have_url(f"{event_url}#team-1-school-{info.school_id}")
    expect(page.get_by_text("Scorecard delivery addresses updated.", exact=True)).to_be_visible()
    expect(row.get_by_text("corrected@example.edu:", exact=False)).to_be_visible()
    expect(repair).to_have_count(0)
    assert not ScorecardAttempt.objects.exists()
    info.refresh_from_db()
    assert info.contact_email == registered_address


def test_closing_the_keyboard_editor_refreshes_the_reviewed_submission(delivery_page):
    page, origin, event, info = delivery_page
    team = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    school = School.for_name("Other Example School")
    SchoolInfo.objects.create(team=team, school=school, contact_email="other@example.edu")
    event.team_assignments.create(team=team, school=school)
    team_url = reverse("scoring:event_team_scorecard_delivery", args=[event.pk, 1, info.school_id])
    page.goto(origin + team_url)
    page.get_by_label(f"Send options for {info.contact_email}", exact=True).click()
    page.get_by_role("button", name=f"Send to {info.contact_email}", exact=True).click()
    event_url = origin + reverse("scoring:event_scorecard_delivery", args=[event.pk])
    page.goto(event_url)
    other_row = page.get_by_role("row").filter(has=page.get_by_role("link", name="Team 02", exact=True))
    editor = other_row.get_by_text("Edit delivery addresses", exact=True)
    editor.press("Enter")
    attempt = ScorecardAttempt.objects.get()
    attempt.status = ScorecardAttempt.Status.UNKNOWN
    attempt.started_at = timezone.now()
    attempt.detail = "Relay acknowledgement unavailable"
    attempt.save(update_fields=["status", "started_at", "detail"])
    editor.press("Enter")
    row = page.get_by_role("row").filter(has=page.get_by_role("link", name="Team 01", exact=True))
    expect(row.get_by_text("Needs reconciliation", exact=True)).to_be_visible()
    expect(row).to_contain_text("SMTP started")
    expect(row).to_contain_text(attempt.detail)
    row.get_by_role("button", name="Record Accepted", exact=True).click()
    expect(page).to_have_url(f"{event_url}#team-1-school-{info.school_id}")
    expect(row.get_by_text("Confirmed accepted", exact=True)).to_be_visible()
    assert ScorecardAttempt.objects.count() == 1


def test_school_queue_uses_the_event_advisory_without_queuing_the_other_school(delivery_page):
    page, origin, event, info = delivery_page
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    school = School.for_name("Other Example School")
    SchoolInfo.objects.create(team=other, school=school, contact_email="other@example.edu")
    event.team_assignments.create(team=other, school=school)
    ServiceScore.objects.create(team=other, service_points=Decimal("510"))

    event_url = origin + reverse("scoring:event_scorecard_delivery", args=[event.pk])
    page.route("**/scorecard-delivery.js*", lambda route: route.abort())
    page.goto(event_url)
    page.get_by_text("Add an advisory message", exact=True).click()
    page.get_by_label("Advisory message").fill("School queue advisory.")
    row = page.locator(f"#team-1-school-{info.school_id}")
    row.get_by_text("Queue for this school", exact=True).click()
    row.get_by_role("button", name="Queue Team Scorecard", exact=True).click()
    expect(page).to_have_url(f"{event_url}#team-1-school-{info.school_id}")
    attempts = list(ScorecardAttempt.objects.select_related("payload").order_by("address"))
    assert [attempt.address for attempt in attempts] == sorted([info.contact_email, info.secondary_email])
    assert all("School queue advisory." in attempt.payload.text_body for attempt in attempts)
