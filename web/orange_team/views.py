import json
from collections import defaultdict
from datetime import timedelta
from typing import cast

from django import forms
from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import BadRequest, ValidationError
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST
from registration.locks import SCHOOL_LIST_BUSY

from core.auth_utils import has_permission, require_permission
from core.csv_export import csv_writer
from core.errors import json_endpoint
from core.stored_files import UploadError, read_screenshots
from core.utils import bulk_approve, by_team, chosen_team, list_filters, requested_sort, stable_order, team_numbers
from orange_team.forms import (
    MAX_FOLLOW_UP_MINUTES,
    AssignmentRejectForm,
    CriterionInput,
    CriterionRow,
    FollowUpForm,
    OrangeCheckForm,
    ReassignForm,
    SubmitScoreForm,
    criterion_rows,
    extract_criteria,
)
from orange_team.models import (
    MAX_POINTS,
    Action,
    OrangeAssignment,
    OrangeAssignmentQuerySet,
    OrangeAssignmentResult,
    OrangeAssignmentScreenshot,
    OrangeCheck,
    OrangeCheckCriterion,
    OrangeCheckIn,
    OrangeFollowUp,
    check_worth,
    scores_total_problem,
)
from orange_team.services import (
    auto_assign_check,
    rebalance_unstarted,
    scoring_roster,
    update_check_criteria,
)
from team.models import Team


def _form_errors(form: forms.Form) -> str:
    """The form's errors as one message, each naming its field."""
    lines: list[str] = []
    for name, errors in form.errors.items():
        field = form.fields.get(name)
        prefix = f"{field.label or name.replace('_', ' ').capitalize()}: " if field is not None else ""
        lines += [f"{prefix}{error}" for error in errors]
    return " ".join(lines)


def _checks_with_max_score() -> Prefetch[str]:
    return Prefetch("orange_check", queryset=OrangeCheck.objects.with_max_score())


@require_permission("orange_team", "orange_team_lead", error_message="Only Orange Team members can access this page")
def dashboard(request: HttpRequest) -> HttpResponse:
    user = cast(User, request.user)
    filters, filtered = list_filters(request, {"status": ""})

    active_checkin = OrangeCheckIn.objects.filter(user=user, is_active=True).first()

    assignments_qs = OrangeAssignment.objects.filter(user=user).unfinished()
    if filters["status"] == "unsubmitted":
        assignments_qs = assignments_qs.exclude(status__in=OrangeAssignment.SCORED_STATUSES)
    elif filters["status"] in OrangeAssignment.DASHBOARD_STATUSES:
        assignments_qs = assignments_qs.filter(status=filters["status"])

    my_assignments = list(
        assignments_qs.select_related("team")
        .prefetch_related(_checks_with_max_score(), "results__criterion", "screenshots")
        .order_by("orange_check__scheduled_at", "orange_check__title", "team__team_number")
    )
    for assignment in my_assignments:
        # Which scoring UI to show — criteria rubric vs a single score — from the
        # already-prefetched results, so this stays one query.
        assignment.has_criteria = len(assignment.results.all()) > 0  # type: ignore[attr-defined]

    followups = OrangeFollowUp.objects.filter(user=user, dismissed=False).select_related(
        "assignment__orange_check", "assignment__team"
    )

    is_lead = has_permission(user, "orange_team_lead")
    context: dict[str, object] = {
        "active_checkin": active_checkin,
        "assignments": my_assignments,
        "dashboard_statuses": OrangeAssignment.DASHBOARD_STATUSES,
        "filters": filters,
        "filtered": filtered,
        "followups": followups,
        "is_lead": is_lead,
        "max_follow_up_minutes": MAX_FOLLOW_UP_MINUTES,
    }

    if request.headers.get("HX-Request"):
        return render(request, "orange_team/dashboard_table.html", context)

    return render(request, "orange_team/dashboard.html", context)


@require_permission("orange_team", "orange_team_lead", error_message="Only Orange Team members can access this page")
@require_POST
def toggle_checkin(request: HttpRequest) -> HttpResponse:
    OrangeCheckIn.toggle(cast(User, request.user))
    return redirect("orange_team:dashboard")


