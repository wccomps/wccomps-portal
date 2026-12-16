import logging
import secrets
from dataclasses import asdict
from typing import cast
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import BadRequest, PermissionDenied
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import Q
from django.forms import HiddenInput
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from registration.forms import OpenEventForm, ShownSchoolForm
from registration.locks import school_list_lock
from registration.models import Event, EventRosterLockedError, Season
from registration.services import (
    ADD_NEEDS_OPEN_EVENT,
    ORPHANED_SCORE_ADVICE,
    ImportBlockedError,
    PacketsSentError,
    SchoolChange,
    SchoolChangedError,
    SchoolChangeRequiredError,
    SchoolHasPrivateRecordsError,
    SchoolListRow,
    SchoolTakenError,
    TeamLinkedError,
    add_to_school_list,
    clear_school_list,
    event_revision,
    free_teams,
    remove_team_school,
    roster_edit_problem,
    set_team_school,
)

from core.authentik_utils import Changed, Refused, reset_team_credentials
from core.services.linking import (
    LinkResult,
    enforce_account_link_policy,
    execute_link,
    finalize_link,
    lookup_valid_link_token,
    store_discord_id_in_authentik,
    validate_link_token,
)
from team.forms import (
    IMPORT_MODES,
    CSVUploadForm,
    ImportConfirmForm,
    ImportEventForm,
    parse_csv_file,
)
from team.models import SchoolInfo, Team, single_account

from .auth_utils import (
    get_authentik_id,
    get_role_based_landing_url,
    permission_groups_of,
    require_permission,
    team_for_groups,
)
from .errors import json_endpoint
from .form_errors import ask_for_the_file_again
from .forms import LinkConfirmForm, SchoolInfoEditForm
from .utils import list_filters, optional_int, requested_sort, stable_order

logger = logging.getLogger(__name__)


def home(request: HttpRequest) -> HttpResponse:
    """Home page - redirect to appropriate dashboard based on user role."""
    user = cast(User, request.user)
    groups = permission_groups_of(user)

    url = get_role_based_landing_url(groups)
    if url != "/":
        return redirect(url)

    # Redirecting to a page the user can't open would bounce back here forever.
    raise PermissionDenied("Your account has no portal role yet. Ask an organizer to add you to the right group.")


def link_initiate(request: HttpRequest) -> HttpResponse:
    token = request.GET.get("token")

    if not token:
        raise BadRequest("Missing token parameter")

    token_result = lookup_valid_link_token(token)
    if isinstance(token_result, LinkResult):
        return render(
            request,
            token_result.error_template or "link_error.html",
            token_result.error_context or {},
        )
    link_token = token_result

    # The callback only completes in a browser that came through here (core.services.linking)
    request.session["pending_link_token"] = link_token.token
    request.session["pending_link_discord_id"] = link_token.discord_id

    params = {"next": f"/auth/link-callback?token={link_token.token}"}
    return redirect(f"/auth/login/?{urlencode(params)}")


