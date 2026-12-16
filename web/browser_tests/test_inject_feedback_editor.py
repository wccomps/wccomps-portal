"""Inject feedback's in-place editor never approves, or later saves, text other than what the reviewer kept."""

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.urls import reverse
from playwright.sync_api import expect
from quotient.client import Inject

from core.tests.roles import role_user

from .conftest import create_session_context

pytestmark = [pytest.mark.browser, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def score(db):
    from scoring.models import InjectScore

    from team.models import Team

    team = Team.objects.create(team_number=1, team_name="Team 01", is_active=True)
    return InjectScore.objects.create(
        team=team,
        inject_id="1",
        inject_name="Inject 1",
        max_points=Decimal("100"),
        points_awarded=Decimal("80"),
        feedback="Good work",
        is_approved=True,
    )


@pytest.fixture
def page(live_server, pw_browser, score):
    context = create_session_context(pw_browser, live_server, role_user("admin"))
    page = context.new_page()
    page.goto(f"{live_server.url}{reverse('scoring:review_inject_feedback')}")
    yield page
    context.close()


def _edit(page, text: str):
    page.get_by_role("button", name="Good work").click()
    editor = page.get_by_role("textbox", name="Feedback for Inject 1 Team 1")
    editor.fill(text)
    return editor


def test_the_rows_save_posts_the_edit_without_asking(page, score):
    questions: list[str] = []
    page.on("dialog", lambda dialog: (questions.append(dialog.message), dialog.dismiss()))
    _edit(page, "Better work")
    with page.expect_navigation():
        page.get_by_role("button", name="Save", exact=True).click()
    score.refresh_from_db()
    assert questions == []
    assert score.feedback == "Better work"


def test_a_stale_grid_changes_points_without_replacing_reviewed_feedback(page, score, live_server):
    grading = page.context.new_page()
    url = reverse("scoring:inject_grading", query={"inject": "1"})
    inject = Inject(inject_id=1, title=score.inject_name, description="")
    with patch("quotient.client.QuotientClient.get_injects", return_value=[inject]):
        grading.goto(f"{live_server.url}{url}")
        _edit(page, "Better & clearer <notes>\nSecond line")
        with page.expect_navigation():
            page.get_by_role("button", name="Save", exact=True).click()
        score.refresh_from_db()
        reviewer = score.feedback_approved_by_id
        assert reviewer is not None

        grading.get_by_role("spinbutton", name="Points for Team 1").fill("90")
        with grading.expect_navigation():
            grading.get_by_role("button", name="Save Grades").click()

    score.refresh_from_db()
    assert score.points_awarded == Decimal("90") and not score.is_approved
    assert score.feedback == "Better & clearer <notes>\nSecond line"
    assert score.feedback_approved and score.feedback_approved_by_id == reviewer


def test_approve_ignores_other_checked_rows(page, score):
    from scoring.models import InjectScore

    other = InjectScore.objects.create(
        team=score.team, inject_id="2", inject_name="Inject 2", points_awarded=5, feedback="Other", is_approved=True
    )
    page.reload()
    page.get_by_label("Select Inject 2 Team 1").check()
    with page.expect_navigation():
        page.get_by_role("row").filter(has_text="Good work").get_by_role("button", name="Approve", exact=True).click()
    score.refresh_from_db()
    other.refresh_from_db()
    assert score.feedback_approved and not other.feedback_approved


def test_approve_is_disabled_while_the_edit_is_unsaved(page):
    approve = page.get_by_role("button", name="Approve", exact=True)
    assert approve.is_enabled()
    editor = _edit(page, "Better work")
    assert approve.is_disabled()
    editor.fill("Good work")
    assert approve.is_enabled()


def test_a_discarded_edit_is_not_saved_later(page, score):
    answer = {"accept": False}
    page.on("dialog", lambda dialog: dialog.accept() if answer["accept"] else dialog.dismiss())
    _edit(page, "Draft to throw away")
    # get_by_role skips hidden elements, so the closed editor is found by its name
    editor = page.locator('textarea[name="feedback"]')

    page.get_by_role("columnheader", name="Feedback").click()
    assert editor.is_visible()
    assert editor.input_value() == "Draft to throw away"

    answer["accept"] = True
    page.get_by_role("columnheader", name="Feedback").click()
    expect(editor).to_be_hidden()
    assert editor.input_value() == "Good work"

    page.get_by_role("button", name="Good work").click()
    with page.expect_navigation():
        page.get_by_role("button", name="Save", exact=True).click()
    score.refresh_from_db()
    assert score.feedback == "Good work"


def _approve_selected_with_a_draft(page, *, discard: bool) -> tuple[list[str], list[str]]:
    """Check the row, edit it, and press Approve Selected, answering the discard question with `discard` and the
    approve question yes. The questions asked and the POSTs sent."""
    questions: list[str] = []
    posts: list[str] = []

    def reply(dialog):
        questions.append(dialog.message)
        dialog.accept() if discard or not dialog.message.endswith("Discard?") else dialog.dismiss()

    page.on("dialog", reply)
    page.on("request", lambda request: posts.append(request.url) if request.method == "POST" else None)
    page.get_by_role("checkbox", name="Select Inject 1 Team 1").check()
    _edit(page, "Draft to keep")
    return questions, posts


def test_keeping_a_draft_stops_approve_selected(page, score):
    questions, posts = _approve_selected_with_a_draft(page, discard=False)
    page.get_by_role("button", name="Approve Selected").click()
    page.wait_for_load_state("networkidle")
    assert questions == ["You have unsaved changes. Discard?"]
    assert posts == []
    editor = page.get_by_role("textbox", name="Feedback for Inject 1 Team 1")
    assert editor.input_value() == "Draft to keep"
    score.refresh_from_db()
    assert not score.feedback_approved


def test_discarding_a_draft_lets_approve_selected_go_on(page, score):
    questions, posts = _approve_selected_with_a_draft(page, discard=True)
    with page.expect_navigation():
        page.get_by_role("button", name="Approve Selected").click()
    assert questions == ["You have unsaved changes. Discard?", "Approve 1 feedback item(s)? This cannot be undone."]
    assert posts == [f"{page.url.split('/scoring/')[0]}{reverse('scoring:bulk_approve_inject_feedback')}"]
    score.refresh_from_db()
    assert score.feedback_approved
    assert score.feedback == "Good work"
