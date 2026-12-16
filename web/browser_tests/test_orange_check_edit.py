import pytest
from playwright.sync_api import expect

from core.tests.roles import role_user

from .conftest import create_session_context

pytestmark = [pytest.mark.browser, pytest.mark.django_db(transaction=True)]


def test_approve_ignores_other_checked_assignments(live_server, pw_browser):
    from orange_team.models import OrangeAssignment, OrangeCheck

    from team.models import Team

    user = role_user("gold_team")
    check = OrangeCheck.objects.create(title="Phones", max_points=10)
    first, other = (
        OrangeAssignment.objects.create(
            orange_check=check,
            team=Team.objects.create(team_number=n, team_name=f"Team {n}"),
            user=user,
            status="submitted",
            score=5,
        )
        for n in (1, 2)
    )
    context = create_session_context(pw_browser, live_server, user)
    try:
        page = context.new_page()
        page.goto(f"{live_server.url}/orange-team/review/")
        page.get_by_label(f"Select assignment #{other.pk}", exact=True).check()
        row = page.get_by_role("row").filter(has=page.get_by_label(f"Select assignment #{first.pk}", exact=True))
        page.once("dialog", lambda dialog: dialog.accept())
        with page.expect_navigation():
            row.get_by_role("button", name="Approve", exact=True).click()
        first.refresh_from_db()
        other.refresh_from_db()
        assert (first.status, other.status) == ("approved", "submitted")
    finally:
        context.close()


def test_remove_first_criterion_and_save(live_server, pw_browser):
    from orange_team.models import OrangeAssignment, OrangeAssignmentResult, OrangeCheck, OrangeCheckCriterion

    from team.models import Team

    user = role_user("gold_team")
    check = OrangeCheck.objects.create(title="Phones", description="", created_by=user)
    first = OrangeCheckCriterion.objects.create(orange_check=check, label="First", points=1, sort_order=0)
    second = OrangeCheckCriterion.objects.create(orange_check=check, label="Second", points=2, sort_order=1)
    team = Team.objects.create(team_number=9, team_name="Team 09")
    assignment = OrangeAssignment.objects.create(orange_check=check, user=user, team=team)
    OrangeAssignmentResult.objects.create(assignment=assignment, criterion=first, met=True)
    OrangeAssignmentResult.objects.create(assignment=assignment, criterion=second, met=True)

    context = create_session_context(pw_browser, live_server, user)
    page = context.new_page()
    errors: list[str] = []
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    page.on("dialog", lambda dialog: dialog.accept())

    try:
        page.goto(f"{live_server.url}/orange-team/checks/{check.pk}/edit/")
        assert page.input_value('input[name="criterion_label_1"]') == "Second"

        page.get_by_role("button", name="Remove").first.click()
        page.get_by_role("button", name="Add Criterion").click()
        page.fill('input[name="criterion_label_2"]', "Third")
        page.fill('input[name="criterion_points_2"]', "3")
        with page.expect_navigation():
            page.get_by_role("button", name="Save Changes").click()

        assert list(check.criteria.values_list("label", flat=True)) == ["Second", "Third"]
        results = {r.criterion.label: r.met for r in assignment.results.select_related("criterion")}
        assert results == {"Second": True, "Third": False}
        assert not errors, errors
    finally:
        context.close()


def test_remove_deletes_the_row_clicked(live_server, pw_browser):
    from orange_team.models import OrangeCheck, OrangeCheckCriterion

    user = role_user("gold_team")
    check = OrangeCheck.objects.create(title="Phones", description="", created_by=user)
    for order, label in enumerate(["First", "Second", "Third"]):
        OrangeCheckCriterion.objects.create(orange_check=check, label=label, points=1, sort_order=order)

    context = create_session_context(pw_browser, live_server, user)
    page = context.new_page()
    page.on("dialog", lambda dialog: dialog.accept())
    try:
        page.goto(f"{live_server.url}/orange-team/checks/{check.pk}/edit/")
        page.get_by_role("button", name="Remove").nth(1).click()
        labels = page.locator('input[name^="criterion_label_"]')
        assert [labels.nth(i).input_value() for i in range(labels.count())] == ["First", "Third"]
    finally:
        context.close()