def link_callback(request: HttpRequest) -> HttpResponse:
    """Handle OAuth callback after Authentik authentication."""
    # Drop messages queued before the login round trip; this page shows its own
    list(messages.get_messages(request))

    user = cast(User, request.user)
    try:
        authentik_username = user.username
        groups = permission_groups_of(user)
        authentik_user_id = get_authentik_id(user)
    except Exception as e:
        logger.error(f"link_callback: Error getting Authentik data: {e}", exc_info=True)
        raise

    if not authentik_user_id:
        return render(
            request,
            "link_error.html",
            {
                "error": "Authentication error",
                "message": "Could not retrieve your Authentik account information.",
            },
        )

    # A disabled account's session outlives it; linking would land as a team-less link and store the Discord ID
    if user.usergroups.account_active is False:
        return render(
            request,
            "link_error.html",
            {
                "error": "Account disabled",
                "message": "This account is disabled right now, as team accounts are between competitions. Link "
                "your Discord account once the competition starts.",
            },
        )

    def _render_error(result: LinkResult) -> HttpResponse:
        return render(request, cast(str, result.error_template), result.error_context)

    # Validate token (URL on GET, confirmation form on POST) against the one this browser started with
    if request.method == "POST":
        confirm_form = LinkConfirmForm(request.POST)
        url_token = confirm_form.cleaned_data["token"] if confirm_form.is_valid() else None
    else:
        url_token = request.GET.get("token")
    session_token = request.session.get("pending_link_token")
    team = team_for_groups(groups)

    # Nothing is linked until the user confirms which Discord account they are linking (POST + CSRF).
    # Opening someone else's /link URL would otherwise silently hand them this account's roles.
    if request.method != "POST":
        token_result = validate_link_token(url_token, session_token, authentik_username)
        if isinstance(token_result, LinkResult):
            return _render_error(token_result)
        link_token = token_result
        switch_params = urlencode({"prompt": "login", "next": f"/auth/link-callback?token={link_token.token}"})
        return render(
            request,
            "link_confirm.html",
            {
                "token": link_token.token,
                "discord_username": link_token.discord_username,
                "authentik_username": authentik_username,
                "team_name": f"Team {team.team_number}" if team else None,
                "is_team_account": team is not None,
                "switch_account_url": f"/auth/login/?{switch_params}",
            },
        )

    with transaction.atomic():
        token_result = validate_link_token(url_token, session_token, authentik_username, for_update=True)
        if isinstance(token_result, LinkResult):
            return _render_error(token_result)
        link_token = token_result
        discord_id = link_token.discord_id
        discord_username = link_token.discord_username

        if not team:
            User.objects.select_for_update().get(pk=user.pk)

        # Enforce one-to-one link policy for non-team accounts
        policy_error = enforce_account_link_policy(user, discord_id, discord_username, authentik_username, team)
        if policy_error:
            return _render_error(policy_error)

        link_error = execute_link(discord_id, discord_username, user, team)
        if link_error:
            return _render_error(link_error)

        finalize_link(link_token, discord_id, discord_username, authentik_username, team)

    if not team:
        store_discord_id_in_authentik(authentik_username, discord_id, authentik_user_id)

    request.session.pop("pending_link_token", None)
    request.session.pop("pending_link_discord_id", None)

    return render(
        request,
        "link_success.html",
        {
            "team_name": f"Team {team.team_number}" if team else None,
            "team_number": team.team_number if team else None,
            "discord_username": discord_username,
            "authentik_username": authentik_username,
            "is_team_account": team is not None,
        },
    )


@require_permission("gold_team")
def school_info(request: HttpRequest) -> HttpResponse:
    filters, filtered = list_filters(request, {"status": "", "search": ""})
    teams = Team.objects.filter(is_active=True).select_related("school_info__school")

    if filters["status"] == "configured":
        teams = teams.filter(school_info__isnull=False)
    elif filters["status"] == "not_set":
        teams = teams.filter(school_info__isnull=True)

    if search := filters["search"]:
        query = (
            Q(team_name__icontains=search)
            | Q(school_info__school__name__icontains=search)
            | Q(school_info__contact_email__icontains=search)
            | Q(school_info__secondary_email__icontains=search)
        )
        if (number := optional_int(search)) is not None:
            query |= Q(team_number=number)
        teams = teams.filter(query)

    sort_by = requested_sort(
        request,
        (
            "team_number",
            "school_info__school__name",
            "school_info__contact_email",
            "school_info__secondary_email",
            "school_info__updated_at",
        ),
        "team_number",
    )

    event = Event.objects.open()
    context = {
        "teams": stable_order(teams, sort_by),
        "filters": filters,
        "filtered": filtered,
        "sort_by": sort_by,
        "event_open": event is not None,
        "roster_locked": event is not None and event.roster_is_locked,
    }

    if request.headers.get("HX-Request"):
        return render(request, "school_info_table.html", context)

    return render(request, "school_info.html", context)


