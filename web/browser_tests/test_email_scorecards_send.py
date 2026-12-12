"""Scorecard delivery progress, history, and address repair in the browser."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Dialog, expect
from registration.models import Event, School, Season
from registration.services import set_team_school
from registration.tests.shown import legacy_bulk_receipt
from scoring.models import ScorecardAttempt, ScorecardDispatch, ScoringTemplate, ServiceScore

from core.models import AuditLog, CompetitionConfig
from core.tests.roles import role_user
from team.models import SchoolInfo, Team

from .conftest import create_session_context

pytestmark = [pytest.mark.browser, pytest.mark.django_db(transaction=True)]


def _accept_dialog(dialog: Dialog) -> None:
    dialog.accept()


def _team_row(page, info):
    return page.locator(f"tr#team-{info.team.team_number}-school-{info.school_id}")


def _recipient(row, address):
    return row.get_by_role("group", name=address, exact=True)


def _tab_to(page, control):
    for _ in range(80):
        if control.evaluate("element => element === document.activeElement"):
            return
        page.keyboard.press("Tab")
    expect(control).to_be_focused()


@pytest.fixture
def delivery_page(live_server, pw_browser):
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
    page.on("dialog", _accept_dialog)
    try:
        yield page, live_server.url, event, info
    finally:
        context.close()


def test_delivery_progress_after_reload_and_resend_only_the_selected_address(delivery_page):
    page, origin, event, info = delivery_page
    page.goto(origin + reverse("scoring:email_scorecards"))
    page.get_by_text("Add an advisory message", exact=True).click()
    page.get_by_label("Advisory message").fill("Review the scoring notes.")
    page.get_by_role("button", name="Send Scorecards", exact=True).click()
    expect(page).to_have_url(origin + reverse("scoring:event_scorecard_delivery", args=[event.pk]))
    page.reload()
    expect(page.get_by_text("Scorecard delivery in progress", exact=False)).to_be_visible()
    row = _team_row(page, info)
    contact = _recipient(row, info.contact_email)
    expect(row.get_by_text("Add a delivery address", exact=True)).to_have_count(0)
    page.get_by_text("Add an advisory message", exact=True).click()
    advisory = page.get_by_label("Advisory message")
    advisory.fill("Draft for a future capture.")
    expect(page.locator("#scorecard-delivery-status").get_by_role("alert")).to_have_count(0)
    original = ScorecardAttempt.objects.get(address=info.contact_email)
    assert "Review the scoring notes." in original.payload.text_body
    history = contact.get_by_label(f"Submission history for {info.contact_email}", exact=True)
    history.press("Enter")

    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.ACCEPTED, finished_at=timezone.now())
    expect(contact.get_by_text("Accepted by mail relay", exact=True)).to_be_visible()
    accepted = history.locator("..").get_by_text(f"Accepted by mail relay for {info.contact_email}", exact=False)
    expect(accepted).to_be_visible()
    expect(page.locator("#scorecard-delivery-status[hx-trigger]")).to_have_count(0)
    expect(advisory).to_have_value("Draft for a future capture.")
    row.get_by_text("Add a delivery address", exact=True).click()
    row.get_by_label("New delivery address").fill("draft@example.edu")
    row.get_by_role("button", name="Add Address", exact=True).click()
    expect(page.get_by_text("Scorecard delivery addresses updated.", exact=True)).to_be_visible()
    addresses = row.get_by_role("cell")
    for address in (info.contact_email, info.secondary_email, "draft@example.edu"):
        expect(_recipient(addresses, address).get_by_text(address, exact=True)).to_be_visible()
    ServiceScore.objects.filter(team=info.team).update(service_points=Decimal("500"))
    contact.get_by_role("button", name=f"Resend Captured Scorecard to {info.contact_email}", exact=True).click()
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
    contact.get_by_role("button", name=f"Send Current Scorecard to {info.contact_email}", exact=True).click()
    expect(page.get_by_text("Queued the current scorecard for delivery.", exact=True)).to_be_visible()
    corrected = ScorecardAttempt.objects.get(address=info.contact_email, status=ScorecardAttempt.Status.QUEUED)
    assert corrected.payload.fingerprint != original.payload.fingerprint
    assert "Corrected scores." in corrected.payload.text_body
    assert "Review the scoring notes." in original.payload.text_body
    assert ScorecardAttempt.objects.filter(address=info.secondary_email).count() == 1

    reason = "The SMTP relay did not confirm whether it accepted the message."
    ScorecardAttempt.objects.filter(pk=corrected.pk).update(
        status=ScorecardAttempt.Status.UNKNOWN, detail=reason, finished_at=timezone.now()
    )
    expect(contact.get_by_text("Needs reconciliation", exact=True)).to_be_visible()
    expect(contact.get_by_text(reason, exact=True)).to_be_visible()
    contact.get_by_role("button", name="Record Accepted", exact=True).click()
    expect(contact.get_by_text("Confirmed accepted", exact=True)).to_be_visible()
    expect(contact.get_by_text(reason, exact=True)).to_have_count(0)
    audit_detail = history.locator("..").get_by_text(reason, exact=False)
    expect(audit_detail).to_be_hidden()
    history.press("Enter")
    expect(audit_detail).to_be_visible()
    expect(audit_detail).to_contain_text("Confirmed accepted by")


def test_first_individual_delivery_while_stopped_captures_the_advisory_for_the_selected_address(delivery_page):
    page, origin, event, info = delivery_page
    # The persisted Stop state leaves the event open and the roster frozen.
    config = CompetitionConfig.get_config()
    CompetitionConfig.objects.filter(pk=config.pk).update(applications_enabled=False, started_this_window=False)
    event_path = reverse("scoring:event_scorecard_delivery", args=[event.pk])
    page.goto(origin + reverse("scoring:email_scorecard", args=[info.team.team_number]))
    expect(page).to_have_url(f"{origin}{event_path}#team-1-school-{info.school_id}")
    row = _team_row(page, info)
    expect(row.get_by_role("rowheader")).to_contain_text(info.school_name)
    page.get_by_text("Add an advisory message", exact=True).click()
    page.get_by_label("Advisory message").fill("Please review the score breakdown.")
    _recipient(row, info.contact_email).get_by_role("button", name=f"Send to {info.contact_email}", exact=True).click()
    expect(page.get_by_text("Queued scorecard delivery.", exact=True)).to_be_visible()
    attempt = ScorecardAttempt.objects.get()
    assert attempt.address == info.contact_email
    assert "Please review the score breakdown." in attempt.payload.text_body


def test_auth_pause_poll_keeps_gold_advisory_draft(delivery_page):
    page, origin, event, _info = delivery_page
    page.goto(origin + reverse("scoring:event_scorecard_delivery", args=[event.pk]))
    page.get_by_role("button", name="Send Scorecards", exact=True).click()
    summary = page.get_by_text("Add an advisory message", exact=True)
    summary.click()
    advisory = page.get_by_label("Advisory message")
    advisory.fill("Include the corrected scoring window.")
    page.get_by_role("heading", name="Distribution Status").click()
    with transaction.atomic():
        ScorecardDispatch.objects.filter(event=event).update(paused_at=timezone.now(), revision=1)
        ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.PAUSED)
    expect(page.get_by_role("button", name="Resume Delivery")).to_be_visible()
    expect(advisory).to_have_value("Include the corrected scoring window.")


def test_closed_event_poll_offers_cancel_and_resume_for_already_queued_mail(delivery_page):
    page, origin, event, info = delivery_page
    event_url = origin + reverse("scoring:event_scorecard_delivery", args=[event.pk])
    page.goto(event_url)
    page.get_by_role("button", name="Send Scorecards", exact=True).click()
    expect(page.get_by_text("Scorecard delivery in progress", exact=False)).to_be_visible()
    expect(page.get_by_role("button", name="Resume Delivery")).to_have_count(0)

    reason = "SMTP authentication was refused."
    with transaction.atomic():
        Event.objects.filter(pk=event.pk).update(is_active=False, is_finalized=True)
        ScorecardDispatch.objects.filter(event=event).update(paused_at=timezone.now(), revision=1)
        ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.PAUSED, detail=reason)

    expect(page.get_by_text("Event closed", exact=True)).to_be_visible()
    expect(page.locator("#scorecard-delivery-status").get_by_role("alert")).to_contain_text(
        "Scorecard delivery is paused."
    )
    expect(page.get_by_role("button", name="Resume Delivery")).to_be_visible()
    expect(page.locator("#scorecard-delivery-status[hx-trigger]")).to_have_count(0)
    row = _team_row(page, info)
    contact = _recipient(row, info.contact_email)
    expect(contact.get_by_text("Mail paused", exact=True)).to_be_visible()
    expect(contact.get_by_text(reason, exact=True)).to_be_visible()
    expect(row.get_by_role("button", name="Add Address")).to_have_count(0)
    expect(contact.get_by_role("button", name=f"Send Current Scorecard to {info.contact_email}")).to_have_count(0)
    cancel = contact.get_by_role("button", name=f"Cancel Paused Delivery to {info.contact_email}", exact=True)
    cancel.click()
    expect(page.get_by_text("Paused delivery canceled.", exact=False)).to_be_visible()
    expect(contact.get_by_text("Canceled while paused", exact=True)).to_be_visible()
    expect(contact.get_by_text(reason, exact=True)).to_have_count(0)
    expect(cancel).to_have_count(0)
    expect(page).to_have_url(f"{event_url}#team-1-school-{info.school_id}")
    page.get_by_role("button", name="Resume Delivery").click()
    expect(page.get_by_text("Resumed scorecard delivery for 1 team(s).", exact=True)).to_be_visible()
    assert ScorecardAttempt.objects.get(address=info.contact_email).status == ScorecardAttempt.Status.CANCELED
    assert ScorecardAttempt.objects.get(address=info.secondary_email).status == ScorecardAttempt.Status.QUEUED


def test_current_attempt_and_earlier_receipt_are_both_visible_at_the_address(delivery_page):
    page, origin, event, info = delivery_page
    Event.objects.filter(pk=event.pk).update(roster_state=Event.RosterState.LEGACY)
    card = ScorecardDispatch.objects.create(event=event, legacy=True).deliveries.create(
        team=info.team, school=info.school, team_number=info.team.team_number, school_name=info.school_name
    )
    earlier = card.recipients.create(address=info.contact_email, address_key=info.contact_email)
    AuditLog.objects.create(
        action="legacy_scorecard_delivered",
        target_entity="scorecard_recipient",
        target_id=earlier.pk,
        admin_user="test-gold",
        details={"event": event.pk, "source_sha256": "a" * 64, "message_sha256": "b" * 64},
    )
    ScoringTemplate.objects.update(inject_max=Decimal("1000"))
    ServiceScore.objects.filter(team=info.team).update(service_points=Decimal("625"))

    event_url = origin + reverse("scoring:event_scorecard_delivery", args=[event.pk])
    page.goto(event_url)
    row = _team_row(page, info)
    current_scorecard = row.get_by_role("link", name="View scorecard for Team 01", exact=True)
    expect(current_scorecard).to_be_visible()
    current_scorecard.click()
    expect(page.get_by_text("625 (you)", exact=False)).to_be_visible()
    page.get_by_role("link", name="Email Scorecard", exact=True).click()
    expect(page).to_have_url(f"{event_url}#team-1-school-{info.school_id}")
    contact = _recipient(row, info.contact_email)
    history = contact.get_by_label(f"Submission history for {info.contact_email}", exact=True)
    expect(contact.get_by_text("Delivered (earlier mail)", exact=True)).to_be_visible()
    expect(history).to_have_count(0)
    expect(page.get_by_role("button", name="Send Scorecards", exact=True)).to_be_visible()
    expect(_recipient(row, info.secondary_email).get_by_text("No delivery record", exact=True)).to_be_visible()
    expect(contact.get_by_role("button", name=f"Resend Captured Scorecard to {info.contact_email}")).to_have_count(0)
    send = contact.get_by_role("button", name=f"Send Current Scorecard to {info.contact_email}", exact=True)
    questions: list[str] = []

    def confirm(dialog: Dialog) -> None:
        questions.append(dialog.message)
        dialog.accept()

    page.remove_listener("dialog", _accept_dialog)
    page.once("dialog", confirm)
    send.click()
    (question,) = questions
    assert "Team 01" in question
    assert info.school_name in question
    assert info.contact_email in question
    assert info.secondary_email not in question
    expect(page.get_by_text("Queued the current scorecard for delivery.", exact=True)).to_be_visible()
    attempt = ScorecardAttempt.objects.get()
    assert (attempt.address, attempt.recipient_id) == (info.contact_email, earlier.pk)
    assert "Total Score: 625.00" in attempt.payload.text_body
    expect(contact.get_by_text("Queued", exact=True)).to_be_visible()
    earlier_badge = contact.get_by_text("Delivered (earlier mail)", exact=True)
    expect(earlier_badge).to_be_visible()
    history_contents = history.locator("..")
    expect(history_contents.get_by_text("Delivered (earlier mail)", exact=True)).to_have_count(0)
    history.press("Enter")

    ScorecardAttempt.objects.filter(pk=attempt.pk).update(
        status=ScorecardAttempt.Status.ACCEPTED, finished_at=timezone.now()
    )
    accepted = history_contents.get_by_text(f"Accepted by mail relay for {info.contact_email}", exact=False)
    expect(accepted).to_be_visible()
    expect(earlier_badge).to_be_visible()


def test_earlier_receipt_and_latest_failure_are_visible_even_for_a_shared_mailbox(delivery_page):
    page, origin, event, info = delivery_page
    page.goto(origin + reverse("scoring:event_scorecard_delivery", args=[event.pk]))
    page.get_by_role("button", name="Send Scorecards", exact=True).click()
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
    contact = _recipient(_team_row(page, info), info.contact_email)
    history = contact.get_by_label(f"Submission history for {info.contact_email}", exact=True)
    earlier_badge = contact.get_by_text("Delivered (earlier mail)", exact=True)
    expect(contact.get_by_text("Not accepted by mail relay", exact=True)).to_be_visible()
    expect(contact.get_by_text(reason, exact=True)).to_be_visible()
    expect(earlier_badge).to_be_visible()
    audit_detail = history.locator("..").get_by_text(f"requested by {attempt.requested_by}", exact=False)
    expect(audit_detail).to_be_hidden()
    history.press("Enter")
    expect(audit_detail).to_be_visible()
    expect(audit_detail).to_contain_text(reason)

    # An older spelling can share the address status without owning the latest attempt.
    alias = info.contact_email.replace("@example.edu", "@EXAMPLE.EDU")
    attempt.recipient = recipient.delivery.recipients.create(address=alias, address_key=alias, enabled=False)
    attempt.address = alias
    attempt.save(update_fields=["recipient", "address"])
    Event.objects.filter(pk=event.pk).update(roster_state=Event.RosterState.LEGACY)

    page.reload()
    expect(contact.get_by_text("Not accepted by mail relay", exact=True)).to_be_visible()
    expect(contact.get_by_text(reason, exact=True)).to_be_visible()
    expect(earlier_badge).to_be_visible()
    expect(contact.get_by_text(f"Attempt addressed to {alias}", exact=False)).to_be_visible()
    expect(audit_detail).to_be_hidden()
    history.press("Enter")
    expect(audit_detail).to_be_visible()
    expect(audit_detail).to_contain_text(alias)
    expect(audit_detail).to_contain_text(reason)
    expect(audit_detail).to_contain_text("Finished")


@pytest.mark.parametrize("viewport_width", [390, 1280], ids=["mobile", "desktop"])
def test_compact_delivery_rows_keep_history_and_actions_with_their_addresses(delivery_page, viewport_width):
    page, origin, event, info = delivery_page
    address = "long-coach-contact-" + "a" * 43 + "@example.invalid"
    SchoolInfo.objects.filter(pk=info.pk).update(contact_email=address)
    other_team = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    other_school = School.for_name("Other Example School")
    other_info = SchoolInfo.objects.create(team=other_team, school=other_school, contact_email="")
    event.team_assignments.create(team=other_team, school=other_school)

    page.set_viewport_size({"width": viewport_width, "height": 850})
    event_url = origin + reverse("scoring:event_scorecard_delivery", args=[event.pk])
    row = _team_row(page, info)
    addresses = row.get_by_role("cell")
    contact = _recipient(addresses, address)
    page.goto(event_url)
    contact.get_by_role("button", name=f"Send to {address}", exact=True).click()
    expect(page.get_by_text("Queued scorecard delivery.", exact=True)).to_be_visible()
    requested_at = datetime(2026, 1, 10, 12, tzinfo=UTC)
    ScorecardAttempt.objects.filter(address=address).update(
        status=ScorecardAttempt.Status.ACCEPTED, requested_at=requested_at, finished_at=requested_at.replace(minute=3)
    )
    page.goto(event_url)

    table = page.get_by_role("table").filter(has=row)
    expect(table.get_by_role("columnheader")).to_have_text(["Team and school", "Delivery addresses"])
    expect(table.get_by_role("row")).to_have_count(3)
    expect(row).to_have_attribute("tabindex", "-1")
    heading = row.get_by_role("rowheader")
    expect(heading).to_have_attribute("scope", "row")
    expect(heading.get_by_role("link", name="Team 01", exact=True)).to_be_visible()
    expect(heading.get_by_text(info.school_name, exact=True)).to_be_visible()
    expect(addresses).to_have_count(1)
    saved_address = contact.get_by_text(address, exact=True)
    expect(saved_address).to_be_visible()
    expect(contact.get_by_text("Accepted by mail relay", exact=True)).to_be_visible()

    alternate = _recipient(addresses, info.secondary_email)
    expect(alternate.get_by_text(info.secondary_email, exact=True)).to_be_visible()
    expect(alternate.get_by_text("No attempt recorded", exact=True)).to_be_visible()
    expect(alternate.locator("time")).to_have_count(0)
    alternate_send = alternate.get_by_role(
        "button", name=f"Send Captured Scorecard to {info.secondary_email}", exact=True
    )
    expect(alternate_send).to_be_visible()
    expect(alternate.get_by_label(f"Submission history for {address}", exact=True)).to_have_count(0)
    expect(alternate.get_by_role("button", name=f"Resend Captured Scorecard to {address}", exact=True)).to_have_count(0)
    empty_school = _team_row(page, other_info)
    expect(empty_school.get_by_text("No contact addresses.", exact=True)).to_be_visible()
    expect(empty_school.get_by_text("Add a delivery address", exact=True)).to_be_visible()
    expect(empty_school.get_by_label(f"Submission history for {address}", exact=True)).to_have_count(0)

    first, second = contact.bounding_box(), alternate.bounding_box()
    assert first is not None and second is not None
    if viewport_width == 1280:
        left, right = sorted((first, second), key=lambda box: box["x"])
        assert left["x"] + left["width"] <= right["x"]
        assert left["y"] == pytest.approx(right["y"], abs=1)
    else:
        header = heading.bounding_box()
        assert header is not None and header["y"] + header["height"] <= first["y"]
        upper, lower = sorted((first, second), key=lambda box: box["y"])
        assert upper["y"] + upper["height"] <= lower["y"]
        assert upper["x"] == pytest.approx(lower["x"], abs=1)
    for recipient in (contact, alternate):
        assert recipient.evaluate("(element) => element.scrollWidth <= element.clientWidth")

    assert page.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")
    last_attempt = contact.locator("time")
    expect(last_attempt).to_be_visible()
    expect(contact.get_by_text("Latest request:", exact=False)).to_be_visible()
    timestamp = last_attempt.get_attribute("datetime")
    assert timestamp is not None
    assert datetime.fromisoformat(timestamp) == requested_at
    editor = contact.get_by_label(f"Edit address {address}", exact=True)
    _tab_to(page, editor)
    expect(editor).to_be_in_viewport()
    page.keyboard.press("Enter")
    page.keyboard.press("Tab")
    draft_address = "unsaved@example.invalid"
    address_field = contact.get_by_role("textbox", name=f"New address for {address}:", exact=True)
    expect(address_field).to_be_focused()
    expect(address_field).to_be_in_viewport()
    address_field.fill(draft_address)
    expect(saved_address).to_be_visible()

    history = contact.get_by_label(f"Submission history for {address}", exact=True)
    _tab_to(page, history)
    expect(history).to_be_in_viewport()
    audit_detail = history.locator("..").get_by_text(f"Accepted by mail relay for {address}", exact=False)
    expect(audit_detail).to_be_hidden()
    page.keyboard.press("Enter")
    expect(audit_detail).to_be_visible()
    expect(audit_detail).to_contain_text("Finished")
    expect(history.locator("..").locator("time")).to_have_count(0)
    resend = contact.get_by_role("button", name=f"Resend Captured Scorecard to {address}", exact=True)
    _tab_to(page, resend)
    expect(resend).to_be_in_viewport()
    questions: list[str] = []

    def dismiss_resend(dialog: Dialog) -> None:
        questions.append(dialog.message)
        dialog.dismiss()

    page.remove_listener("dialog", _accept_dialog)
    page.on("dialog", dismiss_resend)
    page.keyboard.press("Enter")
    assert len(questions) == 1
    assert address in questions[0]
    assert draft_address not in questions[0]
    assert list(ScorecardAttempt.objects.values_list("address", flat=True)) == [address]
    assert page.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")

    page.remove_listener("dialog", dismiss_resend)
    page.on("dialog", _accept_dialog)
    alternate_send.click()
    expect(page.get_by_text("Queued scorecard delivery.", exact=True)).to_be_visible()
    captured = ScorecardAttempt.objects.get(address=address, status=ScorecardAttempt.Status.ACCEPTED)
    queued = ScorecardAttempt.objects.get(status=ScorecardAttempt.Status.QUEUED)
    assert (queued.address, queued.payload_id) == (info.secondary_email, captured.payload_id)
    assert ScorecardAttempt.objects.count() == 2


@pytest.mark.parametrize("viewport_width", [390, 1280], ids=["mobile", "desktop"])
def test_conflicting_address_editor_repairs_only_the_selected_address(delivery_page, viewport_width):
    page, origin, event, info = delivery_page
    registered_address = info.contact_email
    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    SchoolInfo.objects.create(
        team=other, school=School.for_name("Other Example School"), contact_email=registered_address.upper()
    )
    page.set_viewport_size({"width": viewport_width, "height": 850})
    event_url = origin + reverse("scoring:event_scorecard_delivery", args=[event.pk])
    page.goto(event_url)
    row = _team_row(page, info)
    contact = _recipient(row, registered_address)
    repair = contact.get_by_label(f"Edit conflicting address {registered_address}", exact=True)
    address = contact.get_by_role("textbox", name=f"New address for {registered_address}:", exact=True)
    expect(address).to_be_hidden()
    repair.press("Enter")
    page.keyboard.press("Tab")
    expect(page).to_have_url(event_url)
    expect(address).to_be_focused()
    expect(address).to_have_value(registered_address)
    address.fill(info.secondary_email)
    contact.get_by_role("button", name="Save Address", exact=True).click()
    expect(page).to_have_url(f"{event_url}#team-1-school-{info.school_id}")
    expect(row.get_by_text("That address is already on this scorecard.", exact=True)).to_be_in_viewport()
    expect(page.get_by_text("Reopen the team from Scorecard Delivery", exact=False)).to_have_count(0)
    repair.click()
    expect(address).to_have_value(registered_address)
    address.fill("corrected@example.edu")
    contact.get_by_role("button", name="Save Address", exact=True).click()
    expect(page).to_have_url(f"{event_url}#team-1-school-{info.school_id}")
    expect(page.get_by_text("Scorecard delivery addresses updated.", exact=True)).to_be_visible()
    expect(_recipient(row, "corrected@example.edu")).to_be_visible()
    expect(_recipient(row, info.secondary_email)).to_be_visible()
    expect(repair).to_have_count(0)
    assert not ScorecardAttempt.objects.exists()
    info.refresh_from_db()
    assert info.contact_email == registered_address


def test_closing_the_keyboard_editor_refreshes_the_reviewed_submission(delivery_page):
    page, origin, event, info = delivery_page
    team = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    school = School.for_name("Other Example School")
    other_address = "other@example.edu"
    other_info = SchoolInfo.objects.create(team=team, school=school, contact_email=other_address)
    event.team_assignments.create(team=team, school=school)
    team_url = reverse("scoring:event_team_scorecard_delivery", args=[event.pk, 1, info.school_id])
    page.goto(origin + team_url)
    page.get_by_role("button", name=f"Send to {info.contact_email}", exact=True).click()
    event_url = origin + reverse("scoring:event_scorecard_delivery", args=[event.pk])
    page.set_viewport_size({"width": 390, "height": 850})
    page.goto(event_url)
    other_row = _team_row(page, other_info)
    editor = other_row.get_by_text("Add a delivery address", exact=True)
    editor.press("Enter")
    draft = other_row.get_by_label("New delivery address:", exact=True)
    draft.fill("draft@example.edu")
    attempt = ScorecardAttempt.objects.get()
    attempt.status = ScorecardAttempt.Status.UNKNOWN
    attempt.started_at = timezone.now()
    attempt.detail = "Relay acknowledgement unavailable"
    attempt.save(update_fields=["status", "started_at", "detail"])
    editor.press("Enter")
    contact = _recipient(_team_row(page, info), info.contact_email)
    expect(contact.get_by_text("Needs reconciliation", exact=True)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth === document.documentElement.clientWidth")
    expect(draft).to_have_value("draft@example.edu")
    expect(contact).to_contain_text("SMTP started")
    expect(contact).to_contain_text(attempt.detail)
    contact.get_by_role("button", name="Record Accepted", exact=True).click()
    expect(page).to_have_url(f"{event_url}#team-1-school-{info.school_id}")
    expect(contact.get_by_text("Confirmed accepted", exact=True)).to_be_visible()
    assert ScorecardAttempt.objects.count() == 1


@pytest.mark.parametrize("legacy", [False, True], ids=["frozen", "legacy"])
@pytest.mark.parametrize("load_utils", [False, True], ids=["without-utils", "with-utils"])
def test_one_click_queues_only_the_selected_scope_and_respects_roster_changes(delivery_page, legacy, load_utils):
    page, origin, event, info = delivery_page
    if legacy:
        Event.objects.filter(pk=event.pk).update(roster_state=Event.RosterState.LEGACY)
        legacy_bulk_receipt(event, 2, 0, "old-receipt")
    if not load_utils:
        page.route("**/utils.js*", lambda route: route.abort())

    questions: list[str] = []

    def record_dialog(dialog: Dialog) -> None:
        questions.append(dialog.message)
        dialog.accept()

    page.remove_listener("dialog", _accept_dialog)
    page.on("dialog", record_dialog)
    event_url = origin + reverse("scoring:event_scorecard_delivery", args=[event.pk])
    page.goto(event_url)
    team_queue = _team_row(page, info).get_by_role("button", name="Send Team Scorecard", exact=True)
    event_queue = page.get_by_role("button", name="Send Scorecards", exact=True)

    other = Team.objects.create(team_number=2, team_name="Team 02", is_active=True)
    school = School.for_name("Other Example School")
    other_info = SchoolInfo.objects.create(team=other, school=school, contact_email="other@example.edu")
    event.team_assignments.create(team=other, school=school)
    ServiceScore.objects.create(team=other, service_points=Decimal("510"))
    event_queue.click()
    expect(page.get_by_text("This event or its deliveries changed. Reload the page and try again.")).to_be_visible()
    assert not ScorecardAttempt.objects.exists()
    expect(_team_row(page, other_info).get_by_role("button", name="Send Team Scorecard", exact=True)).to_be_visible()

    page.get_by_text("Add an advisory message", exact=True).click()
    advisory = page.get_by_label("Advisory message")
    advisory.fill("School queue advisory.")
    advisory.press("End")
    advisory.press("Enter")
    expect(advisory).to_have_value("School queue advisory.\n")
    assert not ScorecardAttempt.objects.exists()
    message = "School queue advisory.\nPlease review the scores."
    advisory.fill(message)

    team_queue.click()
    expect(page).to_have_url(f"{event_url}#team-1-school-{info.school_id}")
    expect(page.get_by_text("Queued scorecard delivery for 1 team(s).", exact=True)).to_be_visible()
    attempts = list(ScorecardAttempt.objects.select_related("payload").order_by("address"))
    assert [attempt.address for attempt in attempts] == sorted([info.contact_email, info.secondary_email])
    assert all(message in attempt.payload.text_body.replace("\r\n", "\n") for attempt in attempts)

    ScorecardAttempt.objects.update(status=ScorecardAttempt.Status.ACCEPTED, finished_at=timezone.now())
    page.reload()
    expect(team_queue).to_have_count(0)
    event_queue.click()
    expect(page).to_have_url(event_url)
    expect(page.get_by_text("Queued scorecard delivery for 1 team(s).", exact=True)).to_be_visible()
    assert sorted(ScorecardAttempt.objects.values_list("address", flat=True)) == sorted(
        [info.contact_email, info.secondary_email, other_info.contact_email]
    )
    expect(event_queue).to_have_count(0)
    assert not questions
