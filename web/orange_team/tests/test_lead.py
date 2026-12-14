import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone
from registration.models import Event, School
from scoring.models import OrangeTeamScore
from scoring.views.leaderboard import _scorecard_context

from core.models import UserGroups
from orange_team.models import (
    OrangeAssignment,
    OrangeAssignmentResult,
    OrangeCheck,
    OrangeCheckCriterion,
)
from team.models import Team

pytestmark = pytest.mark.django_db


class TestAssignmentApprove:
    def test_approval_adds_to_an_independent_check_adjustment(self) -> None:
        lead = User.objects.create_user(username="gold1", password="test")
        UserGroups.objects.create(user=lead, authentik_id="g1", groups=["WCComps_GoldTeam"])
        orange = User.objects.create_user(username="orange1")
        team = Team.objects.create(team_number=1, team_name="T1")
        check = OrangeCheck.objects.create(title="Test", description="Desc")
        c1 = OrangeCheckCriterion.objects.create(orange_check=check, label="C1", points=5)
        assignment = OrangeAssignment.objects.create(
            orange_check=check, user=orange, team=team, status="submitted", score=5
        )
        OrangeAssignmentResult.objects.create(assignment=assignment, criterion=c1, met=True)
        adjustment = OrangeTeamScore.objects.create(
            team=team,
            orange_check=check,
            description="Independent adjustment",
            points_awarded=2,
            is_approved=True,
        )
        client = Client()
        client.force_login(User.objects.get(username="gold1"))
        response = client.post(f"/orange-team/assignments/{assignment.pk}/approve/")
        assert response.status_code == 302
        assignment.refresh_from_db()
        assert assignment.status == "approved"
        assert assignment.reviewed_by == lead
        assert assignment.reviewed_at is not None
        context = _scorecard_context(team.team_number)
        assert context["orange_total"] == context["score"].scaling["orange_raw"] == 7
        assert [(row["description"], row["points_awarded"], row["max_points"]) for row in context["orange_scores"]] == [
            ("Check: Test", 5, 5),
            ("Independent adjustment", 2, 5),
        ]
        adjustment.refresh_from_db()
        assert adjustment.description == "Independent adjustment" and adjustment.points_awarded == 2

    def test_non_lead_cannot_approve(self) -> None:
        user = User.objects.create_user(username="orange1", password="test")
        UserGroups.objects.create(user=user, authentik_id="o1", groups=["WCComps_OrangeTeam"])
        team = Team.objects.create(team_number=1, team_name="T1")
        check = OrangeCheck.objects.create(title="Test", description="Desc")
        assignment = OrangeAssignment.objects.create(
            orange_check=check, user=user, team=team, status="submitted", score=5
        )
        client = Client()
        client.force_login(User.objects.get(username="orange1"))
        response = client.post(f"/orange-team/assignments/{assignment.pk}/approve/")
        assert response.status_code == 403
        assignment.refresh_from_db()
        assert assignment.status == "submitted"  # unchanged

    def test_bulk_approve_approves_selected_submitted_assignments(self) -> None:
        lead = User.objects.create_user(username="gold1", password="test")
        UserGroups.objects.create(user=lead, authentik_id="g1", groups=["WCComps_GoldTeam"])
        orange = User.objects.create_user(username="orange1")
        t1 = Team.objects.create(team_number=1, team_name="T1")
        t2 = Team.objects.create(team_number=2, team_name="T2")
        t3 = Team.objects.create(team_number=3, team_name="T3")
        check = OrangeCheck.objects.create(title="Test", description="Desc", max_points=10)
        a1 = OrangeAssignment.objects.create(orange_check=check, user=orange, team=t1, status="submitted", score=8)
        a2 = OrangeAssignment.objects.create(orange_check=check, user=orange, team=t2, status="submitted", score=6)
        a3 = OrangeAssignment.objects.create(orange_check=check, user=orange, team=t3, status="in_progress", score=4)

        client = Client()
        client.force_login(lead)
        response = client.post(
            "/orange-team/assignments/bulk-approve/",
            {"assignment_ids": [str(a1.pk), str(a2.pk), str(a3.pk)]},
        )
        assert response.status_code == 302

        a1.refresh_from_db()
        a2.refresh_from_db()
        a3.refresh_from_db()
        assert (a1.status, a1.reviewed_by) == ("approved", lead)
        assert (a2.status, a2.reviewed_by) == ("approved", lead)
        assert a3.status == "in_progress"
        assert dict(OrangeAssignment.objects.published().values_list("team__team_number", "score")) == {1: 8, 2: 6}