@require_permission("gold_team")
def school_info_add(request: HttpRequest) -> HttpResponse:
    """Add one school to the open event on the lowest free team, as the import's Add mode does for a file."""
    event = Event.objects.open()
    revision = event_revision(event) if event else ""
    form = SchoolInfoEditForm(request.POST if request.method == "POST" else None)
    # The rename choice has no row on Add; validation errors for it belong in the summary.
    form.fields["change"].widget = HiddenInput()
    if form.is_bound:
        shown = OpenEventForm(request.POST)
        if event is None:
            form.add_error(None, ADD_NEEDS_OPEN_EVENT)
        elif not shown.is_valid() or shown.cleaned_data["revision"] != revision:
            form.add_error(None, "The event changed. Check the event before adding this school.")
        elif form.is_valid():
            if problem := roster_edit_problem(event):
                form.add_error(None, problem)
            elif (team := free_teams(event).order_by("team_number").first()) is None:
                form.add_error(None, f"No team is free to give this school. {ORPHANED_SCORE_ADVICE}")
            else:
                row = SchoolListRow(
                    team_number=team.team_number,
                    school_name=form.cleaned_data["school_name"],
                    contact_email=form.cleaned_data["contact_email"],
                    secondary_email=form.cleaned_data["secondary_email"],
                    notes=form.cleaned_data["notes"],
                )
                try:
                    add_to_school_list(
                        event.pk, [row], updated_by=cast(User, request.user).username, reviewed_event=revision
                    )
                except ImportBlockedError as blocked:
                    form.add_error(None, str(blocked).removesuffix(" Upload the file again."))
                else:
                    logger.info(f"School added as Team {team.team_number} by {request.user.username}")
                    messages.success(
                        request,
                        f"Added {row.school_name} as Team {team.team_number}. "
                        "Send it the packet from the packet's page; the first packet email sets the team's password.",
                    )
                    return redirect("school_info")

    return render(
        request,
        "school_info_add.html",
        {
            "form": form,
            "event": event,
            "revision": revision,
            "page_error": ADD_NEEDS_OPEN_EVENT if event is None and not form.is_bound else "",
        },
    )


@require_permission("gold_team")
def school_info_export(request: HttpRequest) -> HttpResponse:
    from team.forms import school_info_csv_response

    records = SchoolInfo.objects.select_related("team", "school").order_by("team__team_number")
    return school_info_csv_response(records)


@require_permission("gold_team")
def school_info_clear(request: HttpRequest) -> HttpResponse:
    count = SchoolInfo.objects.count()

    error = ""
    if request.method == "POST":
        try:
            deleted = clear_school_list()
        except (EventRosterLockedError, PacketsSentError, TeamLinkedError) as refused:
            error = str(refused)
        else:
            logger.info(f"Cleared school info by {request.user.username}")
            messages.success(request, f"Cleared {deleted} school info record(s).")
            return redirect("school_info")

    return render(
        request,
        "school_info_clear.html",
        {"count": count, "error": error},
    )


@require_permission("gold_team")
def school_info_remove(request: HttpRequest, team_number: int) -> HttpResponse:
    school_info = get_object_or_404(SchoolInfo.objects.select_related("team", "school"), team__team_number=team_number)
    error = ""
    if request.method == "POST":
        shown = ShownSchoolForm(request.POST)
        try:
            remove_team_school(school_info.team, expected_school_id=shown.expected_school_id())
        except (EventRosterLockedError, PacketsSentError, SchoolChangedError, TeamLinkedError) as refused:
            error = str(refused)
        else:
            logger.info(f"Removed Team {team_number}'s school info by {request.user.username}")
            messages.success(request, f"Removed {school_info.school_name} from Team {team_number}.")
            return redirect("school_info")

    return render(
        request,
        "school_info_remove.html",
        {"school_info": school_info, "error": error},
    )


