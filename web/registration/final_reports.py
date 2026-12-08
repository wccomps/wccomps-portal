"""Gold approval and bearer downloads of immutable, event-scoped final PDFs."""

import hashlib
import json
import uuid
from datetime import datetime, timedelta
from typing import cast

from django import forms
from django.conf import settings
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
from scoring.scorecard_pdf import render_scorecard_pdf
from scoring.snapshot import read_frozen_scorecard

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
UNREVOKED = models.Q(issued_at__isnull=False, revoked_at__isnull=True)


class FinalReportActionForm(forms.Form):
    action = forms.ChoiceField(choices=[(value, value) for value in ("prepare", "release", "revoke")])
    report_id = forms.RegexField(r"\A[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z", max_length=36, required=False)

    def clean(self) -> dict[str, object]:
        data = super().clean() or {}
        if data.get("action") in ("release", "revoke") and not data.get("report_id"):
            self.add_error("report_id", "Choose a final report on this page.")
        return data


class FinalReportGrantForm(forms.Form):
    grant = forms.CharField(min_length=76, max_length=76, strip=False)


def _downloadable(now: datetime) -> models.Q:
    return UNREVOKED & models.Q(expires_at__gt=now)


def _signer() -> Signer:
    return Signer(salt="registration.final-report.v1")


def _final_results() -> models.QuerySet[EventResult]:
    return EventResult.objects.filter(event__is_finalized=True, event__is_active=False)


def _snapshot_digest(result: EventResult) -> str:
    data = [
        result.event_id,
        result.school_id,
        result.event.name,
        result.school.name,
        result.team_number,
        result.rank,
        str(result.total_score),
        result.version,
        result.scorecard,
    ]
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _final_pdf(result: EventResult) -> bytes:
    try:
        score, context = read_frozen_scorecard(
            result.scorecard, result.version, result.team_number, result.school.name, result.rank, result.total_score
        )
    except ValueError:
        raise BadRequest("No valid frozen scorecard is available for this school.") from None
    stats = cast(dict[str, object], context["stats"])
    scaling = cast(dict[str, object], context["scaling"])
    stored_score = cast(dict[str, object], context["score"])
    services = cast(list[dict[str, object]], stats["service_stats"])
    injects = cast(list[dict[str, object]], stats["inject_stats"])
    orange = cast(list[dict[str, object]], context["orange_scores"])
    corrections = cast(list[dict[str, object]], stored_score.get("service_corrections", []))
    # Do not pass peer statistics, insights, or multi-team Red finding details to the school template.
    return render_scorecard_pdf(
        {
            "event_name": result.event.name,
            "school_name": result.school.name,
            "team_number": result.team_number,
            "rank": result.rank,
            "total": result.total_score,
            "components": [(label, score.components[key]) for label, key in SCORE_FIELDS],
            "services": [(row["name"], row["points"], row["sla_violations"]) for row in services],
            "injects": [(row["name"], row["points"], row.get("max_points"), row["feedback"]) for row in injects],
            "orange": [(row["description"], row["points_awarded"], row.get("max_points")) for row in orange],
            "scaling": [
                (label, scaling[f"{key}_weight"], scaling[f"{key}_raw"], scaling[f"{key}_modifier"])
                for label, key in (("Services", "service"), ("Injects", "inject"), ("Orange checks", "orange"))
            ],
            "corrections": [
                (
                    row["service_name"],
                    row["ruling"],
                    row["service_credit"],
                    row["service_modifier"],
                    row["sla_credit"],
                    row.get("full_void") is True,
                )
                for row in corrections
            ],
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


def _revoke(report: FinalReport, actor: str, now: datetime) -> None:
    report.revoked_at = now
    report.save(update_fields=["revoked_at"])
    _audit(report, actor, "final_report_revoked")


@never_cache
@require_GET
@require_permission("gold_team")
def event_reports(request: HttpRequest, event_id: int) -> HttpResponse:
    event = get_object_or_404(Event, pk=event_id, is_finalized=True, is_active=False)
    results = _final_results().filter(event=event).select_related("school").defer("scorecard")
    return render(request, "registration/events/final_reports.html", {"event": event, "results": results})


@transaction.atomic
def _change(request: HttpRequest, event_id: int, result_id: int) -> HttpResponse:
    form = FinalReportActionForm(request.POST)
    if not form.is_valid():
        raise BadRequest("Choose a final report action and, when required, a report on this page.")
    result = get_object_or_404(
        _final_results().select_for_update(of=("self",)).select_related("event", "school"),
        event_id=event_id,
        pk=result_id,
    )
    action = form.cleaned_data["action"]
    reports = result.final_reports
    actor = cast(User, request.user).username
    if action == "prepare":
        digest = _snapshot_digest(result)
        drafts = reports.filter(issued_at__isnull=True)
        if not drafts.filter(snapshot_digest=digest).exists():
            pdf = _final_pdf(result)
            drafts.delete()
            reports.create(snapshot_digest=digest, pdf=pdf)
        messages.success(request, "Open the preview and review the exact PDF before approving it.")
    else:
        report_id = uuid.UUID(form.cleaned_data["report_id"])
        now = timezone.now()
        if action == "release":
            draft = get_object_or_404(reports, pk=report_id, issued_at__isnull=True)
            if draft.snapshot_digest != _snapshot_digest(result):
                raise BadRequest("The frozen report changed. Prepare and review a new preview before approving.")
            previous = reports.filter(UNREVOKED).first()
            if previous is not None:
                _revoke(previous, actor, now)
            draft.issued_at, draft.expires_at = now, now + LIFETIME
            draft.save(update_fields=["issued_at", "expires_at"])
            _audit(draft, actor, "final_report_issued")
            messages.success(
                request, "Final PDF approved. Share the private link only with the verified school representative."
            )
        else:
            issued = get_object_or_404(reports, UNREVOKED, pk=report_id)
            _revoke(issued, actor, now)
            messages.success(request, "Private link revoked.")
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
    issued = reports.filter(UNREVOKED).first()
    link = ""
    if issued is not None and reports.filter(_downloadable(timezone.now()), pk=issued.pk).exists():
        landing = settings.BASE_URL.rstrip("/") + reverse("registration_final_report_download")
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


@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("grant")
@sensitive_variables("grant", "form")
def download_report(request: HttpRequest) -> HttpResponse:
    if request.method == "GET":
        return render(request, "registration/final_report_download.html")
    form = FinalReportGrantForm(request.POST)
    if not form.is_valid():
        raise Http404
    grant = form.cleaned_data["grant"]
    try:
        report_id = uuid.UUID(hex=_signer().unsign(grant))
    except BadSignature, ValueError:
        raise Http404 from None
    report = get_object_or_404(
        FinalReport,
        _downloadable(timezone.now()),
        pk=report_id,
        result__event__is_finalized=True,
        result__event__is_active=False,
    )
    return _pdf(report)
