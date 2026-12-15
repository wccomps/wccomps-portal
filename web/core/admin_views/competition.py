import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial
from typing import cast

from django.contrib.auth.models import User
from django.core.exceptions import BadRequest
from django.db import transaction
from django.http import HttpRequest, HttpResponse, HttpResponseBase, JsonResponse, StreamingHttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils.formats import date_format
from django.views.decorators.http import require_POST
from registration.close_out_checks import close_out_warnings
from registration.models import Event
from registration.services import (
    CloseOutError,
    TeamFix,
    cancel_event,
    cancel_event_problem,
    clear_leftover_data,
    clear_leftovers_problem,
    close_out_capture,
    close_out_event,
    close_out_problem,
    close_out_target_problem,
    recovery_event_revision,
    recovery_events,
)
from registration.stage import EventStage, event_stage
from scoring.models import QuotientMetadataCache

from core.admin_views.event_panel import event_facts, event_panel
from core.admin_views.places import (
    Anchor,
    Section,
    SetupSection,
    ids,
    section_partial,
    setup_url,
)
from core.admin_views.readiness import READINESS_FIXES, action_readiness_check, fix_group_membership, sync_quotient
from core.authentik_manager import AuthentikAPIError, AuthentikManager, reason_for
from core.authentik_utils import credentials_csv, reset_teams_credentials
from core.competition_utils import WipedData, competition_data_counts
from core.errors import json_endpoint
from core.forms import (
    ActionForm,
    AppSlugForm,
    CancelEventForm,
    CloseOutForm,
    CloseOutTargetForm,
    ResetPasswordsForm,
    SetMaxMembersForm,
    StartMessageForm,
    TypedConfirmForm,
)
from core.models import MAX_TEAM_MEMBERS_LIMIT, CompetitionConfig
from core.services.competition import (
    KEEP,
    ConfigEditError,
    RunOutcome,
    edit_controlled_app,
    run_competition,
    set_max_members,
    set_schedule,
    set_start_message,
)
from core.services.ops import notify_ops
from core.utils import Stepped, drain, ndjson_done, run_detached
from core.utils import ndjson_progress as _progress
from team.models import active_team_numbers, single_account

from ..auth_utils import require_permission
from ..utils import DEFAULT_TIMEZONE, TIMEZONE_CHOICES, UnknownTimezoneError, parse_datetime_to_utc

logger = logging.getLogger(__name__)


def _action_set_max_members(request: HttpRequest, authentik_username: str) -> JsonResponse:
    form = SetMaxMembersForm(request.POST)
    if not form.is_valid():
        raise BadRequest(f"Max members must be 1-{MAX_TEAM_MEMBERS_LIMIT}")

    max_members = form.cleaned_data["max_members"]
    set_max_members(max_members, authentik_username)
    return JsonResponse({"success": True, "message": f"Max members set to {max_members}"})


def _action_set_start_message(request: HttpRequest, authentik_username: str) -> JsonResponse:
    form = StartMessageForm(request.POST)
    if not form.is_valid():
        raise BadRequest(form.errors["start_message"][0])

    message = form.cleaned_data["start_message"]
    set_start_message(message, authentik_username)
    return JsonResponse(
        {"success": True, "message": "Start message saved" if message.strip() else "Start message cleared"}
    )


def _edit_controlled_app(request: HttpRequest, authentik_username: str, *, add: bool) -> JsonResponse:
    """Add or remove one controlled app against the CURRENT stored list, so a stale page can't drop others."""
    form = AppSlugForm(request.POST)
    if not form.is_valid():
        raise BadRequest("Please provide an app slug")
    slug = form.cleaned_data["app_slug"]
    # Start and Stop's lookup: the picker's provider list misses apps without a provider
    if add:
        try:
            with AuthentikManager() as manager:
                app = manager.get_application_by_slug(slug)
        except AuthentikAPIError as e:
            return JsonResponse(
                {"success": False, "message": f"Could not ask Authentik about '{slug}': {reason_for(e)}"}
            )
        if app is None:
            raise BadRequest(f"No Authentik application with the slug '{slug}'")

    apps = edit_controlled_app(slug, authentik_username, add=add)
    verb = "Added" if add else "Removed"
    return JsonResponse({"success": True, "message": f"{verb} {slug}", "apps": apps})