@require_permission("gold_team")
def school_info_edit(request: HttpRequest, team_number: int) -> HttpResponse:
    """A changed school name asks whether it is a rename, which keeps everything, or a different school, which
    unlinks the team's members and has its Discord role and category removed so the new school starts clean."""
    user = cast(User, request.user)
    authentik_username = user.username

    team = get_object_or_404(Team, team_number=team_number, is_active=True)

    try:
        school_info = team.school_info
    except SchoolInfo.DoesNotExist:
        school_info = None

    def page(form: SchoolInfoEditForm) -> HttpResponse:
        event = Event.objects.open()
        roster_locked = event is not None and event.roster_is_locked
        if roster_locked:
            form.fields["school_name"].widget.attrs["readonly"] = True
        if school_info is None or roster_locked:
            form.fields["change"].widget = HiddenInput()
        return render(
            request,
            "school_info_edit.html",
            {"team": team, "school_info": school_info, "form": form, "roster_locked": roster_locked},
        )

    if request.method == "POST":
        form = SchoolInfoEditForm(request.POST)
        if not form.is_valid():
            return page(form)

        school_name = form.cleaned_data["school_name"]
        contact_email = form.cleaned_data["contact_email"]
        secondary_email = form.cleaned_data.get("secondary_email", "")
        notes = form.cleaned_data.get("notes", "")
        change = form.cleaned_data["change"]
        shown_id, shown_key = form.cleaned_data["shown_school"], form.cleaned_data["shown_key"]
        try:
            result = set_team_school(
                team,
                school_name,
                contact_email=contact_email,
                secondary_email=secondary_email,
                notes=notes,
                updated_by=authentik_username,
                change=SchoolChange(change),
                shown_school=(shown_id, shown_key) if shown_id else None,
            )
        except SchoolChangeRequiredError as required:
            form.add_error("change", str(required))
            return page(form)
        except SchoolTakenError as taken:
            form.add_error("school_name", str(taken))
            return page(form)
        except (EventRosterLockedError, SchoolChangedError, SchoolHasPrivateRecordsError) as changed:
            form.add_error(None, str(changed))
            return page(form)
        if result.reset_credentials:
            _report_new_school(
                request, team, result.info.school_name, result.unlinked, result.signed_out, authentik_username
            )

        logger.info(f"School info updated for Team {team_number} by {authentik_username}")

        return redirect("school_info")

    if school_info is None:
        return page(SchoolInfoEditForm())
    return page(
        SchoolInfoEditForm(
            initial={
                "shown_school": school_info.school_id,
                "shown_key": school_info.school.name_key,
                "school_name": school_info.school_name,
                "contact_email": school_info.contact_email,
                "secondary_email": school_info.secondary_email,
                "notes": school_info.notes,
            }
        )
    )


RESET_TEAM_INSTEAD = (
    "Use Reset Team on the team page, which also unlinks any member who linked meanwhile (its Reset Password keeps "
    "links)."
)


def _report_new_school(
    request: HttpRequest, team: Team, school_name: str, unlinked: int, signed_out: int, actor: str
) -> None:
    """Report the local handover and, for a single account, try the Authentik reset after it commits."""
    team_number = team.team_number
    done = f"Team {team_number} now holds {school_name}: {unlinked} Discord member(s) unlinked"
    if not single_account():
        messages.warning(
            request,
            f"{done}; ended the portal sessions of {signed_out} team account(s). Teams have several accounts, so the "
            "portal changes no passwords and can't end Authentik sessions: in Authentik, change the team's passwords "
            "and end their sessions before the new school gets them.",
        )
        return
    reset = reset_team_credentials(team_number, actor=actor)
    match reset:
        case Refused(error=error):
            messages.error(request, f"{done}, but the password reset failed: {error}. {RESET_TEAM_INSTEAD}")
        case Changed() if not reset.complete:
            messages.warning(
                request,
                f"{done}; new password stored for the packet email, but {reset.describe()}. {RESET_TEAM_INSTEAD}",
            )
        case Changed():
            messages.success(
                request, f"{done}; new password stored for the packet email; ended that account's Authentik sessions."
            )


def _school_info_preview(
    request: HttpRequest, csv_file: UploadedFile[bytes], event: Event, mode_key: str
) -> dict[str, object]:
    parsed = parse_csv_file(csv_file)
    if parsed["errors"]:
        return {"errors": parsed["errors"], "warnings": parsed["warnings"]}

    mode = IMPORT_MODES[mode_key]
    with transaction.atomic():
        school_list_lock()
        checked = mode.validate(parsed["rows"], event)
        summary = mode.preview(event, len(checked["teams_to_create"])) if not checked["errors"] else ""
    preview: dict[str, object] = {"errors": checked["errors"], "warnings": parsed["warnings"] + checked["warnings"]}
    if not checked["errors"]:
        rows = checked["teams_to_create"]
        plan: dict[str, object] = {
            "event": event.pk,
            "revision": checked["revision"],
            "mode": mode_key,
            "teams_to_create": [asdict(row) for row, _ in rows],
        }
        preview.update(
            token=_store_preview(request, plan),
            event_label=str(event),
            mode_label=mode.label.format(event=event),
            summary=summary,
            teams_to_create=rows,
        )
    return preview


