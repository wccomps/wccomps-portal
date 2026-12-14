"""Grading from cached Quotient titles cannot replace the published scaling maximum."""

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.test import Client
from django.urls import reverse
from quotient.client import Inject

from scoring.models import InjectScore, ScoringTemplate
from team.models import Team

pytestmark = pytest.mark.django_db


def test_cached_grading_does_not_replace_the_refreshed_max(gold_team_user, django_capture_on_commit_callbacks):
    cached_inject = Inject(inject_id=1, title="Recon report (150 pts)", description="")
    Team.objects.create(team_number=1, team_name="T1", is_active=True)
    template = ScoringTemplate.objects.create(inject_max=Decimal("250"))
    client = Client()
    client.force_login(gold_team_user)

    with (
        patch("quotient.client.QuotientClient") as quotient,
        django_capture_on_commit_callbacks(execute=True),
    ):
        quotient.return_value.get_injects.return_value = [cached_inject]
        url = reverse("scoring:inject_grading") + "?inject=1"
        page = client.get(url)
        client.post(url, {"inject_id": "1", "school_binding": page.context["school_binding"], "points_team_1": "120"})

    grade = InjectScore.objects.get(team__team_number=1)
    assert grade.points_awarded == Decimal("120")
    assert grade.max_points == Decimal("150")
    template.refresh_from_db()
    assert template.inject_max == Decimal("250")
