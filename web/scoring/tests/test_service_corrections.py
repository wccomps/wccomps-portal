import csv
import hashlib
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from quotient.client import TeamUptime, _service_export
from registration.services import close_out_problem, set_team_school
from registration.stage import event_stage
from registration.tests.shown import close_reviewed_event

from core.models import AuditLog, CompetitionConfig
from core.services.competition import run_competition
from scoring.calculator import compute_standings, get_standing
from scoring.models import ScoringTemplate, ServiceCorrection, ServiceCorrectionBatch, ServiceDetail, ServiceScore
from scoring.quotient_sync import sync_service_scores
from scoring.scorecard import build_scorecard_context
from scoring.service_corrections import MANIFEST_HEADER
from scoring.snapshot import context_from_snapshot
from team.models import Team

pytestmark = pytest.mark.django_db(transaction=True)
SERVICE = "Example-HTTPS"
RULING = "certificate-expiry-v1"


@pytest.fixture
def correction(current_event, tmp_path, request):
    CompetitionConfig.objects.update_or_create(pk=1, defaults={"applications_enabled": False})
    team, _ = Team.objects.update_or_create(team_number=7, defaults={"team_name": "Team 07", "is_active": True})
    set_team_school(team, "Example University", contact_email="coach@example.edu")
    ScoringTemplate.objects.create(inject_max=400)
    exports = _service_export(
        [
            {
                "team_id": 742,
                "team_name": "team07",
                "gross_points": 100,
                "total_sla_penalty": 5,
                "total_points": 95,
                "services": [
                    {
                        "service_name": SERVICE,
                        "service_points": 100,
                        "max_points": 400,
                        "sla_violations": 1,
                        "sla_penalty": 5,
                    },
                ],
            },
        ]
    )
    uptimes = [TeamUptime("team07", 7, {SERVICE: 0.5})]
    content = MANIFEST_HEADER + getattr(request, "param", b"742,4,5,9\n")
    manifest = tmp_path / "approved.csv"
    manifest.write_bytes(content)
    with (
        patch("scoring.quotient_sync.QuotientClient") as importer,
        patch("scoring.management.commands.service_correction.QuotientClient") as verifier,
    ):
        for client in (importer, verifier):
            client.return_value.get_service_export.return_value = exports
            client.return_value.get_uptimes.return_value = uptimes
        sync_service_scores()
        common = [
            "--event",
            str(current_event.pk),
            "--service",
            SERVICE,
            "--ruling",
            RULING,
            "--manifest-sha256",
            hashlib.sha256(content).hexdigest(),
        ]
        supplied = [*common, "--manifest", str(manifest)]
        output = StringIO()
        call_command("service_correction", "verify", *supplied, stdout=output)
        baseline = output.getvalue().partition("baseline_sha256=")[2].split()[0]
        apply = [*supplied, "--baseline-sha256", baseline, "--actor", "operator"]
        yield team, current_event, common, apply, importer.return_value, exports


def test_correction_is_audited_idempotent_sync_safe_and_revocable(correction):
    team, event, common, apply, importer, exports = correction
    before = {s.team.pk: s.total_score for s in compute_standings()}
    with pytest.raises(CommandError, match="Expected score or rank check failed"):
        call_command("service_correction", "apply", *apply, "--expect-composite", "10")
    assert not ServiceCorrectionBatch.objects.exists()
    assert not AuditLog.objects.filter(action="service_correction_applied").exists()

    for expected in ("applied", "already applied"):
        output = StringIO()
        call_command(
            "service_correction", "apply", *apply, "--expect-composite", "9", "--require-unchanged-ranks", stdout=output
        )
        assert output.getvalue().startswith(f"{expected} batch=")
    credit = ServiceCorrection.objects.get()
    assert (credit.team_id, credit.quotient_team_id) == (team.pk, 742)
    applied = AuditLog.objects.get(action="service_correction_applied", target_id=event.pk)
    assert (applied.admin_user, applied.details["composite"]) == ("operator", "9.00")
    with pytest.raises(CommandError, match="recorded batch outcome"):
        call_command("service_correction", "apply", *apply, "--expect-composite", "10")
    with pytest.raises(StopIteration) as stopped:
        next(run_competition(True, "operator"))
    assert "Revoke the active service correction" in stopped.value.value.error

    sync_service_scores()
    score = next(s for s in compute_standings() if s.team.pk == team.pk)
    assert score.total_score - before[team.pk] == Decimal(9)
    assert score.sla_penalties == 0
    updated_detail = replace(exports[0].services[0], service_points=101)
    importer.get_service_export.return_value = [
        replace(exports[0], gross_points=101, total_points=96, services=[updated_detail])
    ]
    with pytest.raises(ValueError, match="would change the baseline"):
        sync_service_scores()
    assert next(s for s in compute_standings() if s.team.pk == team.pk).total_score == score.total_score
    assert "Score sync conflicted" in close_out_problem(event_stage())
    importer.get_service_export.return_value = exports
    sync_service_scores()
    assert not close_out_problem(event_stage())
    ServiceDetail.objects.filter(team=team, service_name=SERVICE).update(points=99)
    assert "Reconcile before finalizing" in close_out_problem(event_stage())
    CompetitionConfig.objects.update(competition_start_time=timezone.now() + timedelta(hours=1))
    with pytest.raises(CommandError, match="Clear the pending competition start"):
        call_command("service_correction", "revoke", *common, "--actor", "operator")
    CompetitionConfig.objects.update(competition_start_time=None)

    for expected in ("revoked", "already revoked"):
        output = StringIO()
        call_command("service_correction", "revoke", *common, "--actor", "operator", stdout=output)
        assert output.getvalue().startswith(f"{expected} batch=")
    assert AuditLog.objects.get(action="service_correction_revoked", target_id=event.pk).admin_user == "operator"
    assert ServiceCorrection.objects.get().pk == credit.pk
    assert next(s for s in compute_standings() if s.team.pk == team.pk).total_score == before[team.pk]