# The session's import previews by token, so a confirm runs the preview on its page and not another tab's
PREVIEWS_KEY = "school_list_previews"
PREVIEWS_KEPT = 5


def _store_preview(request: HttpRequest, plan: dict[str, object]) -> str:
    token = secrets.token_urlsafe(16)
    previews = request.session.get(PREVIEWS_KEY)
    previews = dict(previews) if isinstance(previews, dict) else {}
    previews[token] = plan
    request.session[PREVIEWS_KEY] = dict(list(previews.items())[-PREVIEWS_KEPT:])
    return token


def _apply_school_info_import(plan: dict[str, object], actor: str) -> dict[str, object]:
    target = plan.get("event")
    stored_rows = plan.get("teams_to_create")
    try:
        mode = IMPORT_MODES[cast(str, plan["mode"])]
        revision = plan["revision"]
        if not isinstance(revision, str) or not revision:
            raise ValueError
        if type(target) is not int or not isinstance(stored_rows, list) or not stored_rows:
            raise ValueError
        rows = [SchoolListRow(**row) for row in stored_rows]
    except KeyError, TypeError, ValueError:
        raise ImportBlockedError("The uploaded file is no longer available. Upload the file again.") from None

    counts = mode.apply(target, rows, actor, revision)
    return {"lines": mode.result(counts), **counts}


@require_permission("gold_team")
def school_info_import(request: HttpRequest) -> HttpResponse:
    user = cast(User, request.user)
    authentik_username = user.username

    season = Season.objects.active()
    form = CSVUploadForm()
    event_form = ImportEventForm(season=season, initial={"event": request.GET.get("event")})
    preview_data: dict[str, object] | None = None
    import_results: dict[str, object] | None = None
    error = ""

    if request.method == "POST":
        if "upload" in request.POST:
            form = CSVUploadForm(request.POST, request.FILES)
            event_form = ImportEventForm(request.POST, season=season)
            event_valid = event_form.is_valid()
            if form.is_valid() and event_valid:
                event = cast(Event, event_form.cleaned_data["event"])
                mode_key = cast(str, event_form.cleaned_data["mode"])
                mode = IMPORT_MODES[mode_key]
                if problem := mode.problem(event):
                    event_form.add_error(None, problem)
                else:
                    csv_file = cast(UploadedFile[bytes], request.FILES["csv_file"])
                    preview_data = _school_info_preview(request, csv_file, event, mode_key)
            if preview_data is None:
                ask_for_the_file_again(form, "csv_file")

        elif "confirm" in request.POST:
            stored = request.session.get(PREVIEWS_KEY)
            previews: dict[str, object] = stored if isinstance(stored, dict) else {}
            confirm_form = ImportConfirmForm(request.POST)
            token = confirm_form.cleaned_data["preview"] if confirm_form.is_valid() else ""
            plan = previews.get(token)
            if isinstance(plan, dict):
                try:
                    import_results = _apply_school_info_import(plan, authentik_username)
                except ImportBlockedError as blocked:
                    preview_data = {"errors": [str(blocked)]}
                else:
                    del previews[token]
                    request.session.modified = True
            else:
                error = "The uploaded file is no longer available. Upload it again to import."
        else:
            error = "The form was submitted without an action. Upload the file again."

    return render(
        request,
        "school_info_import.html",
        {
            "form": form,
            "event_form": event_form,
            "preview_data": preview_data,
            "import_results": import_results,
            "page_error": error,
        },
    )


def livez(request: HttpRequest) -> HttpResponse:
    """Liveness: the process is serving requests. Deliberately skips the database (see health_check)."""
    return HttpResponse("ok", content_type="text/plain")


@json_endpoint
def health_check(request: HttpRequest) -> HttpResponse:
    """Health check endpoint for monitoring - tests database connectivity and model queries."""
    from django.apps import apps
    from django.db import connection

    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        for model_class in apps.get_app_config("core").get_models():
            model_class._default_manager.exists()
    except Exception:
        logger.exception("Health check failed")
        return JsonResponse({"status": "unhealthy"}, status=503)
    return JsonResponse({"status": "healthy"})
