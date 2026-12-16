from typing import cast

from django.contrib.auth.models import User
from django.core.exceptions import BadRequest
from django.db import transaction
from django.db.models import Q
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from core.auth_utils import require_permission
from core.authentik_utils import Changed, Refused, reset_team, reset_team_credentials
from core.errors import json_endpoint
from core.forms import TeamActionForm, TeamsBulkActionForm
from core.models import AuditLog, QueuedTask
from core.queued_tasks import SetupTeamInfrastructure, SyncMemberRoles
from core.services.linking import ADMIN_UNLINK, unlink_discord_links
from core.task_backends import discord_enabled
from core.team_accounts import SEVERAL_ACCOUNTS
from core.utils import list_filters, optional_int, requested_sort, stable_order
from team.models import DiscordLink, Team, UnassignedActivationError, single_account


@require_permission("admin", "gold_team")
def admin_teams(request: HttpRequest) -> HttpResponse:
    filters, filtered = list_filters(request, {"status": "", "discord": "", "search": ""})
    teams = Team.objects.with_active_member_count()

    if filters["status"] == "active":
        teams = teams.filter(is_active=True)
    elif filters["status"] == "inactive":
        teams = teams.filter(is_active=False)

    if filters["discord"] == "configured":
        teams = teams.filter(discord_role_id__isnull=False)
    elif filters["discord"] == "not_set":
        teams = teams.filter(discord_role_id__isnull=True)

    if search := filters["search"]:
        query = Q(team_name__icontains=search)
        if (number := optional_int(search)) is not None:
            query |= Q(team_number=number)
        teams = teams.filter(query)

    sort_by = requested_sort(
        request,
        ("team_number", "team_name", "active_member_count"),
        "team_number",
    )

    context = {
        "teams": stable_order(teams, sort_by),
        "filters": filters,
        "filtered": filtered,
        "sort_by": sort_by,
    }

    if request.headers.get("HX-Request"):
        return render(request, "admin/teams_table.html", context)

    if rebuild := request.GET.get("rebuild"):
        batch = get_object_or_404(AuditLog, pk=optional_int(rebuild), action="teams_recreate_requested")
        context["rebuilds"] = QueuedTask.objects.filter(
            pk__in=batch.details.get("task_ids", []),
            task_type=SetupTeamInfrastructure.task_type,
            payload__recreate=True,
        )
    return render(request, "admin/teams.html", context)


@require_permission("admin", "gold_team")
def admin_team_detail(request: HttpRequest, team_number: int) -> HttpResponse:
    team = get_object_or_404(Team, team_number=team_number)

    members = DiscordLink.objects.filter(team=team, is_active=True).order_by("linked_at")

    context = {
        "team": team,
        "members": members,
        "single_account": single_account(),
    }

    return render(request, "admin/team_detail.html", context)


@json_endpoint
@require_POST
@require_permission("admin", "gold_team")
def admin_team_action(request: HttpRequest, team_number: int) -> HttpResponse:
    user = cast(User, request.user)
    authentik_username = user.username
    team = get_object_or_404(Team, team_number=team_number)

    form = TeamActionForm(request.POST)
    if not form.is_valid():
        raise BadRequest("Invalid action")

    action = form.cleaned_data["action"]
    if action in ("activate", "deactivate"):
        return _set_teams_active(team, action == "activate", authentik_username)

    elif action == "unlink_user":
        discord_id = form.cleaned_data.get("discord_id")
        if not discord_id:
            raise BadRequest("Discord ID required")

        links = DiscordLink.objects.filter(discord_id=discord_id, team=team)
        ended = unlink_discord_links(links, actor=authentik_username, reason=ADMIN_UNLINK)
        if not ended:
            raise BadRequest("User not found or not linked to this team")
        return JsonResponse({"success": True, "message": f"User {ended[0].discord_username} unlinked"})

    elif action == "reset":
        reset = reset_team(team_number, actor=authentik_username, recreate_channels=True).credentials
        match reset:
            case Changed(password=password):
                return JsonResponse(
                    {
                        "success": reset.complete,
                        "message": f"Team reset: {reset.describe()}",
                        "password": password,
                        "password_stored": reset.password_stored,
                        "members_unlinked": reset.members_unlinked,
                    }
                )
            case Refused(error=error) if error == SEVERAL_ACCOUNTS:
                return JsonResponse({"success": False, "message": SEVERAL_ACCOUNTS})
            case Refused():
                return JsonResponse(
                    {
                        "success": False,
                        "message": f"Team partially reset: {reset.describe()}",
                        "members_unlinked": reset.members_unlinked,
                    }
                )

    elif action == "recreate_channels":
        return _recreate([team_number], authentik_username)

    elif action == "reset_password":
        reset = reset_team_credentials(team_number, actor=authentik_username)
        match reset:
            case Changed(password=password):
                return JsonResponse(
                    {
                        "success": reset.complete,
                        "message": f"New password set in Authentik; {reset.describe()}",
                        "password": password,
                        "password_stored": reset.password_stored,
                        "members_unlinked": reset.members_unlinked,
                    }
                )
            case Refused(error=error):
                return JsonResponse({"success": False, "message": f"Password reset failed: {error}"})

    raise BadRequest("Unknown action")