def test_wrong_digest_and_ambiguous_mapping_do_not_apply(correction):
    _, _, _, apply, _, exports = correction
    manifest = Path(apply[apply.index("--manifest") + 1])
    approved = manifest.read_bytes()
    manifest.write_bytes(approved.replace(b",9", b",8"))
    with pytest.raises(CommandError, match="approved SHA256"):
        call_command("service_correction", "apply", *apply, "--expect-composite", "9")
    manifest.write_bytes(approved)
    exports.append(
        replace(
            exports[0],
            team_name="team08",
            team_number=8,
            services=[],
            gross_points=0,
            total_sla_penalty=0,
            total_points=0,
        )
    )
    with pytest.raises(CommandError, match="ambiguous Quotient team ID"):
        call_command("service_correction", "apply", *apply, "--expect-composite", "9")
    assert not ServiceCorrectionBatch.objects.exists()


def _export_with_new_maximum(importer, exports):
    corrected = replace(exports[0].services[0], max_points=250)
    other = replace(
        corrected, service_name="Example-DNS", service_points=0, max_points=350, sla_violations=0, sla_penalty=0
    )
    importer.get_service_export.return_value = [replace(exports[0], services=[corrected, other])]
    importer.get_uptimes.return_value = [TeamUptime("team07", 7, {SERVICE: 0.5, "Example-DNS": 0.25})]


@pytest.mark.parametrize(
    ("correction", "full_void", "credit", "composite", "scaled"),
    [
        pytest.param(b"742,4,5,9\n", False, 4, "13", "141.33", id="fixed-credit"),
        pytest.param(b"742,-100,5,-95\n", False, -100, "-195", "-66.67", id="fixed-exact-offset"),
        pytest.param(b"742,-100,5,-95\n", True, -100, "-195", "0", id="explicit-full-void"),
    ],
    indirect=["correction"],
)
def test_reimport_at_new_scale_keeps_the_approved_correction_policy(correction, full_void, credit, composite, scaled):
    team, event, _, apply, importer, exports = correction
    assert ScoringTemplate.objects.get().service_max == 400
    ScoringTemplate.objects.update(inject_max=800)  # The application-time service multiplier is 2.
    mode = ["--full-void"] if full_void else []
    call_command("service_correction", "apply", *apply, *mode, "--expect-composite", composite)
    batch = ServiceCorrectionBatch.objects.get()
    assert batch.full_void is full_void
    assert Decimal(batch.service_modifier) == 2

    _export_with_new_maximum(importer, exports)
    for _ in range(2):
        assert sync_service_scores() == {"total": 1}
        assert ScoringTemplate.objects.get().service_max == 600
        standings = compute_standings()
        score = get_standing(team.team_number, standings)
        live_modifier = Decimal(4) / 3
        assert score.scaling["service_modifier"] == live_modifier
        assert score.scaling["service_raw"] == 100
        assert score.sla_penalties == 0
        assert score.service_points == score.total_score == Decimal(scaled)
        assert score.rank == (None if full_void else 1)
        card = build_scorecard_context(score, standings)
        assert card["score"].service_corrections == [
            {
                "service_name": SERVICE,
                "ruling": RULING,
                "service_credit": credit,
                "sla_credit": 5,
                "service_modifier": live_modifier if full_void else Decimal(2),
                "full_void": full_void,
            }
        ]
        assert (card["service_total"], card["service_sla_total"]) == (100, 1)
    assert list(team.service_details.values_list("service_name", "points", "sla_violations", "uptime")) == [
        ("Example-DNS", 0, 0, Decimal("0.2500")),
        (SERVICE, 100, 1, Decimal("0.5000")),
    ]
    assert not close_out_problem(event_stage())
    batch.refresh_from_db()
    assert Decimal(batch.service_modifier) == 2
    assert ServiceCorrection.objects.get(batch=batch).service_credit == credit
    receipt = AuditLog.objects.get(action="service_correction_applied", target_id=event.pk)
    assert Decimal(receipt.details["composite"]) == Decimal(composite)


