import io
import zipfile

from django.contrib import messages
from django.core.exceptions import BadRequest, ValidationError
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from registration.models import Event, EventTeamAssignment

from core.auth_utils import require_permission

from .. import export
from ..calculator import Standing, compute_standings, get_leaderboard
from ..dispatch import (
    DispatchConflictError,
    DispatchOverview,
    delivery_action,
    dispatch_overview,
    legacy_delivered_recipients,
    queue_unsent,
    resume_dispatch,
)
from ..forms import ScorecardDeliveryActionForm, ScorecardDispatchForm, ScorecardResumeForm
from ..models import ScorecardAttempt, ScorecardDelivery
from ..scorecard import ScorecardPeerContext, build_peer_context, build_scorecard_context
from ..scorecard_pdf import render_scorecard_pdf


@require_permission("gold_team", error_message="Only Gold Team members can access this")
def export_index(request: HttpRequest) -> HttpResponse:
    return render(request, "scoring/export_index.html")


@require_permission("gold_team", error_message="Only Gold Team members can access this")
def export_dataset(request: HttpRequest, dataset: str) -> HttpResponse:
    return export.export_dataset(dataset, request.GET.get("format", "csv").lower())


@require_permission("gold_team", error_message="Only Gold Team members can access this")
def export_all(request: HttpRequest) -> HttpResponse:
    return export.export_all_zip()


@require_permission("gold_team", error_message="Only Gold Team members can access this")
def export_scorecards(request: HttpRequest) -> HttpResponse:
    standings = compute_standings()
    peer_context = build_peer_context(standings)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for score in get_leaderboard(standings):
            zf.writestr(
                f"team-{score.team.team_number:02d}-scorecard.pdf",
                _generate_team_pdf(score, standings, request, peer_context=peer_context),
            )

    timestamp = timezone.now().strftime("%Y%m%d-%H%M%S")
    response = HttpResponse(buf.getvalue(), content_type="application/zip")
    response["Content-Disposition"] = f'attachment; filename="scorecards-{timestamp}.zip"'
    return response


def _generate_team_pdf(
    score: Standing,
    standings: list[Standing],
    request: HttpRequest,
    peer_context: ScorecardPeerContext | None = None,
) -> bytes:
    return render_scorecard_pdf(build_scorecard_context(score, standings, peer_context=peer_context), request=request)


def _dispatch_context(overview: DispatchOverview) -> dict[str, object]:
    can_edit_advisory = overview.live and (
        # Keep drafts through polling while a submission is being settled.
        overview.processing
        or any(
            (not row.has_capture and (row.bulk_address_keys or any(recipient.can_send for recipient in row.recipients)))
            or any(recipient.can_send_current for recipient in row.recipients)
            for row in overview.rows
        )
    )
    return {
        "overview": overview,
        "can_queue": any(row.bulk_address_keys for row in overview.rows),
        "dispatch_form": ScorecardDispatchForm() if can_edit_advisory else None,
    }


def _overview_for_event(event_id: int | None) -> DispatchOverview:
    overview = dispatch_overview(event_id)
    if event_id is not None and (overview.event is None or overview.event.pk != event_id):
        raise Http404("No such event.")
    return overview


def _open_assignments(team_number: int) -> QuerySet[EventTeamAssignment]:
    return EventTeamAssignment.objects.filter(event__is_active=True, team__team_number=team_number)


def _has_delivery_row(event_id: int, team_number: int, school_id: int) -> bool:
    return (
        _open_assignments(team_number).filter(event_id=event_id, school_id=school_id).exists()
        or ScorecardDelivery.objects.filter(
            dispatch__event_id=event_id, team_number=team_number, school_id=school_id
        ).exists()
    )


@require_permission("gold_team")
@require_GET
@never_cache
def email_scorecards(request: HttpRequest, event_id: int | None = None) -> HttpResponse:
    overview = _overview_for_event(event_id)
    context = _dispatch_context(overview)
    if event_id is None:
        attempts = ScorecardAttempt.objects.filter(recipient__delivery__dispatch__event_id=OuterRef("pk"))
        earlier = legacy_delivered_recipients().filter(delivery__dispatch__event_id=OuterRef("pk"))
        context["past_events"] = Event.objects.filter(
            Q(is_finalized=True) | Exists(attempts) | Exists(earlier), is_active=False
        ).order_by("-date", "-pk")
        context["landing"] = True
    return render(request, "scoring/email_scorecards_confirm.html", context)


@require_permission("gold_team")
@require_GET
@never_cache
def email_scorecard(
    request: HttpRequest, team_number: int, event_id: int | None = None, school_id: int | None = None
) -> HttpResponse:
    if event_id is None:
        if target := _open_assignments(team_number).values_list("event_id", "school_id").first():
            return _delivery_redirect(target[0], team_number, target[1])
        messages.error(request, f"Team {team_number} has no school assigned for scorecard delivery.")
        return redirect("leaderboard_scorecard", team_number=team_number)
    if school_id is None or not _has_delivery_row(event_id, team_number, school_id):
        raise Http404("No school delivery history for this team assignment.")
    return _delivery_redirect(event_id, team_number, school_id)


