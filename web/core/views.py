import logging
import secrets
from contextlib import suppress
from dataclasses import asdict
from typing import cast
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.models import User
from django.core.exceptions import BadRequest, PermissionDenied
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import Q
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from registration.forms import ShownSchoolForm
from registration.locks import school_list_lock
from registration.models import Event, EventRosterLockedError, Season, normalize_school_name
from registration.services import (
    ADD_NEEDS_OPEN_EVENT,
    ImportBlockedError,
    NewEvent,
    PacketsSentError,
    SchoolChangedError,
    SchoolListRow,
    SchoolTakenError,
    TeamLinkedError,
    add_to_school_list,
    clear_school_list,
    free_teams,
    remove_team_school,
    roster_edit_problem,
    set_team_school,
)

from core.authentik_utils import Changed, Refused, reset_team_credentials
from core.services.linking import (
    SCHOOL_CHANGED,
    LinkResult,
    enforce_account_link_policy,
    execute_link,
    finalize_link,
    lookup_valid_link_token,
    store_discord_id_in_authentik,
    unlink_teams,
    validate_link_token,
)
from team.forms import (
    IMPORT_MODES,
    CSVUploadForm,
    ImportConfirmForm,
    ImportEventForm,
    ImportMode,
    parse_csv_file,
)
from team.models import SchoolInfo, Team, single_account

from .auth_utils import (
    get_authentik_id,
    get_role_based_landing_url,
    lock_account,
    permission_groups_of,
    require_permission,
    sign_out_everywhere,
    team_for_groups,
)
from .errors import json_endpoint
from .form_errors import ask_for_the_file_again
from .forms import LinkConfirmForm, SchoolInfoEditForm
from .team_accounts import is_team_account
from .utils import list_filters, optional_int, requested_sort, stable_order

logger = logging.getLogger(__name__)

SAY_RENAME_OR_NEW = "The school name changed: say whether it is a rename of the same school or a different school."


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
    values = {"school_name": "", "contact_email": "", "secondary_email": "", "notes": ""}
    error = ""
    if request.method == "POST":
        form = SchoolInfoEditForm(request.POST)
        values = {name: form.data.get(name, "") for name in values}
        event = Event.objects.open()
        if not form.is_valid():
            error = " ".join(str(e) for errors in form.errors.values() for e in errors)
        elif event is None:
            error = ADD_NEEDS_OPEN_EVENT
        elif problem := roster_edit_problem(event):
            error = problem
        elif (team := free_teams(event).order_by("team_number").first()) is None:
            error = "No team is free to give this school."
        else:
            row = SchoolListRow(
                team_number=team.team_number,
                school_name=form.cleaned_data["school_name"],
                contact_email=form.cleaned_data["contact_email"],
                secondary_email=form.cleaned_data["secondary_email"],
                notes=form.cleaned_data["notes"],
            )
            try:
                add_to_school_list(event, [row], updated_by=cast(User, request.user).username)
            except ImportBlockedError as blocked:
                error = str(blocked).removesuffix(" Upload the file again.")
            else:
                logger.info(f"School added as Team {team.team_number} by {request.user.username}")
                messages.success(
                    request,
                    f"Added {row.school_name} as Team {team.team_number}. Send it the packet from the packet's page; "
                    "the first packet email sets the team's password.",
                )
                return redirect("school_info")

    return render(request, "school_info_add.html", {"values": values, "page_error": error})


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
        new_school = False
        unlinked = 0
        try:
            with transaction.atomic():
                # The school list lock before the team row's, in the order an import or Close Out takes them
                school_list_lock()
                current = SchoolInfo.objects.filter(team=team).select_related("school").first()
                renamed = current is not None and normalize_school_name(school_name) != current.school.name_key
                if (renamed or current is None) and (problem := roster_edit_problem(Event.objects.open())):
                    raise EventRosterLockedError(problem)
                if renamed and not change:
                    form.add_error("change", SAY_RENAME_OR_NEW)
                    return page(form)
                new_school = renamed and change == SchoolInfoEditForm.NEW_SCHOOL
                # A team given its first school here may still have members linked from an earlier one
                if new_school or current is None:
                    unlinked = len(unlink_teams(Team.objects.filter(pk=team.pk), authentik_username, SCHOOL_CHANGED))
                set_team_school(
                    team,
                    school_name,
                    contact_email=contact_email,
                    secondary_email=secondary_email,
                    notes=notes,
                    updated_by=authentik_username,
                    rename=renamed and change == SchoolInfoEditForm.RENAME,
                    shown_school=(shown_id, shown_key) if shown_id else None,
                )
        except SchoolTakenError as taken:
            form.add_error("school_name", str(taken))
            return page(form)
        except (EventRosterLockedError, SchoolChangedError) as changed:
            form.add_error(None, str(changed))
            return page(form)
        if new_school or unlinked:
            _report_new_school(request, team, school_name, unlinked, authentik_username)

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


def _sign_out_team_accounts(team: Team) -> int:
    """End the portal sessions of every local account in the team's group whose username fully matches the team's
    account pattern, without asking Authentik (the groups are the ones stored at sign-in and each refresh); how many
    accounts."""
    with transaction.atomic():
        members = User.objects.filter(usergroups__groups__contains=[team.authentik_group]).select_related("usergroups")
        accounts = [u for u in members if is_team_account(team.team_number, u.username)]
        for account in accounts:
            lock_account(account.usergroups.authentik_id)
            sign_out_everywhere(account)
    return len(accounts)


