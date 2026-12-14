"""Feedback entered on the grading page saves to the grade; only the white team lead's is auto-approved."""

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from quotient.client import Inject

from scoring.models import InjectScore
from team.models import Team

pytestmark = pytest.mark.django_db

INJECT = Inject(inject_id=1, title="Firewall policy", description="")


@pytest.fixture
def teams():
    ts = [Team.objects.create(team_number=n, team_name=f"Team {n}", is_active=True) for n in (1, 2)]
    reviewer = User.objects.create(username="reviewer")
    first = User.objects.create(username="first-grader")
    g2 = InjectScore.objects.create(
        team=ts[1], inject_id="1", inject_name="Firewall policy", points_awarded=Decimal("7"), graded_by=first
    )
    g2.approve(reviewer)  # team 2 already approved, to prove feedback-only edits don't un-approve
    return ts


def _post(user, data):
    client = Client()
    client.force_login(user)
    with patch("quotient.client.QuotientClient") as q:
        q.return_value.get_injects.return_value = [INJECT]
        url = reverse("scoring:inject_grading") + "?inject=1"
        page = client.get(url)
        fields = {"inject_id": "1", "school_binding": page.context["school_binding"]}
        for item in page.context["team_data"]:
            fields[f"loaded_feedback_team_{item['team'].team_number}"] = item["feedback"]
        return client.post(url, fields | data, follow=True)


def test_lead_feedback_is_saved_and_auto_approved(teams, gold_team_user):
    _post(gold_team_user, {"points_team_1": "10", "feedback_team_1": "Great firewall rules"})

    g = InjectScore.objects.get(team__team_number=1)
    assert g.feedback == "Great firewall rules"
    assert g.feedback_approved is True
    assert g.feedback_approved_by == gold_team_user


def test_non_lead_feedback_is_saved_unapproved(teams, white_team_user):
    _post(white_team_user, {"points_team_1": "10", "feedback_team_1": "Needs work"})

    g = InjectScore.objects.get(team__team_number=1)
    assert g.feedback == "Needs work"
    assert g.feedback_approved is False
    assert g.feedback_approved_by is None


def test_feedback_only_edit_keeps_the_score_approval(teams, gold_team_user):
    _post(gold_team_user, {"points_team_2": "7", "feedback_team_2": "Solid report"})

    g = InjectScore.objects.get(team__team_number=2)
    assert g.feedback == "Solid report" and g.feedback_approved is True
    assert g.is_approved is True and g.approved_by.username == "reviewer"
    assert g.graded_by.username == "first-grader"


def test_grading_page_shows_existing_feedback(teams, gold_team_user):
    g = InjectScore.objects.get(team__team_number=2)
    g.feedback = "Prior feedback here"
    g.save(update_fields=["feedback"])
    client = Client()
    client.force_login(gold_team_user)
    with patch("quotient.client.QuotientClient") as q:
        q.return_value.get_injects.return_value = [INJECT]
        response = client.get(reverse("scoring:inject_grading") + "?inject=1")

    assert b"feedback_team_2" in response.content
    assert b"Prior feedback here" in response.content


@pytest.mark.parametrize("grid", [True, False], ids=["grid", "individual"])
def test_feedback_normalization_keeps_approval_but_an_intentional_clear_does_not(
    teams, gold_team_user, white_team_user, grid
):
    grade = InjectScore.objects.get(team=teams[1])
    grade.feedback = "  First line\r\nSecond line  "
    grade.feedback_approved = True
    grade.feedback_approved_by = gold_team_user
    grade.save()

    def save(text):
        if grid:
            return _post(white_team_user, {"feedback_team_2": text})
        client = Client()
        client.force_login(white_team_user)
        return client.post(
            reverse("scoring:save_inject_feedback"),
            {"score_id": grade.pk, "feedback": text, "loaded_feedback": grade.feedback},
            follow=True,
        )

    save("First line\nSecond line")
    grade.refresh_from_db()
    assert grade.feedback == "  First line\r\nSecond line  "
    assert grade.feedback_approved and grade.feedback_approved_by == gold_team_user

    save("")
    grade.refresh_from_db()
    assert grade.feedback == ""
    assert not grade.feedback_approved and grade.feedback_approved_by is None
    assert grade.is_approved and grade.points_awarded == Decimal("7")


@pytest.mark.parametrize("posted", [False, True], ids=["omitted", "stale"])
def test_a_points_only_edit_keeps_reviewed_feedback(teams, gold_team_user, white_team_user, posted):
    grade = InjectScore.objects.get(team=teams[1])
    grade.feedback = "Keep this comment"
    grade.feedback_approved = True
    grade.feedback_approved_by = gold_team_user
    grade.save()

    data = {"points_team_2": "8"}
    if posted:
        data.update(feedback_team_2="Old comment", loaded_feedback_team_2="Old comment")
    _post(white_team_user, data)
    grade.refresh_from_db()
    assert grade.points_awarded == Decimal("8") and not grade.is_approved
    assert grade.feedback == "Keep this comment"
    assert grade.feedback_approved and grade.feedback_approved_by == gold_team_user


def test_non_lead_cannot_approve_inject_feedback(teams, white_team_user):
    g = InjectScore.objects.get(team__team_number=2)
    g.feedback = "Pending review"
    g.feedback_approved = False
    g.save(update_fields=["feedback", "feedback_approved"])
    client = Client()
    client.force_login(white_team_user)

    response = client.post(reverse("scoring:approve_inject_feedback"), {"score_id": str(g.id)})
    assert response.status_code == 403
    g.refresh_from_db()
    assert g.feedback_approved is False

    bulk_response = client.post(reverse("scoring:bulk_approve_inject_feedback"), {"score_ids": [str(g.id)]})
    assert bulk_response.status_code == 403
    g.refresh_from_db()
    assert g.feedback_approved is False