@transaction.atomic
def _action_set_schedule(request: HttpRequest, authentik_username: str) -> JsonResponse:
    from core.forms import SetScheduleForm

    form = SetScheduleForm(request.POST)
    if not form.is_valid():
        first_error = next(iter(form.errors.values()), ["Invalid schedule data"])
        raise BadRequest(str(first_error[0]))

    start_dt = form.cleaned_data["start_datetime"]
    start_tz = form.cleaned_data.get("start_timezone") or DEFAULT_TIMEZONE
    end_dt = form.cleaned_data["end_datetime"]
    end_tz = form.cleaned_data.get("end_timezone") or DEFAULT_TIMEZONE

    try:
        start_time = parse_datetime_to_utc(start_dt, start_tz) if start_dt else None
        end_time = parse_datetime_to_utc(end_dt, end_tz) if end_dt else None
    except UnknownTimezoneError as e:
        raise BadRequest(str(e)) from e
    except ValueError:
        raise BadRequest("Invalid datetime format") from None
    try:
        set_schedule(authentik_username, start=start_time or KEEP, end=end_time or KEEP)
    except ConfigEditError as e:
        raise BadRequest(str(e)) from e

    parts = [f"start={start_time.isoformat()}" if start_time else "", f"end={end_time.isoformat()}" if end_time else ""]
    message = "Schedule updated: " + ", ".join(p for p in parts if p)
    notify_ops(f"{authentik_username}: {message}", actor=authentik_username)
    return JsonResponse({"success": True, "message": message})


@transaction.atomic
def _clear_schedule_time(request: HttpRequest, authentik_username: str, *, start: bool) -> JsonResponse:
    if start:
        set_schedule(authentik_username, start=None)
    else:
        set_schedule(authentik_username, end=None)
    message = f"Scheduled {'start' if start else 'stop'} cleared"
    notify_ops(f"{authentik_username}: {message}", actor=authentik_username)
    return JsonResponse({"success": True, "message": message})


def _stream_competition_run(enable: bool, authentik_username: str) -> Iterator[str]:
    """Stream run_competition's progress as NDJSON, then tell the ops channel how it went."""
    steps = Stepped(run_competition(enable, authentik_username))
    for step in steps:
        yield _progress(step.message, step.current, step.total, ok=step.ok)
    result = steps.result

    verb = "Started" if enable else "Stopped"
    # A partial run is not a success: report it as a failure so the page keeps the ✗ lines up instead of reloading
    match result.outcome:
        case RunOutcome.REFUSED | RunOutcome.ERRORED:
            message, complete = result.summary(), False
        case RunOutcome.INCOMPLETE:
            ops = f"**Competition {verb} (incomplete)** by {authentik_username} (web)\n{result.summary()}"
            notify_ops(ops, actor=authentik_username)
            message, complete = f"Incomplete: run {'Start' if enable else 'Stop'} again.\n{result.summary()}", False
        case RunOutcome.SCORE_SYNC_FAILED | RunOutcome.COMPLETE:
            complete = result.outcome is RunOutcome.COMPLETE
            status = "" if complete else " (score sync failed)"
            ops = f"**Competition {verb}{status}** by {authentik_username} (web)\n{result.summary()}"
            notify_ops(ops, actor=authentik_username)
            message = result.summary()
    yield ndjson_done(message, success=complete)


def _toggle_competition(request: HttpRequest, authentik_username: str, *, enable: bool) -> StreamingHttpResponse:
    if enable:
        stage = event_stage()
        if stage.played and not stage.running:
            form = TypedConfirmForm(request.POST)
            if not form.is_valid():
                return StreamingHttpResponse(
                    iter([ndjson_done(form.first_error(), success=False)]), content_type="application/x-ndjson"
                )
    return StreamingHttpResponse(
        run_detached(_stream_competition_run(enable, authentik_username)), content_type="application/x-ndjson"
    )


