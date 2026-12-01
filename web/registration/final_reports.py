"""Gold approval and bearer downloads of immutable, event-scoped final PDFs."""

import hashlib
import json
import uuid
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import cast

from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import BadRequest
from django.core.signing import BadSignature, Signer
from django.db import models, transaction
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_GET, require_http_methods
from scoring.snapshot import SNAPSHOT_VERSION, context_from_snapshot
from scoring.views.export import render_scorecard_pdf

from core.auth_utils import require_permission
from core.models import AuditLog

from .models import Event, EventResult, FinalReport

LIFETIME = timedelta(days=14)
SCORE_FIELDS = (
    ("Services", "service_points"),
    ("Injects", "inject_points"),
    ("Orange checks", "orange_points"),
    ("Red deductions", "red_deductions"),
    ("SLA penalties", "sla_penalties"),
    ("Incident recovery", "incident_recovery_points"),
    ("Adjustments", "point_adjustments"),
)


def _signer() -> Signer:
    return Signer(salt="registration.final-report.v1")


def _final_results() -> models.QuerySet[EventResult]:
    return EventResult.objects.filter(event__is_finalized=True, event__is_active=False)


def _snapshot_digest(result: EventResult) -> str:
    data = [
        result.event_id,
        result.school_id,
        result.team_number,
        result.rank,
        str(result.total_score),
        result.version,
        result.scorecard,
    ]
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _rows(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise ValueError
    return value


def _final_pdf(result: EventResult) -> bytes:
    if result.version != SNAPSHOT_VERSION:
        raise BadRequest("This frozen scorecard format cannot be used for a final report.")
    try:
        context = context_from_snapshot(result.scorecard)
        score = context["score"]
        team = context["team"]
        stats = context["stats"]
        if not isinstance(score, dict) or not isinstance(team, dict) or not isinstance(stats, dict):
            raise ValueError
        if (
            team["team_number"] != result.team_number
            or score["rank"] != result.rank
            or Decimal(score["total_score"]) != result.total_score
        ):
            raise ValueError
        components = [(label, Decimal(score[key])) for label, key in SCORE_FIELDS]
        if not all(value.is_finite() for _, value in components):
            raise ValueError
        services = [(row["name"], row["points"], row["sla_violations"]) for row in _rows(stats["service_stats"])]
        injects = [(row["name"], row["points"], row["feedback"]) for row in _rows(stats["inject_stats"])]
        orange = [
            (row["description"], row["points_awarded"], row.get("max_points"))
            for row in _rows(context["orange_scores"])
        ]
    except KeyError, TypeError, ValueError, InvalidOperation, RecursionError:
        raise BadRequest("No valid frozen scorecard is available for this school.") from None
    # Do not pass peer statistics, insights, or multi-team Red finding details to the school template.
    return render_scorecard_pdf(
        {
            "event_name": result.event.name,
            "school_name": result.school.name,
            "team_number": result.team_number,
            "rank": result.rank,
            "total": result.total_score,
            "components": components,
            "services": services,
            "injects": injects,
            "orange": orange,
        },
        template="registration/events/final_report_print.html",
    )


def _pdf(report: FinalReport) -> HttpResponse:
    return HttpResponse(
        bytes(report.pdf),
        content_type="application/pdf",
        headers={
            "Content-Disposition": 'attachment; filename="final-scorecard.pdf"',
            "X-Content-Type-Options": "nosniff",
        },
    )


def _audit(report: FinalReport, actor: str, action: str) -> None:
    AuditLog.objects.create(
        action=action,
        admin_user=actor,
        target_entity="event",
        target_id=report.result.event_id,
        details={
            "school_id": report.result.school_id,
            "report_id": str(report.pk),
            "pdf_sha256": hashlib.sha256(report.pdf).hexdigest(),
        },
    )


@never_cache
@require_GET
@require_permission("gold_team")
def event_reports(request: HttpRequest, event_id: int) -> HttpResponse:
    event = get_object_or_404(Event, pk=event_id, is_finalized=True, is_active=False)
    results = _final_results().filter(event=event).select_related("school").defer("scorecard")
    return render(request, "registration/events/final_reports.html", {"event": event, "results": results})


@transaction.atomic
def _change(request: HttpRequest, event_id: int, result_id: int) -> HttpResponse:
    result = get_object_or_404(
        _final_results().select_for_update(of=("self",)).select_related("event", "school"),
        event_id=event_id,
        pk=result_id,
    )
    action = request.POST.get("action")
    reports = result.final_reports
    actor = cast(User, request.user).username
    if action == "prepare":
        digest = _snapshot_digest(result)
        previous = reports.filter(issued_at__isnull=True).only("snapshot_digest").first()
        if previous is None or previous.snapshot_digest != digest:
            pdf = _final_pdf(result)
            if not pdf.startswith(b"%PDF-"):
                raise BadRequest("The final PDF could not be generated.")
            reports.filter(issued_at__isnull=True).delete()
            reports.create(snapshot_digest=digest, pdf=pdf)
        messages.success(request, "Open the preview and review the exact PDF before approving it.")
    elif action in {"release", "revoke"}:
        try:
            report_id = uuid.UUID(request.POST.get("report_id", ""))
        except ValueError:
            raise BadRequest("Choose a final report on this page.") from None
        if action == "release":
            draft = get_object_or_404(reports, pk=report_id, issued_at__isnull=True)
            if draft.snapshot_digest != _snapshot_digest(result):
                raise BadRequest("The frozen report changed. Prepare and review a new preview before approving.")
            now = timezone.now()
            previous = reports.filter(issued_at__isnull=False, revoked_at__isnull=True).first()
            if previous is not None:
                previous.revoked_at = now
                previous.save(update_fields=["revoked_at"])
                _audit(previous, actor, "final_report_revoked")
            draft.issued_at, draft.expires_at = now, now + LIFETIME
            draft.save(update_fields=["issued_at", "expires_at"])
            _audit(draft, actor, "final_report_issued")
            messages.success(
                request, "Final PDF approved. Share the private link only with the verified school representative."
            )
        else:
            issued = get_object_or_404(reports, pk=report_id, issued_at__isnull=False, revoked_at__isnull=True)
            issued.revoked_at = timezone.now()
            issued.save(update_fields=["revoked_at"])
            _audit(issued, actor, "final_report_revoked")
            messages.success(request, "Private link revoked.")
    else:
        raise BadRequest("Choose a final report action.")
    return redirect("registration_final_report_manage", event_id=event_id, result_id=result_id)


@never_cache
@require_http_methods(["GET", "POST"])
@require_permission("gold_team")
@sensitive_variables("link")
def manage_report(request: HttpRequest, event_id: int, result_id: int) -> HttpResponse:
    if request.method == "POST":
        return _change(request, event_id, result_id)
    result = get_object_or_404(
        _final_results().select_related("event", "school").defer("scorecard"), pk=result_id, event_id=event_id
    )
    reports = result.final_reports.defer("pdf").order_by("-issued_at")
    draft = reports.filter(issued_at__isnull=True).first()
    issued = reports.filter(issued_at__isnull=False, revoked_at__isnull=True).first()
    link = ""
    if issued is not None and issued.expires_at is not None and issued.expires_at > timezone.now():
        landing = request.build_absolute_uri(reverse("registration_final_report_download"))
        link = f"{landing}#{_signer().sign(issued.pk.hex)}"
    response = render(
        request,
        "registration/events/final_report_manage.html",
        {
            "result": result,
            "draft": draft,
            "issued": issued,
            "link": link,
            "history": reports.filter(issued_at__isnull=False),
        },
    )
    response["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    )
    return response


@never_cache
@require_GET
@require_permission("gold_team")
def preview_report(request: HttpRequest, event_id: int, result_id: int, report_id: uuid.UUID) -> HttpResponse:
    report = get_object_or_404(
        FinalReport, pk=report_id, result__in=_final_results().filter(pk=result_id, event_id=event_id)
    )
    return _pdf(report)


@never_cache
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("grant")
@sensitive_variables("grant")
def download_report(request: HttpRequest) -> HttpResponse:
    if request.method == "GET":
        return render(request, "registration/final_report_download.html")
    grant = request.POST.get("grant", "")
    if len(grant) != 76:
        raise Http404
    try:
        report_id = uuid.UUID(hex=_signer().unsign(grant))
    except BadSignature, ValueError:
        raise Http404 from None
    report = get_object_or_404(
        FinalReport,
        pk=report_id,
        issued_at__isnull=False,
        revoked_at__isnull=True,
        expires_at__gt=timezone.now(),
        result__event__is_finalized=True,
        result__event__is_active=False,
    )
    return _pdf(report)