@require_permission("orange_team_lead", error_message="Only leads can manage check-ins")
@require_POST
def admin_toggle_checkin(request: HttpRequest, user_id: int) -> HttpResponse:
    """Toggle check-in/out for another user (lead only)."""
    target_user = get_object_or_404(User, pk=user_id)
    OrangeCheckIn.toggle(target_user)
    return redirect("orange_team:check_list")


@require_permission("orange_team_lead", error_message="Only leads can review assignments")
def review_queue(request: HttpRequest) -> HttpResponse:
    filters, filtered = list_filters(request, {"status": "", "team": "", "search": ""})
    base_assignments = OrangeAssignment.objects.filter(status__in=OrangeAssignment.REVIEW_STATUSES)
    team = chosen_team(filters["team"])
    review_assignments = by_team(
        base_assignments.select_related("team", "user").prefetch_related(_checks_with_max_score(), "screenshots"),
        team,
    )

    if filters["status"] in OrangeAssignment.REVIEW_STATUSES:
        review_assignments = review_assignments.filter(status=filters["status"])
    if search := filters["search"]:
        review_assignments = review_assignments.filter(
            Q(orange_check__title__icontains=search) | Q(user__username__icontains=search)
        )

    sort_by = requested_sort(
        request,
        ("orange_check__title", "team__team_number", "user__username", "score", "status"),
        "-submitted_at",
    )
    review_assignments = stable_order(review_assignments, sort_by)

    context = {
        "review_assignments": review_assignments,
        "has_approvable": base_assignments.filter(status__in=OrangeAssignment.APPROVABLE_STATUSES).exists(),
        "team_numbers": team_numbers(Team.objects.filter(orange_assignments__in=base_assignments), team),
        "chosen_team": team,
        "filters": filters,
        "filtered": filtered,
        "sort_by": sort_by,
        "is_lead": True,
    }

    if request.headers.get("HX-Request"):
        return render(request, "orange_team/review_table.html", context)

    return render(request, "orange_team/review.html", context)


@require_permission("orange_team_lead", error_message="Only leads can manage checks")
def check_list(request: HttpRequest) -> HttpResponse:
    now = timezone.now()
    filters, filtered = list_filters(request, {"status": "", "search": ""})
    checks_qs = (
        OrangeCheck.objects.with_max_score()
        .annotate(
            team_total=Count("assignments", distinct=True),
            scored_count=Count(
                "assignments",
                filter=Q(assignments__status__in=OrangeAssignment.SCORED_STATUSES),
                distinct=True,
            ),
        )
        .select_related("created_by")
    )
    if search := filters["search"]:
        checks_qs = checks_qs.filter(Q(title__icontains=search) | Q(description__icontains=search))

    sort_by = requested_sort(
        request,
        ("title", "scheduled_at", "scored_count"),
        "scheduled_at",
    )
    checks = list(stable_order(checks_qs, sort_by))
    if filters["status"] in OrangeCheck.WINDOW_STATES:
        checks = [c for c in checks if c.state_at(now) == filters["status"]]

    checkins = list(OrangeCheckIn.objects.filter(is_active=True).select_related("user").order_by("checked_in_at"))
    by_user: dict[int, list[OrangeAssignment]] = defaultdict(list)
    for assignment in (
        OrangeAssignment.objects.filter(user_id__in=[ci.user_id for ci in checkins])
        .unfinished()
        .select_related("orange_check", "team")
    ):
        by_user[assignment.user_id].append(assignment)
    volunteers = []
    for checkin in checkins:
        mine = by_user.get(checkin.user_id, [])
        current = next((a for a in mine if a.orange_check.is_open(now)), None)
        upcoming = sorted(
            (a for a in mine if a.orange_check.is_upcoming(now)),
            key=lambda a: a.orange_check.scheduled_at or now,
        )
        volunteers.append(
            {
                "user": checkin.user,
                "checkin": checkin,
                "open_count": len(mine),
                "current_task": current,
                "next_task": upcoming[0] if upcoming else None,
            }
        )

    context = {
        "checks": checks,
        "volunteers": volunteers,
        "window_states": OrangeCheck.WINDOW_STATES,
        "filters": filters,
        "filtered": filtered,
        "sort_by": sort_by,
        "is_lead": True,
    }

    if request.headers.get("HX-Request"):
        return render(request, "orange_team/check_list_table.html", context)

    return render(request, "orange_team/check_list.html", context)


