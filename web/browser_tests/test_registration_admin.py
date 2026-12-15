"""Registration admin navigation and the signed-out registration form's submission guard."""

from datetime import date

import pytest
from django.urls import reverse

from core.tests.roles import role_user

from .conftest import create_session_context, visit_and_capture_errors

pytestmark = [pytest.mark.browser, pytest.mark.django_db(transaction=True)]


def test_seasons_and_events_pages(live_server, pw_browser):
    from registration.models import Event, Season

    viewer = role_user("gold_team")
    season = Season.objects.create(name="Example Season", year=2026, is_active=True)
    event = Event.objects.create(season=season, name="Invitational", event_type="invitational", date=date(2026, 11, 7))

    context = create_session_context(pw_browser, live_server, viewer)
    try:
        page, status, errors = visit_and_capture_errors(context, f"{live_server.url}/register/seasons/")
        assert status == 200
        assert page.get_by_role("link", name="Create Season").is_visible()
        assert page.get_by_role("link", name="Edit", exact=True).is_visible()
        page.get_by_role("link", name=season.name, exact=True).click()
        page.wait_for_load_state("networkidle")
        assert page.get_by_role("link", name="Create Event").is_visible()
        assert page.get_by_role("link", name="Edit", exact=True).is_visible()

        page.get_by_role("link", name=event.name, exact=True).click()
        page.wait_for_load_state("networkidle")
        assert page.get_by_role("heading", name="Teams", exact=True).is_visible()
        assert page.get_by_text("No teams for this event").is_visible()

        page.go_back()
        page.wait_for_load_state("networkidle")
        page.get_by_role("link", name="Delete", exact=True).click()
        page.wait_for_load_state("networkidle")
        assert page.get_by_text(f'Are you sure you want to delete the event "{event.name}"?').is_visible()
        assert page.get_by_role("button", name="Delete Event").is_visible()
        page.get_by_role("link", name="Cancel", exact=True).click()
        page.wait_for_load_state("networkidle")
        assert Event.objects.filter(pk=event.pk).exists()
        assert not errors, errors
    finally:
        context.close()


def test_signed_out_registration_blocks_a_second_submit(live_server, pw_browser):
    from registration.models import Event, Season

    season = Season.objects.create(name="Example Season", year=2026, is_active=True)
    Event.objects.create(
        season=season,
        name="Invitational",
        event_type="invitational",
        date=date(2026, 11, 7),
        registration_open=True,
    )

    url = live_server.url + reverse("registration_register")
    with create_session_context(pw_browser, live_server, None) as context:
        page, status, errors = visit_and_capture_errors(context, url)
        assert status == 200
        for field, value in {
            "school_name": "Example University",
            "captain_name": "Example Captain",
            "captain_email": "captain@example.com",
            "captain_phone": "555-123-4567",
            "coach_name": "Example Coach",
            "coach_email": "coach@example.com",
        }.items():
            page.locator(f'[name="{field}"]').fill(value)
        page.locator('[name="region"]').select_option("wrccdc")
        page.get_by_role("checkbox", name="Invitational").check()
        page.get_by_role("checkbox", name="I have read and agree", exact=False).check()

        submit = page.get_by_role("button", name="Submit Registration")
        submits = submit.evaluate(
            """button => {
                let submitted = 0;
                window.addEventListener('submit', event => {
                    if (!event.defaultPrevented) submitted++;
                    event.preventDefault();
                });
                button.form.requestSubmit(button);
                button.form.requestSubmit(button);
                return submitted;
            }"""
        )
        assert submits == 1
        assert not errors, errors