def test_remove_sole_criterion_and_delete_check(live_server, pw_browser):
    from orange_team.models import OrangeCheck, OrangeCheckCriterion

    user = role_user("gold_team")
    check = OrangeCheck.objects.create(title="Phones", description="", max_points=10, created_by=user)
    OrangeCheckCriterion.objects.create(orange_check=check, label="Only Criterion", points=5, sort_order=0)

    context = create_session_context(pw_browser, live_server, user)
    page = context.new_page()
    page.on("dialog", lambda dialog: dialog.accept())
    try:
        page.goto(f"{live_server.url}/orange-team/checks/{check.pk}/edit/")
        page.get_by_role("button", name="Remove").click()
        assert page.locator('input[name^="criterion_label_"]').count() == 0
        with page.expect_navigation():
            page.get_by_role("button", name="Save Changes").click()

        assert check.criteria.count() == 0

        with page.expect_navigation():
            page.get_by_role("button", name="Delete").click()
        assert not OrangeCheck.objects.filter(pk=check.pk).exists()
    finally:
        context.close()


def test_dashboard_shows_roster_refusal_for_autosave(live_server, pw_browser, current_event):
    from orange_team.models import OrangeAssignment, OrangeAssignmentResult, OrangeCheck, OrangeCheckCriterion
    from registration.models import Event

    from team.models import Team

    current_event.roster_state = Event.RosterState.FROZEN
    current_event.save(update_fields=["roster_state"])
    user = role_user("orange_team")
    team = Team.objects.create(team_number=9, team_name="Team 09", is_active=False)
    check = OrangeCheck.objects.create(title="Phones", description="")
    criterion = OrangeCheckCriterion.objects.create(orange_check=check, label="Answered", points=1)
    assignment = OrangeAssignment.objects.create(orange_check=check, user=user, team=team)
    OrangeAssignmentResult.objects.create(assignment=assignment, criterion=criterion)

    context = create_session_context(pw_browser, live_server, user)
    try:
        page = context.new_page()
        page.goto(f"{live_server.url}/orange-team/")
        row = page.get_by_role("row").filter(has_text="Phones")
        row.get_by_text("Criteria", exact=True).click()
        checkbox = row.get_by_role("checkbox", name="Answered (1 pts)")
        checkbox.click()
        expect(row.get_by_text("Team 09 has no school in the locked event roster.")).to_be_visible()
        expect(checkbox).not_to_be_checked()
    finally:
        context.close()


def test_open_dashboard_cannot_grade_the_next_school(live_server, pw_browser, current_event):
    from orange_team.models import OrangeAssignment, OrangeAssignmentResult, OrangeCheck, OrangeCheckCriterion
    from registration.services import set_team_school

    from team.models import Team

    user = role_user("orange_team")
    team = Team.objects.create(team_number=1, team_name="Team 01")
    set_team_school(team, "First School", contact_email="contact@example.test")
    check = OrangeCheck.objects.create(title="Phones")
    criterion = OrangeCheckCriterion.objects.create(orange_check=check, label="Answered", points=1)
    assignment = OrangeAssignment.objects.create(orange_check=check, user=user, team=team)
    result = OrangeAssignmentResult.objects.create(assignment=assignment, criterion=criterion)

    context = create_session_context(pw_browser, live_server, user)
    try:
        page = context.new_page()
        page.on("dialog", lambda dialog: dialog.accept())
        page.goto(f"{live_server.url}/orange-team/")
        row = page.get_by_role("row").filter(has_text="Phones")
        row.get_by_text("Criteria", exact=True).click()
        set_team_school(team, "Second School", contact_email="contact@example.test")
        checkbox = row.get_by_role("checkbox", name="Answered (1 pts)")
        checkbox.click()
        warning = "The school for this team changed."
        expect(row.get_by_text(warning, exact=False)).to_be_visible()
        expect(checkbox).not_to_be_checked()
        with page.expect_navigation():
            row.get_by_role("button", name="Submit", exact=True).click()
        expect(page.get_by_text(warning, exact=False)).to_be_visible()
        assignment.refresh_from_db()
        result.refresh_from_db()
        assert (assignment.status, assignment.score, result.met) == ("pending", None, False)

        row.get_by_text("Criteria", exact=True).click()
        checkbox.click()
        expect(row.get_by_text("1 / 1", exact=True)).to_be_visible()
        with page.expect_navigation():
            row.get_by_role("button", name="Submit", exact=True).click()
        assignment.refresh_from_db()
        assert (assignment.status, assignment.score) == ("submitted", 1)
    finally:
        context.close()