@require_permission("orange_team_lead", error_message="Only leads can manage checks")
@require_POST
def auto_assign_all(request: HttpRequest) -> HttpResponse:
    now = timezone.now()
    # Every scheduled check that isn't closed yet — skips drafts (no schedule) and past windows.
    checks = [
        check
        for check in OrangeCheck.objects.filter(scheduled_at__isnull=False).order_by("scheduled_at", "created_at")
        if not check.is_closed(now)
    ]
    users = list(User.objects.filter(orange_checkins__is_active=True).distinct())
    teams = list(Team.objects.filter(is_active=True).order_by("team_number"))
    total = sum(auto_assign_check(check, users, teams) for check in checks)
    messages.success(request, f"Auto-assigned {total} team checks across {len(users)} volunteers.")
    return redirect("orange_team:check_list")


@require_permission("orange_team_lead", error_message="Only leads can manage checks")
def check_create(request: HttpRequest) -> HttpResponse:
    if request.method != "POST":
        return _check_page(request, None, OrangeCheckForm(), [])
    form, criteria = _posted_check(request, None)
    if criteria is None:
        return _check_page(request, None, form, criterion_rows(request.POST))

    user = cast(User, request.user)
    with transaction.atomic():
        orange_check = OrangeCheck.objects.create(**form.model_fields(), created_by=user)
        for c in criteria:
            OrangeCheckCriterion.objects.create(
                orange_check=orange_check,
                label=c["label"],
                points=c["points"],
                criterion_type=c["criterion_type"],
                sort_order=c["sort_order"],
            )

    messages.success(request, f"Check '{orange_check.title}' created with {len(criteria)} criteria.")
    return redirect("orange_team:check_list")


@require_permission("orange_team_lead", error_message="Only leads can manage checks")
def check_detail(request: HttpRequest, check_id: int) -> HttpResponse:
    orange_check = get_object_or_404(
        OrangeCheck.objects.with_max_score().prefetch_related(
            "criteria", "assignments__user", "assignments__team", "assignments__screenshots"
        ),
        pk=check_id,
    )
    return render(
        request,
        "orange_team/check_detail.html",
        {
            "orange_check": orange_check,
            "is_lead": True,
        },
    )


@require_permission("orange_team_lead", error_message="Only leads can manage checks")
def check_edit(request: HttpRequest, check_id: int) -> HttpResponse:
    orange_check = get_object_or_404(OrangeCheck, pk=check_id)
    if request.method != "POST":
        shown = [
            CriterionRow(id=str(c.pk), label=c.label, points=str(c.points), criterion_type=c.criterion_type)
            for c in orange_check.criteria.all()
        ]
        return _check_page(request, orange_check, OrangeCheckForm.for_check(orange_check), shown)
    form, criteria = _posted_check(request, orange_check)
    if criteria is None:
        # Show what was posted, rubric included: a page without the rows would save an empty rubric next time
        return _check_page(request, orange_check, form, criterion_rows(request.POST))

    if problem := update_check_criteria(orange_check, criteria, form.model_fields()):
        form.add_error(None, problem)
        return _check_page(request, orange_check, form, criterion_rows(request.POST))

    messages.success(request, f"Check '{orange_check.title}' updated.")
    return redirect("orange_team:check_detail", check_id=orange_check.pk)


def _posted_check(
    request: HttpRequest, orange_check: OrangeCheck | None
) -> tuple[OrangeCheckForm, list[CriterionInput] | None]:
    """The bound form and its rubric, or None when either is invalid; rubric and point-total problems become the
    form's errors."""
    form = OrangeCheckForm(request.POST)
    valid = form.is_valid()
    try:
        criteria = extract_criteria(request.POST)
    except ValidationError as refused:
        form.add_error(None, refused)
        return form, None
    worth = check_worth([c["points"] for c in criteria], form.cleaned_data.get("max_points") or 0)
    if valid and (problem := scores_total_problem(orange_check.pk if orange_check else None, worth)):
        form.add_error(None, problem)
    return form, criteria if form.is_valid() else None