@require_permission("gold_team")
@require_GET
@never_cache
def scorecard_delivery_status(request: HttpRequest, event_id: int) -> HttpResponse:
    overview = _overview_for_event(event_id)
    return render(request, "scoring/_scorecard_dispatch_status.html", _dispatch_context(overview))


def _delivery_redirect(
    event_id: int | None, team_number: int | None = None, school_id: int | None = None
) -> HttpResponse:
    if event_id is None:
        return redirect("scoring:email_scorecards")
    if team_number is not None and school_id is not None:
        fragment = f"team-{team_number}-school-{school_id}"
        return redirect(reverse("scoring:event_scorecard_delivery", args=[event_id], fragment=fragment))
    return redirect("scoring:event_scorecard_delivery", event_id)


def _refused_delivery(
    event_id: int | None, team_number: int | None = None, school_id: int | None = None
) -> HttpResponse:
    if event_id is not None and Event.objects.filter(pk=event_id).exists():
        if team_number is not None and school_id is not None and _has_delivery_row(event_id, team_number, school_id):
            return _delivery_redirect(event_id, team_number, school_id)
        return _delivery_redirect(event_id)
    return _delivery_redirect(None)


@require_permission("gold_team")
@require_POST
def queue_scorecard_delivery(
    request: HttpRequest, team_number: int | None = None, school_id: int | None = None
) -> HttpResponse:
    form = ScorecardDispatchForm(request.POST)
    if not form.is_valid():
        raise BadRequest("Confirm the recipients before queuing scorecards.")
    event_id = form.cleaned_data["event_id"]
    if form.cleaned_data["school_id"] is not None and form.cleaned_data["school_id"] != school_id:
        raise BadRequest("Confirm whether to queue for one school or the whole event.")
    try:
        queued = queue_unsent(
            event_id=event_id,
            roster_token=form.cleaned_data["roster_token"],
            actor=request.user.get_username(),
            custom_message=form.cleaned_data["custom_message"],
            team_school=(team_number, school_id) if team_number is not None and school_id is not None else None,
            confirm_legacy=form.cleaned_data["confirm_legacy"],
        )
    except DispatchConflictError as exc:
        messages.error(request, str(exc))
        return _refused_delivery(event_id, team_number, school_id)
    except ValidationError:
        messages.error(request, "The advisory message contains an unsupported character.")
        return _refused_delivery(event_id, team_number, school_id)
    if queued:
        messages.success(request, f"Queued scorecard delivery for {queued} team(s).")
    else:
        messages.info(request, "No scorecards eligible for safe bulk delivery.")
    return _delivery_redirect(event_id, team_number, school_id)


@require_permission("gold_team")
@require_POST
def scorecard_delivery_action(request: HttpRequest, team_number: int) -> HttpResponse:
    form = ScorecardDeliveryActionForm(request.POST)
    valid = form.is_valid()
    event_id = form.cleaned_data.get("event_id")
    school_id = form.cleaned_data.get("school_id")
    if not valid:
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, str(error))
        return _refused_delivery(event_id, team_number, school_id)
    try:
        delivery_action(team_number=team_number, actor=request.user.get_username(), **form.cleaned_data)
    except DispatchConflictError as exc:
        messages.error(request, str(exc))
        return _refused_delivery(event_id, team_number, school_id)
    except ValidationError as exc:
        for error in exc.messages:
            messages.error(request, error)
        return _refused_delivery(event_id, team_number, school_id)
    else:
        action = form.cleaned_data["action"]
        if action in {"send", "resend"}:
            messages.success(request, "Queued scorecard delivery.")
        elif action == "send_current":
            messages.success(request, "Queued the current scorecard for delivery.")
        elif action == "cancel_paused":
            messages.success(request, "Paused delivery canceled. No email was sent by this action.")
        elif action.startswith("reconcile_"):
            messages.success(request, "Submission outcome recorded. No email was sent by this action.")
        else:
            messages.success(request, "Scorecard delivery addresses updated.")
    return _delivery_redirect(event_id, team_number, school_id)


@require_permission("gold_team")
@require_POST
def resume_scorecard_delivery(request: HttpRequest) -> HttpResponse:
    form = ScorecardResumeForm(request.POST)
    if not form.is_valid():
        raise BadRequest("Confirm before resuming scorecard delivery.")
    try:
        queued = resume_dispatch(event_id=form.cleaned_data["event_id"], revision=form.cleaned_data["revision"])
    except DispatchConflictError as exc:
        messages.error(request, str(exc))
        return _refused_delivery(form.cleaned_data["event_id"])
    else:
        if queued:
            messages.success(request, f"Resumed scorecard delivery for {queued} team(s).")
        else:
            messages.success(request, "Pause cleared. There were no paused deliveries to resume.")
    return _delivery_redirect(form.cleaned_data["event_id"])
