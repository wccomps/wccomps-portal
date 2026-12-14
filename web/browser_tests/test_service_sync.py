import pytest
from django.urls import reverse
from playwright.sync_api import expect
from scoring.tests import test_quotient_service_sync as source

from core.tests.roles import role_user
from team.models import Team

from .conftest import create_session_context

pytestmark = [pytest.mark.browser, pytest.mark.django_db(transaction=True)]
quotient = source._quotient


def test_gold_sees_a_held_import_and_the_previous_maximum(quotient, live_server, pw_browser, monkeypatch):
    Team.objects.create(team_number=3, team_name="Three")
    context = create_session_context(pw_browser, live_server, role_user("gold_team"))
    try:
        page = context.new_page()
        page.goto(f"{live_server.url}{reverse('scoring:scoring_config')}")
        sync = page.get_by_role("button", name="Sync Service Scores")
        sync.click()
        expect(page.get_by_text("Synced 1 teams", exact=True)).to_be_visible()
        expect(page.get_by_text("Service: 45.00", exact=False)).to_be_visible()

        monkeypatch.delitem(source.EXPORT[0]["services"][0], "max_points")
        sync.click()
        expect(page.get_by_text("Failed to sync scores:", exact=False)).to_contain_text("max_points")
        expect(page.get_by_text("Synced 1 teams", exact=True)).to_have_count(0)
        expect(page.get_by_text("Service: 45.00", exact=False)).to_be_visible()
    finally:
        context.close()
