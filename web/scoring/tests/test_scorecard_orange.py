"""The scorecard shows the per-check orange breakdown (approved checks only)."""

import json
import re
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from orange_team.models import OrangeAssignment, OrangeCheck
from registration.stage import scored_teams

from scoring.export import DATASETS
from scoring.models import OrangeTeamScore
from scoring.snapshot import context_from_snapshot, serialize_scorecard
from scoring.views.leaderboard import _scorecard_context
from team.models import Team

pytestmark = pytest.mark.django_db


def _orange(team, desc, pts, approved=True):
    return OrangeTeamScore.objects.create(
        team=team, description=desc, points_awarded=Decimal(str(pts)), is_approved=approved
    )


def test_context_lists_only_approved_orange_checks():
    team = Team.objects.create(team_number=7, team_name="Team G", is_active=True)
    _orange(team, "Keycloak Check (max 10 pts)", 10)
    _orange(team, "Website Check (max 10 pts)", 0)
    _orange(team, "Not yet reviewed (max 20 pts)", 20, approved=False)

    ctx = _scorecard_context(7)

    descs = [row["description"] for row in ctx["orange_scores"]]
    assert "Keycloak Check (max 10 pts)" in descs
    assert "Website Check (max 10 pts)" in descs
    assert "Not yet reviewed (max 20 pts)" not in descs
    assert ctx["orange_total"] == Decimal("10")


def test_scorecard_page_renders_the_orange_breakdown(gold_team_user):
    team = Team.objects.create(team_number=7, team_name="Team G", is_active=True)
    _orange(team, "Keycloak Check (max 10 pts)", 10)

    client = Client()
    client.force_login(gold_team_user)
    response = client.get(reverse("scoring:scorecard", args=[7]))

    assert response.status_code == 200
    assert b"Orange Team Detail" in response.content
    assert b"Keycloak Check (max 10 pts)" in response.content


def test_a_manual_orange_score_shows_no_maximum(gold_team_user):
    team = Team.objects.create(team_number=7, team_name="Team G", is_active=True)
    _orange(team, "Manual bonus", 5)

    client = Client()
    client.force_login(gold_team_user)
    html = client.get(reverse("scoring:scorecard", args=[7])).content.decode()

    points = re.search(r"<td>Manual bonus</td>\s*<td[^>]*>(.*?)</td>", html, re.S)
    assert points and points.group(1).strip() == "5"


def test_admin_rename_updates_live_approval_labels_but_not_authored_or_frozen_labels(client, admin_user):
    team = Team.objects.create(team_number=7, team_name="Team 07")
    check = OrangeCheck.objects.create(title="Phone support", description="Test", max_points=12)
    volunteer = User.objects.create_user(username="volunteer")
    when = timezone.now()
    award = check.assignments.create(
        team=team,
        user=volunteer,
        status="approved",
        score=8,
        submitted_at=when,
        reviewed_by=admin_user,
        reviewed_at=when,
    )
    custom = _orange(team, "Check: Phone support", 1)
    OrangeAssignment.objects.filter(pk=award.pk).update(created_at=when - timedelta(days=7))
    OrangeTeamScore.objects.filter(pk=custom.pk).update(created_at=when - timedelta(days=2))
    custom.orange_check = check
    custom.save(update_fields=["orange_check"])
    frozen = serialize_scorecard(_scorecard_context(7))

    client.force_login(admin_user)
    url = reverse("admin:orange_team_orangecheck_change", args=[check.pk])
    response = client.post(
        url,
        {
            "title": "Phone escalation",
            "description": check.description,
            "created_by": admin_user.pk,
            "criteria-TOTAL_FORMS": "0",
            "criteria-INITIAL_FORMS": "0",
        },
    )
    assert response.status_code == 302
    assert _scorecard_context(7)["orange_scores"][0]["description"] == "Check: Phone escalation"
    assert [r["description"] for r in context_from_snapshot(frozen)["orange_scores"]] == [
        "Check: Phone support",
        "Check: Phone support",
    ]
    export = json.loads(DATASETS["orange_adjustments"].to_json())["orange_checks"]
    by_source = {row["source"]: row for row in export}
    assert by_source["adjustment"]["description"] == "Check: Phone support"
    assert by_source["assignment"]["description"] == "Check: Phone escalation"
    assert by_source["assignment"]["approved_by"] == admin_user.username
    assert by_source["assignment"]["approved_at"] == when.isoformat()
    assert by_source["assignment"]["submitted_by"] == volunteer.username

    review = client.get(
        reverse("scoring:review_orange"),
        {"status": "approved", "check": check.pk, "search": "escalation", "sort": "team__team_number"},
    )
    assert review.status_code == 200
    assert b"Check: Phone escalation" in review.content
    assert b"Check: Phone support" not in review.content

    volunteer.delete()
    assert _scorecard_context(7)["orange_total"] == 9
    review = client.get(reverse("scoring:review_orange"), {"status": "approved", "sort": "-submitted_at"})
    assert [row["source"] for row in review.context["page_obj"]] == ["assignment", "adjustment"]
    assert b"by None" not in review.content


@pytest.mark.parametrize("sort", ["-submitted_at", "submitted_at"])
def test_undated_awards_follow_dated_scores(client, gold_team_user, sort):
    team = Team.objects.create(team_number=7, team_name="Team 07")
    check = OrangeCheck.objects.create(title="Phone support", max_points=12)
    check.assignments.create(team=team, user=gold_team_user, status="approved", score=4)
    _orange(team, "Separate adjustment", 1)
    client.force_login(gold_team_user)
    review = client.get(reverse("scoring:review_orange"), {"status": "approved", "sort": sort})
    assert [row["source"] for row in review.context["page_obj"]] == ["adjustment", "assignment"]
    assert b"Not recorded" in review.content


def test_historical_approval_without_a_counting_record_stays_unscored(gold_team_user):
    check = OrangeCheck.objects.create(title="Legacy check", max_points=12)
    team = Team.objects.create(team_number=7, team_name="Team 07")
    OrangeAssignment.objects.create(
        orange_check=check, team=team, user=gold_team_user, status="approved", score=8, uses_historical_score=True
    )

    assert not scored_teams().filter(pk=team.pk).exists()
    assert _scorecard_context(7)["orange_scores"] == []
    assert _scorecard_context(7)["score"].scaling["orange_raw"] == 0