def _action_clear_leftover_data(request: HttpRequest, authentik_username: str) -> JsonResponse:
    _require_typed_confirmation(request)
    try:
        wiped = clear_leftover_data(authentik_username)
    except CloseOutError as e:
        raise BadRequest(str(e)) from e
    return JsonResponse(
        {
            "success": True,
            "message": f"Leftover data cleared. Deleted: {_wiped_summary(wiped)}. Next: {event_stage().next_step}",
        }
    )


def _action_cancel_event(request: HttpRequest, authentik_username: str) -> JsonResponse:
    form = CancelEventForm(request.POST)
    if not form.is_valid():
        raise BadRequest(form.first_error())
    try:
        event = cancel_event(form.cleaned_data["open_event"], authentik_username)
    except CloseOutError as e:
        raise BadRequest(str(e)) from e
    return JsonResponse(
        {"success": True, "message": f"{event.name} cancelled. The school list stays. Next: {event_stage().next_step}"}
    )


def _require_typed_confirmation(request: HttpRequest) -> None:
    form = TypedConfirmForm(request.POST)
    if not form.is_valid():
        raise BadRequest(form.first_error())


def _wiped_summary(wiped: WipedData) -> str:
    summary = ", ".join(f"{v} {k}" for k, v in wiped.deleted.items() if v > 0) or "No data to delete"
    if wiped.ticket_counters_reset:
        summary += f"; {wiped.ticket_counters_reset} team ticket counters reset"
    return summary


def _action_reset_passwords(request: HttpRequest, authentik_username: str) -> JsonResponse:
    form = ResetPasswordsForm(request.POST)
    if not form.is_valid():
        error_msg = "; ".join(str(e) for errors in form.errors.values() for e in errors)
        raise BadRequest(error_msg)

    team_numbers = form.cleaned_data["team_numbers"] or active_team_numbers()
    # Every batch reaches the browser in this one response, or none does
    result = drain(reset_teams_credentials(team_numbers, authentik_username, hand_over_each=False))
    password_list = result.password_list
    csv_content = (
        credentials_csv((username, password) for _num, username, password in password_list) if password_list else ""
    )

    return JsonResponse({"success": result.complete, "message": result.summary(), "csv": csv_content})


def _stream_close_out(target: Event, authentik_username: str, preview: str, roster_reviewed: bool) -> Iterator[str]:
    yield _progress("Closing out: freezing the results, then clearing the live data", 1, 1)
    try:
        outcome = close_out_event(target, authentik_username, preview=preview, roster_reviewed=roster_reviewed)
    except CloseOutError as e:
        yield ndjson_done(str(e), success=False)
        return
    yield ndjson_done(
        f"Closed out {outcome.event.name}: archived {outcome.results} school result(s), "
        f"deleted {_wiped_summary(outcome.wiped)}. Next: {event_stage().next_step}"
    )


def _action_close_out_check(request: HttpRequest, authentik_username: str) -> JsonResponse:
    """Load the selected cards and notices separately so a slow or failed preview cannot block Start or Stop."""
    try:
        stage = event_stage()
        problem = close_out_problem(stage)
        fixes = []
        capture = None
        recovery_target = None
        if not problem and stage.event is None:
            target_form = CloseOutTargetForm(request.POST)
            if target_form.is_valid():
                recovery_target = cast(Event, target_form.cleaned_data["event"])
                if request.POST.get("revision") != recovery_event_revision(recovery_target):
                    problem = "This event changed since the page loaded. Reload the page to review it."
                else:
                    problem = close_out_target_problem(recovery_target, stage)
            else:
                problem = str(target_form.errors["event"][0])
        elif (
            not problem
            and stage.event
            and (request.POST.get("revision") or request.POST.get("event") not in (None, str(stage.event.pk)))
        ):
            problem = "The open event changed. Reload the page before reviewing Close Out."
        if not problem:
            try:
                capture = close_out_capture(stage.event)
            except CloseOutError as exc:
                problem = str(exc)
                fixes = [link for fix in exc.fixes for link in _fix_links(fix)]
        notices = close_out_warnings(stage.event, capture)
        warnings = [{"text": w.text, "url": reverse(w.url_name) if w.url_name else None} for w in notices]
        selected = (
            []
            if capture is None
            else [
                f"{row['school']} (Team {row['slot']}): "
                + (
                    "No official card"
                    if (card := capture.cards.get(row["school_id"])) is None
                    else (f"{'Unranked' if card[0].rank is None else f'Rank {card[0].rank}'}, {card[0].total} points")
                )
                for row in capture.roster
            ]
        )
        preview = capture.preview(stage.event, notices, recovery_target=recovery_target) if capture is not None else ""
    except Exception:
        logger.exception("Close-out check failed")
        return JsonResponse({"error": CLOSE_OUT_CHECK_FAILED}, status=500)
    return JsonResponse(
        {
            "success": True,
            "problem": problem,
            "fixes": fixes,
            "warnings": warnings,
            "event": str(stage.event.pk) if stage.event else "",
            "preview": preview,
            "recovery_event": (
                f"{recovery_target} — {date_format(recovery_target.date)}" if preview and recovery_target else ""
            ),
            "selected": selected,
            "roster_confirmation": (
                CloseOutForm.ROSTER_CONFIRMATION
                if capture and (recovery_target is not None or capture.requires_roster_review)
                else ""
            ),
            "heading": "Saved school scorecards" if capture and capture.saved else "Current official school scorecards",
        }
    )