def _check_page(
    request: HttpRequest, orange_check: OrangeCheck | None, form: OrangeCheckForm, criteria: list[CriterionRow]
) -> HttpResponse:
    return render(
        request,
        "orange_team/check_form.html",
        {
            "mode": "create" if orange_check is None else "edit",
            "orange_check": orange_check,
            "form": form,
            "criteria": criteria,
            "criterion_types": OrangeCheckCriterion.CriterionType.choices,
            "max_points": MAX_POINTS,
            "is_lead": True,
        },
    )


@require_permission("orange_team_lead", error_message="Only leads can manage checks")
@require_POST
def check_duplicate(request: HttpRequest, check_id: int) -> HttpResponse:
    original = get_object_or_404(OrangeCheck.objects.prefetch_related("criteria"), pk=check_id)
    criteria = list(original.criteria.all())
    worth = check_worth([c.points for c in criteria], original.max_points)
    if problem := scores_total_problem(None, worth):
        messages.error(request, problem)
        return redirect("orange_team:check_detail", check_id=check_id)
    user = cast(User, request.user)
    suffix = " (copy)"
    title = f"{original.title[: 200 - len(suffix)]}{suffix}"
    with transaction.atomic():
        new_check = OrangeCheck.objects.create(
            title=title,
            description=original.description,
            max_points=original.max_points,
            time_limit=original.time_limit,
            created_by=user,
        )
        for criterion in criteria:
            OrangeCheckCriterion.objects.create(
                orange_check=new_check,
                label=criterion.label,
                points=criterion.points,
                criterion_type=criterion.criterion_type,
                sort_order=criterion.sort_order,
            )
    messages.success(request, f"Duplicated '{original.title}' as new draft.")
    return redirect("orange_team:check_detail", check_id=new_check.pk)


@require_permission("orange_team_lead", error_message="Only leads can manage checks")
@require_POST
def check_delete(request: HttpRequest, check_id: int) -> HttpResponse:
    with transaction.atomic():
        orange_check = get_object_or_404(OrangeCheck.objects.select_for_update(), pk=check_id)
        list(orange_check.assignments.select_for_update().order_by("pk"))
        title = orange_check.title
        orange_check.delete()
    messages.success(request, f"Deleted check '{title}'.")
    return redirect("orange_team:check_list")


@require_permission("orange_team_lead", error_message="Only leads can manage checks")
def check_assign(request: HttpRequest, check_id: int) -> HttpResponse:
    """Show the assign grid for a check: every active team with its volunteer dropdown."""
    orange_check = get_object_or_404(OrangeCheck, pk=check_id)
    existing = {
        a.team_id: a for a in OrangeAssignment.objects.filter(orange_check=orange_check).select_related("user", "team")
    }
    active_teams = Team.objects.filter(is_active=True).order_by("team_number")
    rows = [{"team": team, "assignment": existing.get(team.id)} for team in active_teams]
    on_shift = list(User.objects.filter(orange_checkins__is_active=True).distinct().order_by("username"))
    scored = sum(1 for a in existing.values() if a.status_info.scored)
    reassignable = [row.label.lower() for row in OrangeAssignment.STATUSES.values() if "reassign" in row.moves]
    return render(
        request,
        "orange_team/assign.html",
        {
            "orange_check": orange_check,
            "rows": rows,
            "on_shift": on_shift,
            "scored": scored,
            "reassignable": f"{', '.join(reassignable[:-1])} and {reassignable[-1]}",
            "team_total": len(rows),
            "is_lead": True,
        },
    )


@require_permission("orange_team_lead", error_message="Only leads can manage checks")
@require_POST
def check_auto_assign(request: HttpRequest, check_id: int) -> HttpResponse:
    orange_check = get_object_or_404(OrangeCheck, pk=check_id)
    users = list(User.objects.filter(orange_checkins__is_active=True).distinct())
    teams = list(Team.objects.filter(is_active=True).order_by("team_number"))
    count = auto_assign_check(orange_check, users, teams)
    messages.success(request, f"Auto-assigned {count} teams across {len(users)} volunteers.")
    return redirect("orange_team:check_assign", check_id=check_id)


