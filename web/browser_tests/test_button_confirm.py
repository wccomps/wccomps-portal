"""A fetch-posting page asks its question through data-confirm: a button's (or a form's) question is asked before its
Alpine handler posts, as written or as bound from the page's state, and an answer of no posts nothing."""

from unittest.mock import patch

import pytest
from django.urls import reverse

from core.authentik_utils import Changed, SignedOut, TeamReset
from core.models import QueuedTask
from core.queued_tasks import SetupTeamInfrastructure
from core.tests.roles import role_user
from team.models import Team

from .conftest import create_session_context

pytestmark = [pytest.mark.browser, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def team_page(live_server, pw_browser):
    Team.objects.create(team_number=8, team_name="Team 08", is_active=True)
    context = create_session_context(pw_browser, live_server, role_user("admin"))
    page = context.new_page()
    posts: list[str] = []
    page.on("request", lambda request: posts.append(request.url) if request.method == "POST" else None)
    page.goto(live_server.url + reverse("admin_team_detail", args=[8]))
    yield page, posts
    context.close()


def test_a_button_question_answered_no_posts_nothing(team_page):
    page, posts = team_page
    questions: list[str] = []

    def dismiss(dialog):
        questions.append(dialog.message)
        dialog.dismiss()

    page.on("dialog", dismiss)
    page.get_by_role("button", name="Recreate Discord Channels").click()
    page.wait_for_timeout(500)
    assert questions == [
        "Replace this team's Discord role and channels? Existing messages and ticket threads will be lost."
    ]
    assert posts == []


@pytest.mark.parametrize("bulk", [False, True])
def test_recreate_from_either_page_queues_the_confirmed_teams(team_page, live_server, bulk):
    page, posts = team_page
    if bulk:
        Team.objects.create(team_number=9, team_name="Team 09")
        page.goto(live_server.url + reverse("admin_teams"))
        page.get_by_text("Bulk actions", exact=True).click()
        page.get_by_label("Team Numbers").fill("8-9")
        page.get_by_label("Action", exact=True).select_option(label="Recreate Discord Channels")
        button = page.get_by_role("button", name="Apply to teams")
    else:
        button = page.get_by_role("button", name="Recreate Discord Channels")

    questions = []

    def accept(dialog):
        questions.append(dialog.message)
        dialog.accept()

    page.on("dialog", accept)
    path = reverse("admin_teams_bulk_action") if bulk else reverse("admin_team_action", args=[8])
    endpoint = live_server.url + path
    with page.expect_response(lambda response: response.url == endpoint) as result:
        button.click()
    assert result.value.ok
    assert "Existing messages and ticket threads will be lost" in questions[0]
    assert posts == [endpoint]
    expected = (8, 9) if bulk else (8,)
    assert [
        task.typed_payload()
        for task in QueuedTask.objects.filter(task_type=SetupTeamInfrastructure.task_type).order_by("id")
    ] == [SetupTeamInfrastructure(team_number=number, recreate=True) for number in expected]
    page.get_by_text("Team 8: Pending").wait_for()
    QueuedTask.objects.filter(payload__team_number=8).update(status="failed", error_message="Missing permission")
    QueuedTask.objects.filter(payload__team_number=9).update(status="completed")
    page.get_by_role("link", name="Refresh status").click()
    page.get_by_text("Team 8: Failed (Missing permission)").wait_for()
    if bulk:
        page.get_by_text("Team 9: Completed").wait_for()


def test_bulk_deactivation_and_detail_activation_update_the_selected_teams(team_page, live_server):
    page, _ = team_page
    Team.objects.create(team_number=9, team_name="Team 09")
    Team.objects.create(team_number=10, team_name="Team 10")
    page.on("dialog", lambda dialog: dialog.accept())
    page.goto(live_server.url + reverse("admin_teams"))
    page.get_by_text("Bulk actions", exact=True).click()
    page.get_by_label("Team Numbers").fill("8-9")
    page.get_by_label("Action", exact=True).select_option(label="Deactivate")
    with page.expect_response(lambda r: r.url.endswith("/teams/bulk/")) as result:
        page.get_by_role("button", name="Apply to teams").click()
    assert result.value.ok
    assert list(Team.objects.filter(is_active=True).values_list("team_number", flat=True)) == [10]
    team_link = page.get_by_role("link", name="8", exact=True)
    row = page.get_by_role("row").filter(has=team_link)
    row.get_by_text("Inactive", exact=True).wait_for()
    team_link.click()
    with page.expect_response(lambda r: r.url.endswith("/action/")) as result:
        page.get_by_role("button", name="Activate Team").click()
    assert result.value.ok
    page.get_by_role("button", name="Deactivate Team").wait_for()
    assert list(Team.objects.filter(is_active=True).values_list("team_number", flat=True)) == [8, 10]


@pytest.mark.parametrize("discord_configured", [True, False])
def test_reset_team_confirmation_warns_about_discord_deletion_when_enabled(team_page, settings, discord_configured):
    page, posts = team_page
    if not discord_configured:
        settings.DISCORD_BOT_TOKEN = ""
        page.reload()
    questions: list[str] = []

    def accept(dialog):
        questions.append(dialog.message)
        dialog.accept()

    page.on("dialog", accept)
    with (
        patch(
            "core.admin_views.teams.reset_team",
            return_value=TeamReset(Changed("Team-Pass-7!", sessions_found=0, followup=SignedOut(1)), True),
        ),
        page.expect_response(lambda r: r.url.endswith("/action/")),
    ):
        page.get_by_role("button", name="Reset Team").click()
    (question,) = questions
    assert question.startswith("Reset this team?")
    assert ("replaces the team's Discord role and channels" in question) == discord_configured
    assert ("Existing messages and ticket threads will be lost" in question) == discord_configured
    assert len(posts) == 1


def test_a_form_question_follows_what_the_form_holds(live_server, pw_browser):
    context = create_session_context(pw_browser, live_server, role_user("admin"))
    page = context.new_page()
    questions: list[str] = []

    def dismiss(dialog):
        questions.append(dialog.message)
        dialog.dismiss()

    page.on("dialog", dismiss)
    try:
        page.goto(live_server.url + reverse("admin_broadcast"))
        page.locator("select[name=target]").select_option("custom")
        page.locator("input[name=team_numbers]").fill("3,4")
        page.locator("textarea[name=message]").fill("Hello")
        page.get_by_role("button", name="Send Broadcast").click()
        page.wait_for_timeout(500)
        assert questions == ["Send this message to teams 3,4?"]
    finally:
        context.close()