# The Before you close out section shows it when the on-demand check fails
CLOSE_OUT_CHECK_FAILED = "Couldn't preview Close Out. Reload and review the results before confirming."


def _fix_links(fix: TeamFix) -> list[dict[str, str]]:
    """Links to where the team's Close Out problem is fixed."""
    places = [
        (fix.activate, "Activate Team", "admin_team_detail"),
        (fix.enter_school, "enter its school", "school_info_edit"),
        (fix.remove_school, "remove its school", "school_info_remove"),
    ]
    return [
        {"text": f"Team {fix.team_number}: {text}", "url": reverse(url_name, args=[fix.team_number])}
        for offered, text, url_name in places
        if offered
    ]


def _action_close_out_event(request: HttpRequest, authentik_username: str) -> StreamingHttpResponse:
    form = CloseOutForm(request.POST)
    if not form.is_valid():
        return StreamingHttpResponse(
            iter([ndjson_done(form.first_error(), success=False)]), content_type="application/x-ndjson"
        )
    return StreamingHttpResponse(
        run_detached(
            _stream_close_out(
                form.cleaned_data["event"],
                authentik_username,
                form.cleaned_data["preview"],
                form.cleaned_data["confirm"] == CloseOutForm.ROSTER_CONFIRMATION,
            )
        ),
        content_type="application/x-ndjson",
    )


_COMPETITION_ACTION_HANDLERS: dict[str, Callable[[HttpRequest, str], HttpResponseBase]] = {
    "close_out_event": _action_close_out_event,
    "close_out_check": _action_close_out_check,
    "set_max_members": _action_set_max_members,
    "set_start_message": _action_set_start_message,
    "add_app": partial(_edit_controlled_app, add=True),
    "remove_app": partial(_edit_controlled_app, add=False),
    "set_schedule": _action_set_schedule,
    "clear_start_time": partial(_clear_schedule_time, start=True),
    "clear_end_time": partial(_clear_schedule_time, start=False),
    "start_competition": partial(_toggle_competition, enable=True),
    "stop_competition": partial(_toggle_competition, enable=False),
    "clear_leftover_data": _action_clear_leftover_data,
    "cancel_event": _action_cancel_event,
    "reset_passwords": _action_reset_passwords,
    "sync_quotient": sync_quotient,
    "fix_group_membership": fix_group_membership,
    "readiness_check": action_readiness_check,
}


@dataclass(frozen=True)
class LiveNumbers:
    """What the competition page shows while the competition runs: a few counts from a fixed number of queries."""

    unresolved_tickets: int  # Open or claimed
    # Team accounts the last start turned on, and how many it tried; None when no start is recorded
    accounts: tuple[int, int] | None


def _live_numbers() -> LiveNumbers:
    from ticketing.models import Ticket

    unresolved = Ticket.objects.filter(status__in=(Ticket.STATUS_OPEN, Ticket.STATUS_CLAIMED)).count()
    return LiveNumbers(unresolved, CompetitionConfig.get_config().last_start_accounts)