@require_permission("orange_team_lead", error_message="Only leads can manage checks")
@require_POST
def check_rebalance(request: HttpRequest, check_id: int) -> HttpResponse:
    """Spread only the pending teams across whoever is still on shift."""
    orange_check = get_object_or_404(OrangeCheck, pk=check_id)
    users = list(User.objects.filter(orange_checkins__is_active=True).distinct())
    count = rebalance_unstarted(orange_check, users)
    messages.success(request, f"Rebalanced {count} unstarted teams.")
    return redirect("orange_team:check_assign", check_id=check_id)


@require_permission("orange_team_lead", error_message="Only leads can manage checks")
@require_POST
@transaction.atomic
def reassign_team(request: HttpRequest, assignment_id: int) -> HttpResponse:
    """Reassign one team's volunteer; scored teams are locked."""
    assignment, moved = _locked_for(
        OrangeAssignment.objects.select_related("orange_check", "team"), "reassign", assignment_id
    )
    check_id = assignment.orange_check_id
    if not moved:
        messages.error(request, "Scored teams can't be reassigned.")
        return redirect("orange_team:check_assign", check_id=check_id)
    form = ReassignForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Pick a volunteer who is checked in.")
        return redirect("orange_team:check_assign", check_id=check_id)
    new_user = User.objects.filter(pk=form.cleaned_data["user_id"], orange_checkins__is_active=True).first()
    if new_user is None:
        messages.error(request, "Pick a volunteer who is checked in.")
        return redirect("orange_team:check_assign", check_id=check_id)
    assignment.user = new_user
    assignment.save(update_fields=["user"])
    messages.success(request, f"Reassigned Team {assignment.team.team_number} to {new_user.username}.")
    return redirect("orange_team:check_assign", check_id=check_id)


def _locked_for(assignments: OrangeAssignmentQuerySet, action: Action, pk: int) -> tuple[OrangeAssignment, bool]:
    try:
        return assignments.locked_for(action, pk)
    except OrangeAssignment.DoesNotExist:
        raise Http404 from None


def _criterion_result(body: bytes) -> tuple[int, bool | None, int | None] | None:
    try:
        data = json.loads(body)
    except ValueError:  # not JSON, or not UTF-8
        return None
    if not isinstance(data, dict):
        return None
    criterion_id = data.get("criterion_id")
    if type(criterion_id) is not int:
        return None
    if data.get("points") is not None:
        points = data.get("points")
        if type(points) is not int or points < 0:
            return None
        return criterion_id, None, points
    met = data.get("met")
    if not isinstance(met, bool):
        return None
    return criterion_id, met, None


@json_endpoint
@require_permission("orange_team", "orange_team_lead", error_message="Only Orange Team members can access this page")
@require_POST
def assignment_save(request: HttpRequest, assignment_id: int) -> HttpResponse:
    user = cast(User, request.user)
    with scoring_roster() as roster:
        if roster is None:
            raise BadRequest(SCHOOL_LIST_BUSY)
        assignment, moved = _locked_for(
            OrangeAssignment.objects.filter(user=user).select_related("team"), "save", assignment_id
        )
        posted = _criterion_result(request.body)
        if posted is None:
            raise BadRequest("Invalid data")
        criterion_id, met, points = posted
        if not moved:
            raise BadRequest("Assignment already submitted")
        if problem := roster.grading_problem(assignment.team, request.GET.get("roster", "0")):
            raise BadRequest(problem)
        result = get_object_or_404(
            OrangeAssignmentResult.objects.select_related("criterion"),
            assignment=assignment,
            criterion_id=criterion_id,
        )
        if not result.record_grade(met=met, points=points):
            raise BadRequest("Invalid data")
        score = assignment.calculate_score()
        assignment.score = score
        assignment.save(update_fields=["status", "score"])

    max_score = assignment.orange_check.max_score
    return JsonResponse({"score": score, "max_score": max_score})