@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
def test_approval_refuses_submitted_work_for_an_omitted_slot(
    client: Client, current_event: Event, orange_team_user: User, gold_team_user: User, bulk: bool
) -> None:
    current_event.roster_state = Event.RosterState.FROZEN
    current_event.save(update_fields=["roster_state"])
    omitted = Team.objects.create(team_number=1, team_name="T1", is_active=False)
    included = Team.objects.create(team_number=2, team_name="T2", is_active=False)
    current_event.team_assignments.create(team=included, school=School.for_name("Example School"))
    check = OrangeCheck.objects.create(title="Test", description="Desc", max_points=10)
    stale, valid = (
        OrangeAssignment.objects.create(
            orange_check=check, user=orange_team_user, team=team, status="submitted", score=5
        )
        for team in (omitted, included)
    )
    client.force_login(gold_team_user)

    if bulk:
        response = client.post(
            "/orange-team/assignments/bulk-approve/", {"assignment_ids": [stale.pk, valid.pk]}, follow=True
        )
    else:
        response = client.post(f"/orange-team/assignments/{stale.pk}/approve/", follow=True)

    assert b"no school in the locked event roster" in response.content
    stale.refresh_from_db()
    assert (stale.status, stale.reviewed_by_id) == ("submitted", None)
    published = list(OrangeAssignment.objects.published().values_list("team_id", flat=True))
    assert published == ([included.pk] if bulk else [])


class TestAssignmentReject:
    def test_reject_with_notes(self) -> None:
        lead = User.objects.create_user(username="gold1", password="test")
        UserGroups.objects.create(user=lead, authentik_id="g1", groups=["WCComps_GoldTeam"])
        orange = User.objects.create_user(username="orange1")
        team = Team.objects.create(team_number=1, team_name="T1")
        check = OrangeCheck.objects.create(title="Test", description="Desc")
        assignment = OrangeAssignment.objects.create(
            orange_check=check, user=orange, team=team, status="submitted", score=5
        )
        client = Client()
        client.force_login(User.objects.get(username="gold1"))
        response = client.post(
            f"/orange-team/assignments/{assignment.pk}/reject/",
            {"notes": "Please re-check team 1"},
        )
        assert response.status_code == 302
        assignment.refresh_from_db()
        assert assignment.status == "rejected"
        assert assignment.notes == "Please re-check team 1"


class TestExportScores:
    def test_export_csv(self) -> None:
        lead = User.objects.create_user(username="gold1", password="test")
        UserGroups.objects.create(user=lead, authentik_id="g1", groups=["WCComps_GoldTeam"])
        orange = User.objects.create_user(username="orange1")
        team = Team.objects.create(team_number=1, team_name="T1")
        check = OrangeCheck.objects.create(title="Test", description="Desc")
        OrangeAssignment.objects.create(
            orange_check=check,
            user=orange,
            team=team,
            status="submitted",
            score=5,
            submitted_at=timezone.now(),
        )
        client = Client()
        client.force_login(User.objects.get(username="gold1"))
        response = client.get("/orange-team/export/")
        assert response.status_code == 200
        assert response["Content-Type"] == "text/csv"
        content = response.content.decode()
        assert "Test" in content
        assert "orange1" in content
