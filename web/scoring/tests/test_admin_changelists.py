"""Django admin can inspect score records but cannot change their scoring state."""

from decimal import Decimal

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from scoring.models import IncidentReport, InjectScore, RedTeamScore, ServiceScore
from team.models import Team

pytestmark = pytest.mark.django_db


@pytest.fixture
def client_with_rows(admin_user: User) -> Client:
    team = Team.objects.create(team_number=31, team_name="Team 31")
    submitter = User.objects.create(username="blue31")
    IncidentReport.objects.create(
        team=team,
        submitted_by=submitter,
        attack_description="x",
        source_ip="10.0.0.1",
        attack_detected_at=timezone.now(),
    )
    InjectScore.objects.create(
        team=team, inject_id="1", inject_name="Memo", max_points=Decimal(10), points_awarded=Decimal(9)
    )
    ServiceScore.objects.create(team=team, service_points=Decimal(5), sla_violations=Decimal(-1))
    RedTeamScore.objects.create(submitted_by=submitter, points_per_team=2)
    client = Client()
    client.force_login(admin_user)
    return client


@pytest.mark.parametrize(
    ("model", "cell"),
    [
        ("incidentreport", b'<span class="badge badge--warning">Pending</span>'),
        ("injectscore", b'<span class="text-success">90.0%</span>'),
        ("servicescore", b'<span class="score-positive">4.00</span>'),
    ],
)
def test_changelist_renders(client_with_rows: Client, model: str, cell: bytes) -> None:
    """Each colored column draws its tone with the portal's classes, which follow the theme."""
    response = client_with_rows.get(reverse(f"admin:scoring_{model}_changelist"))
    assert response.status_code == 200
    assert cell in response.content


@pytest.mark.parametrize(
    ("model", "payload"),
    [
        (RedTeamScore, {"is_approved": "on", "points_per_team": "100"}),
        (IncidentReport, {"is_approved": "on", "points_returned": "100"}),
        (InjectScore, {"points_awarded": "100"}),
        (ServiceScore, {"service_points": "100", "sla_violations": "0"}),
    ],
)
def test_score_admin_rejects_single_and_bulk_writes(client_with_rows, model, payload):
    record = model.objects.get()
    prefix = f"admin:scoring_{record._meta.model_name}"
    change = reverse(f"{prefix}_change", args=[record.pk])
    before = list(model.objects.values())
    assert client_with_rows.get(change).status_code == 200
    assert client_with_rows.post(change, payload).status_code == 403
    assert client_with_rows.post(reverse(f"{prefix}_add"), payload).status_code == 403
    assert client_with_rows.post(reverse(f"{prefix}_delete", args=[record.pk]), {"post": "yes"}).status_code == 403
    client_with_rows.post(
        reverse(f"{prefix}_changelist"),
        {"action": "delete_selected", "_selected_action": record.pk, "post": "yes"},
    )
    assert list(model.objects.values()) == before