def _live_context(stage: EventStage) -> dict[str, object]:
    return {
        "live": _live_numbers(),
        "quotient_metadata": QuotientMetadataCache.objects.first(),
        "scoring_engine_url": setup_url(SetupSection.SCORING_ENGINE),
    }


def _close_out_context(stage: EventStage) -> dict[str, object]:
    refusal = close_out_problem(stage)
    targets = recovery_events(stage) if not refusal else []
    if not refusal and stage.event is None and not targets:
        refusal = "No unused event in the active season. Set up the event this competition was played for on Seasons."
    return {
        "close_out_check_failed": CLOSE_OUT_CHECK_FAILED,
        "recovery_events": [(event, recovery_event_revision(event)) for event in targets],
        "can_close_out": not refusal,
        "close_out_refusal": refusal,
    }


# The data each competition page section needs beyond the Event and Steps sections
SECTION_CONTEXT: dict[Section, Callable[[EventStage], dict[str, object]]] = {
    Section.LIVE: _live_context,
    Section.CLOSE_OUT: _close_out_context,
}


@require_permission("admin", "gold_team")
def admin_competition(request: HttpRequest) -> HttpResponse:
    stage = event_stage()
    panel = event_panel(event_facts(stage))
    can_cancel = not cancel_event_problem(stage)
    can_clear = not clear_leftovers_problem(stage)
    # Resetting passwords needs a team's one account: with several, they're managed in Authentik
    can_reset = single_account()
    advanced = [
        name
        for name, shown in (
            ("reset team passwords", can_reset),
            ("start the competition again", panel.reopen_offered),
            ("cancel the event", can_cancel),
            ("clear leftover data", can_clear),
        )
        if shown
    ]
    context: dict[str, object] = {
        "panel": panel,
        "anchors": ids(Anchor),
        "advanced_heading": f"Advanced: {', '.join(advanced)}" if advanced else "Advanced",
        "can_reset": can_reset,
        "can_cancel": can_cancel,
        "can_clear": can_clear,
        "leftovers": _wiped_summary(competition_data_counts()) if can_clear else "",
    }
    if (section := panel.section) is not None:
        context["section_partial"] = section_partial(section)
        if section in SECTION_CONTEXT:
            context |= SECTION_CONTEXT[section](stage)
    return render(request, "admin/competition.html", context)


@require_permission("admin", "gold_team")
def admin_competition_setup(request: HttpRequest) -> HttpResponse:
    """Saves go through admin_competition_action, like the competition page's."""
    return render(
        request,
        "admin/competition_setup.html",
        {
            "config": CompetitionConfig.get_config(),
            "timezone_choices": TIMEZONE_CHOICES,
            "default_timezone": DEFAULT_TIMEZONE,
            "quotient_metadata": QuotientMetadataCache.objects.first(),
            "start_message_max_length": StartMessageForm.MAX_LENGTH,
            "sections": ids(SetupSection),
        },
    )


@json_endpoint
@require_permission("admin", "gold_team")
def admin_competition_apps(request: HttpRequest) -> JsonResponse:
    """Suggestions for the add-app field, fetched after the page renders (the call takes ~1s).

    Lists every app with a provider (see AuthentikManager.list_applications). A slug with no provider
    (e.g. a launcher-only app) won't appear but can still be typed; add validates it by direct lookup.
    Authentik's failure comes back as 200: the request was fine, and the page says why the list is empty.
    """
    try:
        with AuthentikManager() as manager:
            return JsonResponse({"apps": manager.list_applications()})
    except AuthentikAPIError as e:
        return JsonResponse({"error": reason_for(e)})


@json_endpoint
@require_POST
@require_permission("admin", "gold_team")
def admin_competition_action(request: HttpRequest) -> HttpResponseBase:
    user = cast(User, request.user)
    form = ActionForm(request.POST)
    if not form.is_valid():
        raise BadRequest("No action specified")
    action = form.cleaned_data["action"]
    handler = _COMPETITION_ACTION_HANDLERS.get(action)
    if not handler:
        raise BadRequest("Unknown action")
    if form.cleaned_data["readiness_fix"] and action not in READINESS_FIXES:
        raise BadRequest("Not a readiness fix")

    return handler(request, user.username)