def _report_new_school(request: HttpRequest, team: Team, school_name: str, unlinked: int, actor: str) -> None:
    """Reset the team's credentials once the new school is saved, so the old school's members can't sign in or link
    again (with several accounts per team, end their portal sessions instead), and say what the change did."""
    team_number = team.team_number
    done = f"Team {team_number} now holds {school_name}: {unlinked} Discord member(s) unlinked"
    if not single_account():
        signed_out = _sign_out_team_accounts(team)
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
                request, f"{done}; new password stored for the packet email; ended the team's Authentik sessions."
            )


def _parse_school_info_csv(
    csv_file: UploadedFile[bytes], event: Event | NewEvent, mode: ImportMode
) -> tuple[dict[str, object] | None, list[dict[str, object]]]:
    """Parse and validate a school-info CSV for the import mode into (preview data, session rows; empty on errors)."""
    parse_result = parse_csv_file(csv_file)

    if parse_result["errors"]:
        return {
            "errors": parse_result["errors"],
            "warnings": parse_result["warnings"],
            "rows": [],
        }, []

    validation_result = mode.validate(parse_result["rows"], event)

    preview_data: dict[str, object] = {
        "summary": "" if validation_result["errors"] else mode.preview(event, validation_result["teams_to_create"]),
        "errors": validation_result["errors"],
        "warnings": parse_result["warnings"] + validation_result["warnings"],
        "teams_to_create": validation_result["teams_to_create"],
        "can_import": not validation_result["errors"],
    }

    session_rows: list[dict[str, object]] = []
    if preview_data["can_import"]:
        session_rows = [
            asdict(
                SchoolListRow(
                    team_number=row["team_number"],
                    school_name=row["school_name"],
                    contact_email=row["contact_email"],
                    secondary_email=row.get("secondary_email", ""),
                    notes=row.get("notes", ""),
                )
            )
            for row in validation_result["teams_to_create"]
        ]

    return preview_data, session_rows


# The session's import previews by token, so a confirm runs the preview on its page and not another tab's
PREVIEWS_KEY = "school_list_previews"
PREVIEWS_KEPT = 5


def _store_preview(request: HttpRequest, import_data: dict[str, object]) -> str:
    """Keep the preview's rows and event fields for its confirm, dropping the oldest beyond PREVIEWS_KEPT; its token."""
    token = secrets.token_urlsafe(16)
    previews = request.session.get(PREVIEWS_KEY)
    previews = dict(previews) if isinstance(previews, dict) else {}
    previews[token] = import_data
    request.session[PREVIEWS_KEY] = dict(list(previews.items())[-PREVIEWS_KEPT:])
    return token


def _import_error(*errors: str) -> dict[str, object]:
    return {"errors": list(errors), "warnings": [], "can_import": False}


def _upload_again(*problems: str) -> tuple[dict[str, object], None]:
    return _import_error(*problems, "Upload the file again."), None


def _apply_school_info_import(
    import_data: dict[str, object], authentik_username: str
) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    """Re-check the event fields, then apply the stored mode (its service re-checks the event and the teams under the
    school list lock): (preview_data, None) on errors, else (None, results)."""
    stored_rows = import_data.get("teams_to_create")
    event_fields = import_data.get("event")
    rows = None
    if isinstance(stored_rows, list):
        with suppress(TypeError):
            rows = [SchoolListRow(**row) for row in stored_rows]
    if rows is None or not isinstance(event_fields, dict):
        return _upload_again("The uploaded file is no longer available.")
    event_form = ImportEventForm(event_fields, season=Season.objects.active())
    if not event_form.is_valid():
        return _upload_again(*(str(e) for errors in event_form.errors.values() for e in errors))
    event = event_form.event_to_import
    mode = IMPORT_MODES[event_form.import_mode]
    try:
        counts = mode.apply(event, rows, authentik_username)
    except ImportBlockedError as blocked:
        return _import_error(str(blocked)), None
    lines = mode.result(event, counts)
    if isinstance(event, NewEvent) and event.season is not None:
        lines.append(f"Created the {event.season} season and made it the active one.")
    return None, {"lines": lines, **counts}


@require_permission("gold_team")
def school_info_import(request: HttpRequest) -> HttpResponse:
    user = cast(User, request.user)
    authentik_username = user.username

    season = Season.objects.active()
    form = CSVUploadForm()
    event_form = ImportEventForm(season=season)
    preview_data: dict[str, object] | None = None
    import_results: dict[str, object] | None = None
    error = ""

    if request.method == "POST":
        if "upload" in request.POST:
            form = CSVUploadForm(request.POST, request.FILES)
            event_form = ImportEventForm(request.POST, season=season)
            event_valid = event_form.is_valid()
            if form.is_valid() and event_valid:
                event = event_form.event_to_import
                mode = IMPORT_MODES[event_form.import_mode]
                if problem := mode.problem(event):
                    event_form.add_error(None, problem)
                else:
                    csv_file = cast(UploadedFile[bytes], request.FILES["csv_file"])
                    preview_data, session_rows = _parse_school_info_csv(csv_file, event, mode)
                    if preview_data is not None and session_rows:
                        preview_data["token"] = _store_preview(
                            request,
                            {
                                "teams_to_create": session_rows,
                                "event": {name: event_form.data.get(name, "") for name in event_form.fields},
                            },
                        )
                        preview_data["event_label"] = str(event)
                        preview_data["mode_label"] = mode.label.format(event=event)
            if preview_data is None:
                ask_for_the_file_again(form, "csv_file")

        elif "confirm" in request.POST:
            stored = request.session.get(PREVIEWS_KEY)
            previews: dict[str, object] = stored if isinstance(stored, dict) else {}
            confirm_form = ImportConfirmForm(request.POST)
            token = confirm_form.cleaned_data["preview"] if confirm_form.is_valid() else ""
            import_data = previews.get(token)
            if isinstance(import_data, dict):
                preview_data, import_results = _apply_school_info_import(import_data, authentik_username)
                if import_results is not None:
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
            "active_season": season,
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
