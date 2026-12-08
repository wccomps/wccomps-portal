from decimal import Decimal

from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from registration.locks import try_school_list_read_lock
from registration.models import Event

from core.admin_views.places import SetupSection, setup_url
from core.auth_utils import has_permission, require_permission

from ..calculator import Standing, compute_standings, get_leaderboard, get_standing
from ..scorecard import build_scorecard_context
from ..scorecard_pdf import render_scorecard_pdf


def _heat_levels(values: list[Decimal], *, diverging: bool = False) -> list[int]:
    low, high = min(values), max(values)
    if diverging:
        # Zero is neutral, including when every team has the same penalty.
        extent = max(abs(low), abs(high))
        return [round(2 + 2 * value / extent) if extent else 2 for value in values]
    if low == high:
        return [2] * len(values)
    return [round(4 * (value - low) / (high - low)) for value in values]


def _school_names(scores: list[Standing]) -> dict[int, str]:
    if event := Event.objects.open():
        return dict(
            event.team_assignments.filter(team_id__in=[score.team.pk for score in scores]).values_list(
                "team_id", "school__name"
            )
        )
    return {score.team.pk: score.school_name for score in scores}


@require_permission(
    "gold_team",
    "white_team",
    "red_team",
    "ticketing_admin",
    "orange_team",
    "ticketing_support",
)
def leaderboard(request: HttpRequest) -> HttpResponse:
    """Restricted leaderboard view."""
    is_admin = has_permission(request.user, "admin")
    show_schools = is_admin and (
        request.GET.get("schools", "").lower() in ("1", "true", "yes")
        or request.GET.get("names", "").lower() in ("school", "schools")
    )
    schools = {}
    schools_available = False
    if is_admin:
        with transaction.atomic():
            schools_available = try_school_list_read_lock()
            scores = get_leaderboard()
            if schools_available and scores:
                schools = _school_names(scores)
    else:
        scores = get_leaderboard()
    heat = (
        {
            field: _heat_levels([getattr(score, field) for score in scores], diverging=field == "red_deductions")
            for field in ("service_points", "inject_points", "orange_points", "red_deductions", "total_score")
        }
        if scores
        else {}
    )
    rows = [
        {
            "score": score,
            "school": schools.get(score.team.pk),
            "heat": {field: levels[i] for field, levels in heat.items()},
        }
        for i, score in enumerate(scores)
    ]
    return render(
        request,
        "scoring/leaderboard.html",
        {
            "rows": rows,
            "show_schools": show_schools,
            "schools_available": schools_available,
            "is_admin": is_admin,
            "scoring_engine_url": setup_url(SetupSection.SCORING_ENGINE),
        },
    )


def _scorecard_context(team_number: int) -> dict[str, object]:
    standings = compute_standings()
    return build_scorecard_context(get_standing(team_number, standings), standings)


@require_permission(
    "gold_team",
    "white_team",
    "red_team",
    "ticketing_admin",
    "orange_team",
    "ticketing_support",
    error_message="Only authorized staff can view scorecards",
)
def scorecard(request: HttpRequest, team_number: int) -> HttpResponse:
    """Detailed scorecard for a single team."""
    from django.urls import reverse

    context = _scorecard_context(team_number)
    context["pdf_url"] = reverse("leaderboard_scorecard_pdf", args=[team_number])
    if has_permission(request.user, "gold_team") or has_permission(request.user, "admin"):
        context["email_url"] = reverse("scoring:email_scorecard", args=[team_number])
    return render(request, "scoring/scorecard.html", context)


@require_permission(
    "gold_team",
    "white_team",
    "red_team",
    "ticketing_admin",
    "orange_team",
    "ticketing_support",
    error_message="Only authorized staff can export scorecards",
)
def scorecard_pdf(request: HttpRequest, team_number: int) -> HttpResponse:
    context = _scorecard_context(team_number)
    pdf_bytes = render_scorecard_pdf(context, request=request)
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="team-{team_number:02d}-scorecard.pdf"'
    return response