@require_permission("orange_team", "orange_team_lead", error_message="Only Orange Team members can access this page")
@require_POST
def assignment_submit(request: HttpRequest, assignment_id: int) -> HttpResponse:
    user = cast(User, request.user)
    with scoring_roster() as roster:
        if roster is None:
            messages.error(request, SCHOOL_LIST_BUSY)
            return redirect("orange_team:dashboard")
        assignment, moved = _locked_for(
            OrangeAssignment.objects.filter(user=user).select_related("team"), "submit", assignment_id
        )
        if not moved:
            messages.error(request, "Assignment already submitted.")
            return redirect("orange_team:dashboard")
        if problem := roster.grading_problem(assignment.team, request.GET.get("roster", "0")):
            messages.error(request, problem)
            return redirect("orange_team:dashboard")

        score_form = SubmitScoreForm(request.POST)
        if not score_form.is_valid():
            messages.error(request, f"Score must be between 0 and {assignment.orange_check.max_score}.")
            return redirect("orange_team:dashboard")

        if assignment.orange_check.criteria.exists():
            assignment.score = assignment.calculate_score()
        else:
            posted = score_form.cleaned_data.get("score")
            if posted is not None:
                if posted > assignment.orange_check.max_score:
                    messages.error(request, f"Score must be between 0 and {assignment.orange_check.max_score}.")
                    return redirect("orange_team:dashboard")
                assignment.score = posted
            elif assignment.score is None:
                messages.error(request, "Please enter a score before submitting.")
                return redirect("orange_team:dashboard")
            else:
                # A score kept from before a rejection can't outlast a lowered maximum
                assignment.score = min(assignment.score, assignment.orange_check.max_score)

        try:
            screenshots = read_screenshots(request.FILES.getlist("screenshots"), OrangeAssignmentScreenshot)
        except UploadError as e:
            messages.error(request, f"File upload failed: {e}")
            return redirect("orange_team:dashboard")

        assignment.evaluator_notes = score_form.cleaned_data.get("evaluator_notes", "")
        assignment.submitted_at = timezone.now()
        # A resubmit after a rejection waits for a new review
        assignment.reviewed_by, assignment.reviewed_at, assignment.notes = None, None, ""
        assignment.save(
            update_fields=[
                "score",
                "evaluator_notes",
                "status",
                "submitted_at",
                "reviewed_by",
                "reviewed_at",
                "notes",
            ]
        )

        for screenshot in screenshots:
            screenshot.assignment = assignment
        if screenshots:
            assignment.screenshots.all().delete()
            OrangeAssignmentScreenshot.objects.bulk_create(screenshots)

        messages.success(
            request,
            f"Assignment submitted: {assignment.orange_check.title}"
            f" for Team {assignment.team.team_number}"
            f" ({assignment.score}/{assignment.orange_check.max_score})",
        )
        return redirect("orange_team:dashboard")


@require_permission("orange_team", "orange_team_lead", error_message="Only Orange Team members can access this page")
def assignment_screenshot(request: HttpRequest, screenshot_id: int) -> HttpResponse:
    user = cast(User, request.user)
    screenshots = OrangeAssignmentScreenshot.objects.all()
    if not has_permission(user, "orange_team_lead"):
        screenshots = screenshots.filter(assignment__user=user)
    screenshot = get_object_or_404(screenshots, pk=screenshot_id)
    return screenshot.serve(inline=True)


@require_permission("orange_team", "orange_team_lead", error_message="Only Orange Team members can access this page")
@require_POST
def followup_create(request: HttpRequest) -> HttpResponse:
    user = cast(User, request.user)
    form = FollowUpForm(request.POST)
    if not form.is_valid():
        messages.error(request, _form_errors(form))
        return redirect("orange_team:dashboard")

    minutes = form.cleaned_data["minutes"]
    note = form.cleaned_data["note"]
    assignment = get_object_or_404(OrangeAssignment, pk=form.cleaned_data["assignment_id"], user=user)
    OrangeFollowUp.objects.create(
        user=user,
        assignment=assignment,
        remind_at=timezone.now() + timedelta(minutes=minutes),
        note=note,
    )
    messages.success(request, f"Reminder set for {minutes} minutes.")
    return redirect("orange_team:dashboard")


@require_permission("orange_team", "orange_team_lead", error_message="Only Orange Team members can access this page")
@require_POST
def followup_dismiss(request: HttpRequest, followup_id: int) -> HttpResponse:
    user = cast(User, request.user)
    followup = get_object_or_404(OrangeFollowUp, pk=followup_id, user=user)
    followup.dismissed = True
    followup.save()
    return redirect("orange_team:dashboard")


