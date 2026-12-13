from typing import cast

from django.contrib import messages
from django.contrib.auth.models import User
from django.core.paginator import Paginator
from django.db.models import F, Q, QuerySet
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods
from orange_team.models import OrangeAssignment, OrangeCheck
from orange_team.services import scoring_roster
from registration.locks import SCHOOL_LIST_BUSY

from core.auth_utils import require_permission
from core.utils import (
    bulk_approve,
    by_approval,
    by_team,
    chosen_team,
    list_filters,
    optional_int,
    requested_sort,
    team_numbers,
)
from team.models import Team

from ..models import OrangeTeamScore
from ..orange_scores import orange_score_rows


def orange_team_redirect(request: HttpRequest) -> HttpResponse:
    return redirect("orange_team:dashboard")


@require_permission("orange_team", error_message="Only Orange Team or Gold Team members can review checks")
def review_orange(request: HttpRequest) -> HttpResponse:
    filters, filtered = list_filters(request, {"status": "pending", "team": "", "check": "", "search": ""})

    published: QuerySet[OrangeAssignment] = OrangeAssignment.objects.published()
    adjustments = OrangeTeamScore.objects.all()
    available_checks = (
        OrangeCheck.objects.filter(Q(orange_scores__isnull=False) | Q(pk__in=published.values("orange_check_id")))
        .distinct()
        .order_by("title")
    )
    teams_with_scores = Team.objects.filter(Q(orange_team_scores__isnull=False) | Q(pk__in=published.values("team_id")))

    team = chosen_team(filters["team"])
    adjustments = by_team(by_approval(adjustments, filters["status"]), team)
    published = published.none() if filters["status"] == "pending" else by_team(published, team)

    if filters["check"]:
        if filters["check"] == "manual":
            adjustments = adjustments.filter(orange_check__isnull=True)
            published = published.none()
        elif (check_id := optional_int(filters["check"])) is not None:
            adjustments = adjustments.filter(orange_check_id=check_id)
            published = published.filter(orange_check_id=check_id)

    sort_by = requested_sort(request, ("submitted_at", "team__team_number", "points_awarded"), "-submitted_at")
    order = sort_by.replace("team__team_number", "team_number") or "-submitted_at"
    submitted = F("submitted_at")
    date_order = submitted.asc(nulls_last=True) if order == "submitted_at" else submitted.desc(nulls_last=True)
    ordering = (date_order,) if order in ("submitted_at", "-submitted_at") else (order, date_order)
    rows = orange_score_rows(adjustments, published, search=filters["search"]).order_by(*ordering, "source", "id")
    page_obj = Paginator(rows, 50).get_page(request.GET.get("page"))

    context = {
        "page_obj": page_obj,
        "has_pending": OrangeTeamScore.objects.filter(is_approved=False).exists(),
        "team_numbers": team_numbers(teams_with_scores, team),
        "chosen_team": team,
        "available_checks": available_checks,
        "filters": filters,
        "filtered": filtered,
        "sort_by": sort_by,
    }

    if request.headers.get("HX-Request"):
        return render(request, "scoring/partials/review_orange_table.html", context)

    return render(request, "scoring/review_orange.html", context)


@require_permission("orange_team", error_message="Only Orange Team or Gold Team members can approve checks")
@require_http_methods(["POST"])
def bulk_approve_orange_adjustments(request: HttpRequest) -> HttpResponse:
    with scoring_roster() as roster:
        if roster is None:
            messages.error(request, SCHOOL_LIST_BUSY)
            return redirect("scoring:review_orange")
        user = cast(User, request.user)
        return bulk_approve(
            request,
            field_name="adjustment_ids",
            queryset=OrangeTeamScore.objects.filter(is_approved=False),
            redirect_url="scoring:review_orange",
            item_label="check",
            on_item=lambda item: roster.approve_manual(item, user),
        )