@json_endpoint
@require_POST
@require_permission("admin", "gold_team")
def admin_teams_bulk_action(request: HttpRequest) -> HttpResponse:
    user = cast(User, request.user)
    authentik_username = user.username

    form = TeamsBulkActionForm(request.POST)
    if not form.is_valid():
        error_msg = "; ".join(str(e) for errors in form.errors.values() for e in errors)
        raise BadRequest(error_msg or "Invalid input")

    action = form.cleaned_data["action"]
    team_numbers = form.cleaned_data["team_numbers"]
    if action in ("activate", "deactivate"):
        return _set_teams_active(team_numbers, action == "activate", authentik_username)

    elif action == "recreate":
        return _recreate(team_numbers, authentik_username)

    raise BadRequest("Unknown action")


@transaction.atomic
def _set_teams_active(selection: Team | list[int], active: bool, actor: str) -> JsonResponse:
    selected = (
        Q(pk=selection.pk, team_number=selection.team_number)
        if isinstance(selection, Team)
        else Q(team_number__in=selection)
    )
    try:
        changed = Team.objects.filter(selected).set_active(active)
    except UnassignedActivationError as e:
        raise BadRequest(str(e)) from e
    if not changed:
        return JsonResponse({"success": True, "message": "No teams changed."})

    members = DiscordLink.objects.filter(team_id__in=changed, is_active=True)
    for discord_id in members.values_list("discord_id", flat=True):
        QueuedTask.enqueue(SyncMemberRoles(discord_id=discord_id))

    verb = "activated" if active else "deactivated"
    details: dict[str, object]
    if isinstance(selection, Team):
        entity = "team"
        target_id = selection.team_number
        details = {"team_name": selection.team_name}
        message = f"Team {target_id} {verb}."
    else:
        entity = "teams"
        target_id = 0
        updated = len(changed)
        details = {"team_numbers": sorted(changed.values()), "updated_count": updated}
        message = f"{verb.capitalize()} {updated} {'team' if updated == 1 else 'teams'}."
    AuditLog.objects.create(
        action=f"{entity}_{verb}",
        admin_user=actor,
        target_entity=entity,
        target_id=target_id,
        details=details,
    )
    return JsonResponse({"success": True, "message": message})


@transaction.atomic
def _recreate(team_numbers: list[int], actor: str) -> JsonResponse:
    if not discord_enabled():
        raise Http404("Discord is not configured")
    ids = []
    for number in team_numbers:
        [task] = QueuedTask.enqueue(SetupTeamInfrastructure(team_number=number, recreate=True))
        ids.append(task.pk)
    batch = AuditLog.objects.create(
        action="teams_recreate_requested",
        admin_user=actor,
        target_entity="teams",
        target_id=0,
        details={"team_numbers": team_numbers, "task_ids": ids},
    )
    status_url = reverse("admin_teams", query={"rebuild": batch.pk})
    return JsonResponse({"success": True, "message": "Discord rebuild queued", "status_url": status_url})
