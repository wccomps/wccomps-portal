"""Django admin inspects scores and can log deletion of an erroneous inject grade."""

from decimal import Decimal

import pytest
from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from scoring.models import IncidentReport, InjectScore, RedTeamScore, ScoringTemplate, ServiceScore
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
    ScoringTemplate.objects.create()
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
        (InjectScore, {"points_awarded": "100", "is_approved": "on", "feedback_approved": "on"}),
        (ServiceScore, {"service_points": "100", "sla_violations": "0"}),
        (ScoringTemplate, {"service_weight": "50", "inject_weight": "30", "orange_weight": "20"}),
    ],
)
def test_score_admin_rejects_raw_creation_and_editing(client_with_rows, model, payload):
    record = model.objects.get()
    prefix = f"admin:scoring_{record._meta.model_name}"
    change = reverse(f"{prefix}_change", args=[record.pk])
    before = list(model.objects.values())
    assert client_with_rows.get(change).status_code == 200
    assert client_with_rows.post(change, payload).status_code == 403
    assert client_with_rows.post(reverse(f"{prefix}_add"), payload).status_code == 403
    assert list(model.objects.values()) == before


@pytest.mark.parametrize("model", [RedTeamScore, IncidentReport, ServiceScore, ScoringTemplate])
def test_other_inspection_only_scores_cannot_be_deleted(client_with_rows, model):
    record = model.objects.get()
    prefix = f"admin:scoring_{record._meta.model_name}"
    assert client_with_rows.post(reverse(f"{prefix}_delete", args=[record.pk]), {"post": "yes"}).status_code == 403
    client_with_rows.post(
        reverse(f"{prefix}_changelist"),
        {"action": "delete_selected", "_selected_action": record.pk, "post": "yes"},
    )
    assert model.objects.filter(pk=record.pk).exists()


@pytest.mark.parametrize("bulk", [False, True])
def test_admin_can_delete_an_erroneous_inject_grade_and_logs_it(client_with_rows, admin_user, gold_team_user, bulk):
    record = InjectScore.objects.get()
    if bulk:
        url = reverse("admin:scoring_injectscore_changelist")
        payload = {"action": "delete_selected", "_selected_action": record.pk, "post": "yes"}
    else:
        url = reverse("admin:scoring_injectscore_delete", args=[record.pk])
        payload = {"post": "yes"}

    client_with_rows.force_login(gold_team_user)
    assert client_with_rows.post(url, payload).status_code == 403
    assert InjectScore.objects.filter(pk=record.pk).exists()

    client_with_rows.force_login(admin_user)
    assert client_with_rows.post(url, payload).status_code == 302
    assert not InjectScore.objects.filter(pk=record.pk).exists()
    assert LogEntry.objects.filter(
        user=admin_user,
        content_type__app_label="scoring",
        content_type__model="injectscore",
        object_id=str(record.pk),
        action_flag=DELETION,
    ).exists()