@pytest.mark.parametrize("correction", [b"742,-100,5,-95\n"], indirect=True)
def test_unclassified_exact_offset_holds_a_scale_changing_import_without_writing(correction):
    team, _, _, apply, importer, exports = correction
    ScoringTemplate.objects.update(inject_max=800)
    call_command("service_correction", "apply", *apply, "--expect-composite", "-195")
    # A pre-classification batch: the amounts alone could describe either policy.
    ServiceCorrectionBatch.objects.update(full_void=None)
    sync_service_scores()  # An unchanged scale is safe even when the policy is unknown.
    score = ServiceScore.objects.values().get(team=team)
    details = list(team.service_details.values())
    _export_with_new_maximum(importer, exports)

    with pytest.raises(ValueError, match="unclassified"):
        sync_service_scores()

    assert ServiceScore.objects.values().get(team=team) == score
    assert list(team.service_details.values()) == details
    assert ScoringTemplate.objects.get().service_max == 400
    assert get_standing(team.team_number, compute_standings()).total_score == 0
    batch = ServiceCorrectionBatch.objects.get()
    assert batch.full_void is None
    assert not batch.sync_conflict


def test_close_out_freezes_corrections_and_unaltered_service_history(correction):
    team, event, _, apply, _, _ = correction
    call_command("service_correction", "apply", *apply, "--expect-composite", "9")
    close_reviewed_event(event, "operator")
    result = event.results.get(team_number=team.team_number)
    assert result.total_score == Decimal(104)
    frozen = context_from_snapshot(result.scorecard)
    assert frozen["score"]["service_corrections"] == [
        {
            "service_name": SERVICE,
            "ruling": RULING,
            "service_credit": 4,
            "sla_credit": 5,
            "service_modifier": Decimal(1),
            "full_void": False,
        },
    ]
    service_detail = frozen["stats"]["service_stats"][0]
    assert (service_detail["points"], service_detail["sla_violations"]) == (Decimal(100), 1)
    with ZipFile(BytesIO(event.archive.close_out_data)) as archive:
        rows = csv.DictReader(StringIO(archive.read("final_scores.csv").decode()))
        row = next(row for row in rows if int(row["Team Number"]) == team.team_number)
        assert (row["Raw Service Credit"], row["SLA Credit"]) == ("4", "5")
    assert not next(s for s in compute_standings() if s.team.pk == team.pk).service_corrections


@pytest.mark.parametrize("correction", [b"742,-100,5,-95\n"], indirect=True)
def test_full_void_preserves_import_and_can_be_revoked(correction):
    team, event, common, apply, _, _ = correction
    assert ScoringTemplate.objects.get().service_max == 400
    args = [*apply, "--full-void", "--expect-composite", "-95"]
    with pytest.raises(CommandError, match="expected denominator"):
        call_command("service_correction", "apply", *args, "--expect-service-max", "401")
    assert not ServiceCorrectionBatch.objects.exists()
    call_command("service_correction", "apply", *args, "--expect-service-max", "400")
    adjusted = next(s for s in compute_standings() if s.team.pk == team.pk)
    assert adjusted.service_points == adjusted.sla_penalties == adjusted.total_score == 0
    assert ScoringTemplate.objects.get().service_max == 400
    detail = ServiceDetail.objects.get(team=team, service_name=SERVICE)
    assert (detail.points, detail.sla_violations) == (100, 1)
    receipt = AuditLog.objects.get(action="service_correction_applied", target_id=event.pk)
    assert receipt.details["service_credit"] == -100
    call_command("service_correction", "revoke", *common, "--actor", "operator")
    assert next(s for s in compute_standings() if s.team.pk == team.pk).total_score == 95


def test_full_void_rejects_credit_that_does_not_zero_both_source_components(correction):
    _, _, _, apply, _, _ = correction
    with pytest.raises(CommandError, match="A full void must remove all service points"):
        call_command("service_correction", "apply", *apply, "--full-void", "--expect-composite", "9")
    assert not ServiceCorrectionBatch.objects.exists()