@require_permission("orange_team_lead", error_message="Only leads can approve assignments")
@require_POST
def assignment_approve(request: HttpRequest, assignment_id: int) -> HttpResponse:
    user = cast(User, request.user)
    # Locked so a double submit or a racing reject can't act on the same submission twice.
    with scoring_roster() as roster:
        if roster is None:
            messages.error(request, SCHOOL_LIST_BUSY)
            return redirect("orange_team:review_queue")
        assignment, moved = _locked_for(
            OrangeAssignment.objects.select_related("orange_check", "team", "user"), "approve", assignment_id
        )
        if not moved:
            messages.error(request, "Only submitted assignments can be approved.")
            return redirect("orange_team:review_queue")

        if problem := roster.approve_assignment(assignment, user):
            messages.error(request, problem)
            return redirect("orange_team:review_queue")

    messages.success(
        request,
        f"Approved: {assignment.orange_check.title} for Team {assignment.team.team_number} ({assignment.score} pts)",
    )
    return redirect("orange_team:review_queue")


@require_permission("orange_team_lead", error_message="Only leads can approve assignments")
@require_POST
def assignment_bulk_approve(request: HttpRequest) -> HttpResponse:
    user = cast(User, request.user)
    with scoring_roster() as roster:
        if roster is None:
            messages.error(request, SCHOOL_LIST_BUSY)
            return redirect("orange_team:review_queue")
        return bulk_approve(
            request,
            field_name="assignment_ids",
            queryset=OrangeAssignment.objects.filter(status__in=OrangeAssignment.APPROVABLE_STATUSES)
            .select_related("orange_check", "user")
            .order_by("pk"),
            redirect_url="orange_team:review_queue",
            item_label="assignment",
            on_item=lambda assignment: roster.approve_assignment(assignment, user),
        )


@require_permission("orange_team_lead", error_message="Only leads can reject assignments")
@require_POST
def assignment_reject(request: HttpRequest, assignment_id: int) -> HttpResponse:
    """Reject a submitted assignment, sending it back to the teamer."""
    user = cast(User, request.user)
    form = AssignmentRejectForm(request.POST)
    form.is_valid()  # Always valid (optional field)
    with transaction.atomic():
        assignment, moved = _locked_for(
            OrangeAssignment.objects.select_related("orange_check", "team"), "reject", assignment_id
        )
        if not moved:
            messages.error(request, "Only submitted assignments can be rejected.")
            return redirect("orange_team:review_queue")

        assignment.reviewed_by = user
        assignment.reviewed_at = timezone.now()
        assignment.notes = form.cleaned_data.get("notes", "")
        assignment.save()

    messages.success(
        request,
        f"Rejected: {assignment.orange_check.title} for Team {assignment.team.team_number}",
    )
    return redirect("orange_team:review_queue")


@require_permission("orange_team_lead", error_message="Only leads can export scores")
def export_scores(request: HttpRequest) -> HttpResponse:
    assignments = (
        OrangeAssignment.objects.filter(status__in=OrangeAssignment.SCORED_STATUSES)
        .select_related("team", "user", "reviewed_by")
        .prefetch_related(_checks_with_max_score())
        .order_by("orange_check__title", "team__team_number")
    )

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="orange_checks.csv"'
    writer = csv_writer(response)
    writer.writerow(
        [
            "Check",
            "Team Number",
            "Team Name",
            "Assignee",
            "Score",
            "Max Score",
            "Evaluator Notes",
            "Status",
            "Submitted At",
            "Reviewed By",
            "Reviewed At",
        ]
    )
    for a in assignments:
        writer.writerow(
            [
                a.orange_check.title,
                a.team.team_number,
                a.team.team_name,
                a.user.username,
                a.score or 0,
                a.orange_check.max_score,
                a.evaluator_notes,
                a.status,
                timezone.localtime(a.submitted_at).strftime("%Y-%m-%d %H:%M") if a.submitted_at else "",
                a.reviewed_by.username if a.reviewed_by else "",
                timezone.localtime(a.reviewed_at).strftime("%Y-%m-%d %H:%M") if a.reviewed_at else "",
            ]
        )
    return response
