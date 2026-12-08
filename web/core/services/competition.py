"""Competition configuration services, and starting and stopping the competition."""

import logging
import threading
from collections.abc import Callable, Generator, Iterator
from contextlib import aclosing, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum, StrEnum
from typing import ClassVar

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, OperationalError, connection, connections, transaction
from django.db.models import Exists, OuterRef, Q
from registration.locks import school_list_lock
from registration.models import Event

from core.authentik_utils import set_team_account_active
from core.heartbeat import beat
from core.models import MAX_TEAM_MEMBERS_LIMIT, AuditLog, CompetitionConfig, QueuedTask
from core.queued_tasks import BroadcastMessage, CompetitionStatusChanged, SyncQuotientMetadata
from core.services.ops import notify_ops
from core.team_accounts import accounts_by_team, blueteam_kinds, team_folder
from core.utils import BlockingSteps, advisory_lock, format_competition_time
from team.models import MAX_TEAMS, Team, active_team_numbers, team_username

logger = logging.getLogger(__name__)

START_MESSAGE_SENDER = "Black Team"
COUNTDOWN_SENDER = "Gold Team"

# The audit action a start records, with the team accounts it turned on (accounts_ok) and could not (accounts_failed)
COMPETITION_STARTED = "competition_started"
# The audit action a stop records, with the same details
COMPETITION_STOPPED = "competition_stopped"
# A start's reason for an active team whose group has no account matching its pattern, or that has no group
NO_TEAM_ACCOUNT = "no team account in its group"
# The same reason in team folder mode
NO_FOLDER_ACCOUNT = "no team account in the team folder"
TIMER_GAVE_UP = "competition_timer_gave_up"
COMPETITION_COUNTDOWN_QUEUED = "competition_countdown_queued"

TIMER_ACTOR = "timer"
# Attempts the timer makes at one scheduled start or stop, one a tick, while it is left incomplete or errored
TIMER_ATTEMPTS = 4
# The timer retries only within this long of its first attempt, so a restart never resumes a stale one
TIMER_RETRY_WINDOW = timedelta(hours=1)
COUNTDOWN_WINDOW = timedelta(minutes=5)
COUNTDOWN_MILESTONES: tuple[tuple[int, str], ...] = (
    (60, "1 hour"),
    (30, "30 minutes"),
)
# Minutes before the scheduled start at which the preflight report is queued for ops
PREFLIGHT_REPORT_MINUTES = (30, 10)

# Arbitrary, but fixed; CLAUDE.md says how to free it from a stuck holder
COMPETITION_RUN_LOCK_ID = 7_261_640_003
RUN_IN_PROGRESS = "A close out or another start or stop is running. Try again when it finishes."
RUN_SUPERSEDED = "The schedule or the timer's series changed since the timer planned this attempt"
STEPPED_ACROSS_THREADS = "run_competition must be stepped on the thread that took the run lock"
_LOCK_NOT_AVAILABLE = "55P03"


class RunOutcome(StrEnum):
    REFUSED = "refused"  # Another run or a close out held the run lock, or the timer's plan went stale
    ERRORED = "errored"  # It stopped before changing anything it could record
    INCOMPLETE = "incomplete"  # It left an app or account unchanged
    SCORE_SYNC_FAILED = "score_sync_failed"  # Stop closed access; retry the score import alone
    COMPLETE = "complete"


@dataclass(frozen=True)
class Attempt:
    """The timer's next attempt at a scheduled start (enable=True) or stop; number 1 when the schedule is due."""

    enable: bool
    number: int
    first_started: datetime
    schedule: datetime | None  # The scheduled time the series carries out


@dataclass(frozen=True)
class GiveUp:
    """The timer stops retrying its series; attempt is the last one it made."""

    enable: bool
    attempt: int
    first_started: datetime
    schedule: datetime | None
    reason: str


type TimerPlan = Attempt | GiveUp


@dataclass(frozen=True)
class CompetitionStep:
    """One unit of progress while starting or stopping the competition."""

    message: str
    current: int
    total: int
    ok: bool = True


@dataclass
class CompetitionRunResult:
    """What starting (enable=True) or stopping the competition did."""

    enable: bool
    controlled_apps: list[str] = field(default_factory=list)
    apps_ok: list[str] = field(default_factory=list)
    apps_failed: list[tuple[str, str | None]] = field(default_factory=list)
    accounts_total: int = 0
    accounts_ok: int = 0
    accounts_failed: int = 0
    account_failures: list[tuple[str, str]] = field(default_factory=list)
    nextcloud_ok: int = 0
    nextcloud_failed: list[tuple[str, str]] = field(default_factory=list)
    scores_synced: bool | None = None  # The stop's Quotient service score sync; None on a start
    score_sync_error: str | None = None
    metadata_sync_queued: bool = False  # The start queued the worker's Quotient metadata sync
    start_message_queued: bool = False
    error: str | None = None
    refused: bool = False

    @property
    def outcome(self) -> RunOutcome:
        if self.refused:
            return RunOutcome.REFUSED
        if self.error is not None:
            return RunOutcome.ERRORED
        if self.has_failures:
            return RunOutcome.INCOMPLETE
        return RunOutcome.SCORE_SYNC_FAILED if self.scores_synced is False else RunOutcome.COMPLETE

    @property
    def has_failures(self) -> bool:
        """Some app binding, team account or Nextcloud account didn't change: the run finished, but not completely."""
        return bool(self.apps_failed) or self.accounts_failed > 0 or bool(self.nextcloud_failed)

    def summary(self) -> str:
        if self.error:
            return self.error
        verb = "enabled" if self.enable else "disabled"
        lines = [f"Applications {verb}: {len(self.apps_ok)}/{len(self.controlled_apps)}"]
        if self.apps_ok:
            lines.append(f"Done: {', '.join(self.apps_ok)}")
        lines.extend(f"Failed: {app}: {error}" for app, error in self.apps_failed)
        accounts = f"Accounts {verb}: {self.accounts_ok}/{self.accounts_total}"
        if self.accounts_failed:
            accounts += f" ({self.accounts_failed} failed)"
        lines.append(accounts)
        # Before the per-account failure lines: the ops post is cut from the end at Discord's limit.
        if self.scores_synced is True:
            lines.append("Quotient service scores: synced")
        elif self.scores_synced is False:
            lines.append(f"Quotient service scores: sync failed: {self.score_sync_error}")
            if not self.has_failures:
                lines.append("Retry Sync Service Scores on the Scoring setup page.")
        lines.extend(f"Failed: {username}: {error}" for username, error in self.account_failures)
        if self.nextcloud_ok or self.nextcloud_failed:
            nc_total = self.nextcloud_ok + len(self.nextcloud_failed)
            lines.append(f"Nextcloud accounts provisioned: {self.nextcloud_ok}/{nc_total}")
            lines.extend(f"Failed Nextcloud: {username}: {error}" for username, error in self.nextcloud_failed)
        if self.metadata_sync_queued:
            lines.append("Quotient metadata sync queued")
        if self.start_message_queued:
            lines.append("Start message queued for every active team")
        return "\n".join(lines)


def run_competition(
    enable: bool, actor: str, timer: Attempt | None = None
) -> Generator[CompetitionStep, None, CompetitionRunResult]:
    """Start (enable=True) or stop the competition under the run lock, yielding progress (see _run); step it on one
    thread. Refused when the lock is held or the timer's plan went stale."""
    with run_lock() as locked:
        if not locked:
            return CompetitionRunResult(enable=enable, error=RUN_IN_PROGRESS, refused=True)
        return (yield from _locked_run(enable, actor, timer))


async def arun_competition(enable: bool, actor: str, timer: Attempt | None = None) -> CompetitionRunResult:
    """run_competition from async code: a step at a time on a pool thread of its own, beating the caller's heartbeat
    after each."""
    async with aclosing(BlockingSteps(run_competition(enable, actor, timer))) as steps:
        async for _step in steps:
            beat()
        return steps.result


def _locked_run(
    enable: bool, actor: str, timer: Attempt | None
) -> Generator[CompetitionStep, None, CompetitionRunResult]:
    owner = threading.get_ident()
    if timer is not None and not _plan_still_holds(timer, CompetitionConfig.get_config()):
        return CompetitionRunResult(enable=enable, error=RUN_SUPERSEDED, refused=True)
    planned = _current_series()
    steps = _run(enable, actor, timer, planned)
    try:
        while True:
            try:
                step = next(steps)
            except StopIteration as finished:
                result: CompetitionRunResult = finished.value
                break
            yield step
            if threading.get_ident() != owner:
                raise RuntimeError(STEPPED_ACROSS_THREADS)
    except Exception:
        if timer is not None:
            _write_series(timer, planned, _series(timer))
        raise
    if timer is not None and result.outcome is RunOutcome.ERRORED:
        _write_series(timer, planned, _series(timer))
    return result


@contextmanager
def run_lock() -> Iterator[bool]:
    """Try the run lock for this thread's connection, outside any transaction; yields whether it was taken. It is
    released on that connection even when a run is wrongly stepped to its end on another thread, which assumes the
    owning thread is idle meanwhile."""
    db = connections[DEFAULT_DB_ALIAS]
    owner = threading.get_ident()
    elsewhere = False
    try:
        with advisory_lock(COMPETITION_RUN_LOCK_ID, conn=db) as locked:
            try:
                yield locked
            finally:
                elsewhere = threading.get_ident() != owner
                if elsewhere:
                    db.inc_thread_sharing()
    finally:
        if elsewhere:
            db.dec_thread_sharing()


def end_timer_series(enable: bool) -> None:
    """End a live timer series for a start (True) or stop: a new schedule replaces what it was carrying out."""
    CompetitionConfig.objects.filter(pk=CompetitionConfig.get_config().pk, timer_series_enable=enable).update(
        **no_timer_series()
    )


def _plan_still_holds(attempt: Attempt, config: CompetitionConfig) -> bool:
    if attempt.number == 1:
        if attempt.enable:
            return attempt.schedule == config.competition_start_time and config.should_enable_applications()
        return attempt.schedule == config.competition_end_time and config.should_disable_applications()
    return (config.timer_series_enable, config.timer_series_attempt, config.timer_series_started) == (
        attempt.enable,
        attempt.number - 1,
        attempt.first_started,
    )


def _current_series() -> dict[str, object]:
    series: dict[str, object] = (
        CompetitionConfig.objects.filter(pk=CompetitionConfig.get_config().pk).values(*no_timer_series()).get()
    )
    return series


def _write_series(timer: Attempt, planned: dict[str, object], series: dict[str, object]) -> None:
    """Record series, unless the series changed since the timer planned this attempt or an admin set a new time for
    its direction meanwhile."""
    schedule = "competition_start_time" if timer.enable else "competition_end_time"
    kept = Q(**{schedule: timer.schedule})
    if timer.number > 1:
        # Attempt 1 cleared it; until then, clearing it (a cleanup) ends the series too
        kept |= Q(**{f"{schedule}__isnull": True})
    CompetitionConfig.objects.filter(kept, pk=CompetitionConfig.get_config().pk, **planned).update(**series)


def no_timer_series() -> dict[str, object]:
    """The fields of a config with no timer series."""
    return {
        "timer_series_enable": None,
        "timer_series_attempt": 0,
        "timer_series_started": None,
        "timer_series_schedule": None,
    }


def _series(attempt: Attempt) -> dict[str, object]:
    return {
        "timer_series_enable": attempt.enable,
        "timer_series_attempt": attempt.number,
        "timer_series_started": attempt.first_started,
        "timer_series_schedule": attempt.schedule,
    }


@transaction.atomic
def _freeze_roster(event: Event, running: bool) -> str:
    """Freeze the setup roster and record only the slots with evidence of earlier play."""
    from orange_team.models import OrangeAssignment, OrangeAssignmentResult
    from registration.stage import scored_teams
    from scoring.models import IncidentReport, InjectScore, OrangeTeamScore, RedTeamScore, ServiceDetail, ServiceScore

    from ticketing.models import Ticket

    if running:
        event.roster_state = Event.RosterState.LEGACY
    else:
        assignments = event.team_assignments

        # Only at first Start: don't take an evidence snapshot while a score write is in flight.
        tables = (
            IncidentReport,
            InjectScore,
            OrangeAssignment,
            OrangeAssignmentResult,
            OrangeTeamScore,
            RedTeamScore,
            RedTeamScore.affected_teams.through,
            ServiceDetail,
            ServiceScore,
            Ticket,
        )
        with connection.cursor() as cursor:
            names = ", ".join(connection.ops.quote_name(model._meta.db_table) for model in tables)
            cursor.execute(f"LOCK TABLE {names} IN SHARE MODE NOWAIT")

        scored = scored_teams()
        team = OuterRef("pk")
        earlier = Team.objects.filter(
            Q(pk__in=scored.values("pk")) | Exists(OrangeAssignment.objects.filter(team=team).exclude(status="pending"))
        )
        if earlier.exclude(pk__in=assignments.values("team_id")).exists():
            return (
                "Some teams with scores or pending scoring have no school in this event. "
                "Reconcile those slots before starting."
            )
        if not event.results.exists():
            # Admin can turn any existing ticket into a charge, regardless of its current status or points.
            tickets = Ticket.objects.filter(team=OuterRef("team_id"))
            assignments.filter(Q(team_id__in=earlier.values("pk")) | Exists(tickets)).update(
                prestart_score_evidence=True
            )
        event.roster_state = Event.RosterState.FROZEN
    event.save(update_fields=["roster_state", "updated_at"])
    return ""


def _run(
    enable: bool, actor: str, timer: Attempt | None, planned: dict[str, object]
) -> Generator[CompetitionStep, None, CompetitionRunResult]:
    """Start (enable=True) or stop the competition, yielding progress.

    Toggles each controlled application's BlueTeam binding and the team accounts (start enables the
    active teams' accounts; stop disables every team account), refreshes stored groups so permissions
    follow at once, syncs final service scores from Quotient on stop, then records the new state and an audit entry,
    queueing a status refresh with them and, on start, the worker's Quotient metadata sync (which reads Proxmox and
    pushes to aweful-proxy, so a start needs neither). The first start of an event also queues the start message to
    every active team. Blocking (Authentik, Nextcloud and Quotient HTTP): async callers run it in a thread.
    """
    from django.contrib.auth.models import User
    from scoring.models import ServiceCorrectionBatch
    from scoring.quotient_sync import sync_service_scores

    from core.authentik_manager import AuthentikAPIError, AuthentikManager, reason_for
    from core.nextcloud import NextcloudAPIError, NextcloudManager, nextcloud_configured
    from core.nextcloud import reason_for as nextcloud_reason_for
    from core.services.user_groups import refresh_user_groups

    # Commit before contacting external services: a partial Start must still freeze the roster.
    with transaction.atomic() if enable else nullcontext():
        if enable:
            school_list_lock()
        config = CompetitionConfig.get_config()
        began_with = config.competition_start_time
        result = CompetitionRunResult(enable=enable, controlled_apps=list(config.controlled_applications))
        if enable and timer is not None and not _plan_still_holds(timer, config):
            return CompetitionRunResult(enable=enable, error=RUN_SUPERSEDED, refused=True)
        event = Event.objects.open() if enable else None
        if event is not None and ServiceCorrectionBatch.objects.filter(event=event, revoked_at__isnull=True).exists():
            return CompetitionRunResult(
                enable=enable,
                error="Revoke the active service correction before restarting the competition.",
                refused=True,
            )
        if not result.controlled_apps:
            result.error = "No controlled applications configured"
            return result
        if enable:
            numbers = active_team_numbers()
            if event is not None:
                unassigned = set(numbers).difference(event.team_assignments.values_list("team__team_number", flat=True))
                if unassigned:
                    missing = ", ".join(f"{number:02d}" for number in sorted(unassigned))
                    remedy = (
                        "Deactivate those slots before restarting this event."
                        if event.roster_is_locked
                        else "Assign a school or deactivate those slots before Start."
                    )
                    return CompetitionRunResult(
                        enable=enable,
                        error=f"Active team slots have no school: {missing}. {remedy}",
                        refused=True,
                    )
            if event is not None and event.roster_state == Event.RosterState.SETUP:
                try:
                    roster_problem = _freeze_roster(event, config.applications_enabled)
                except OperationalError as e:
                    if getattr(e.__cause__, "pgcode", None) != _LOCK_NOT_AVAILABLE:
                        raise
                    result.error = "Scoring data is being saved. Try Start again when it finishes."
                    return result
                if roster_problem:
                    return CompetitionRunResult(enable=enable, error=roster_problem, refused=True)
        else:
            # Stop also disables any accounts left enabled for inactive teams.
            numbers = list(range(1, MAX_TEAMS + 1))

    verb = "Enabled" if enable else "Disabled"
    provision_nextcloud = enable and nextcloud_configured()
    with AuthentikManager() as manager:
        # One step per team account; when Authentik couldn't list them, one failed step per team. On start, an active
        # team with no account is one failed step; a stop skips it, having nothing to disable.
        account_steps: list[tuple[str, str | None]] = []  # (username, None) or (team, why it has no account)
        try:
            accounts = accounts_by_team(manager, numbers)
        except AuthentikAPIError as e:
            logger.warning(f"Failed to list the team accounts: {e}")
            account_steps = [(f"team {n:02d}", reason_for(e)) for n in numbers]
        else:
            no_account = NO_FOLDER_ACCOUNT if team_folder() else NO_TEAM_ACCOUNT
            for number in numbers:
                matched = accounts[number].matched
                account_steps.extend((username, None) for username in matched)
                if not matched and enable:
                    account_steps.append((f"team {number:02d}", no_account))
        result.accounts_total = len(account_steps)
        total = len(result.controlled_apps) + len(account_steps) + 2 + (1 if provision_nextcloud else 0)
        step = 0
        for slug in result.controlled_apps:
            step += 1
            try:
                manager.set_application_enabled(slug, enable, blueteam_kinds())
            except AuthentikAPIError as e:
                logger.warning(f"Failed to {'enable' if enable else 'disable'} application '{slug}': {e}")
                why = reason_for(e)
                result.apps_failed.append((slug, why))
                yield CompetitionStep(f"Failed {slug}: {why}", step, total, ok=False)
            else:
                result.apps_ok.append(slug)
                yield CompetitionStep(f"{verb} {slug}", step, total)

        for name, problem in account_steps:
            step += 1
            if problem is None:
                try:
                    set_team_account_active(manager, name, enable)
                except AuthentikAPIError as e:
                    logger.warning(f"Failed to set {name} active={enable}: {e}")
                    problem = reason_for(e)
            if problem is not None:
                result.accounts_failed += 1
                result.account_failures.append((name, problem))
                yield CompetitionStep(f"Failed {name}: {problem}", step, total, ok=False)
            else:
                result.accounts_ok += 1
                yield CompetitionStep(f"{verb} {name}", step, total)

        # Permissions follow each account's enabled state; don't make teams wait for the periodic refresh.
        step += 1
        try:
            refresh_user_groups(manager)
            yield CompetitionStep("Refreshed team permissions", step, total)
        except Exception as e:
            logger.warning(f"Group refresh after competition {'start' if enable else 'stop'} failed: {e}")
            why = reason_for(e) if isinstance(e, AuthentikAPIError) else str(e)
            yield CompetitionStep(f"Permission refresh failed (retried within 5 minutes): {why}", step, total, ok=False)

    if provision_nextcloud:
        step += 1
        with NextcloudManager() as nextcloud:
            for number in numbers:
                username = team_username(number)
                try:
                    nextcloud.provision_team_user(number)
                except NextcloudAPIError as e:
                    logger.warning(f"Failed to provision Nextcloud user {username}: {e}")
                    result.nextcloud_failed.append((username, nextcloud_reason_for(e)))
                else:
                    result.nextcloud_ok += 1
        if result.nextcloud_failed:
            failed = ", ".join(f"{u} ({w})" for u, w in result.nextcloud_failed)
            yield CompetitionStep(
                f"Nextcloud provisioned {result.nextcloud_ok}/{len(numbers)} teams (failed: {failed})",
                step,
                total,
                ok=False,
            )
        else:
            yield CompetitionStep(f"Nextcloud provisioned ({result.nextcloud_ok} teams)", step, total)

    step += 1
    if not enable:
        try:
            sync_service_scores(User.objects.filter(username=actor).first())
        except Exception as e:
            logger.warning(f"Failed to sync Quotient service scores: {e}")
            result.scores_synced = False
            result.score_sync_error = str(e)
            yield CompetitionStep(f"Quotient score sync failed: {e}", step, total, ok=False)
        else:
            result.scores_synced = True
            yield CompetitionStep("Quotient service scores synced", step, total)

    # Only the fields this run owns and the schedule times it consumes: other edits made meanwhile survive
    changes: dict[str, object] = {
        "applications_enabled": enable,
        "last_run_incomplete": result.has_failures,
    }
    if enable:
        changes["last_start_accounts_ok"] = result.accounts_ok
        changes["last_start_accounts_tried"] = result.accounts_ok + result.accounts_failed
    if timer is None:
        changes |= no_timer_series()
    expected_start = began_with if timer is None else timer.schedule
    with transaction.atomic():
        # Locked so the timer's retries and a concurrent manual start send the start message once.
        locked = CompetitionConfig.locked()
        if timer is not None:
            left = _series(timer) if result.outcome is RunOutcome.INCOMPLETE else no_timer_series()
            _write_series(timer, planned, left)
        if (enable and locked.competition_start_time == expected_start) or locked.start_passed():
            changes["competition_start_time"] = None
        if (not enable and timer is not None and locked.competition_end_time == timer.schedule) or locked.end_passed():
            changes["competition_end_time"] = None
        if enable:
            changes["started_this_window"] = True
        elif locked.end_passed() or locked.competition_end_time is None or "competition_end_time" in changes:
            changes["started_this_window"] = False
        if enable and not locked.applications_enabled and not locked.start_broadcasts and locked.start_message.strip():
            tasks = QueuedTask.enqueue(
                BroadcastMessage(target="all-teams", message=locked.start_message, sender=START_MESSAGE_SENDER)
            )
            changes["start_broadcasts"] = [t.pk for t in tasks]
            result.start_message_queued = bool(tasks)
        CompetitionConfig.objects.filter(pk=locked.pk).update(**changes)
        QueuedTask.enqueue(CompetitionStatusChanged())
        if enable:
            result.metadata_sync_queued = bool(QueuedTask.enqueue(SyncQuotientMetadata(requested_by=actor)))

        AuditLog.objects.create(
            action=COMPETITION_STARTED if enable else COMPETITION_STOPPED,
            admin_user=actor,
            target_entity="competition_config",
            target_id=config.pk,
            details={
                "apps_ok": result.apps_ok,
                "apps_failed": [app for app, _ in result.apps_failed],
                "accounts_ok": result.accounts_ok,
                "accounts_failed": result.accounts_failed,
                "account_failures": dict(result.account_failures),
                **(
                    {"metadata_sync_queued": result.metadata_sync_queued}
                    if enable
                    else {"scores_synced": result.scores_synced}
                ),
                **({"score_sync_error": result.score_sync_error} if result.scores_synced is False else {}),
                "start_message_queued": result.start_message_queued,
                **(
                    {"nextcloud_ok": result.nextcloud_ok, "nextcloud_failed": dict(result.nextcloud_failed)}
                    if provision_nextcloud
                    else {}
                ),
                **({"timer_attempt": timer.number} if timer is not None else {}),
            },
        )
    if enable:
        yield CompetitionStep("Quotient metadata sync queued", step, total)
    return result


def current_timer_plan(now: datetime) -> TimerPlan | None:
    """The timer's next step: attempt 1 at a due schedule, the series' next attempt, or giving up past TIMER_ATTEMPTS
    or TIMER_RETRY_WINDOW; None for nothing."""
    config = CompetitionConfig.get_config()
    series = config.timer_series_enable
    for due in (True, False):
        is_due = config.should_enable_applications() if due else config.should_disable_applications()
        if is_due and series is not due:
            return Attempt(due, 1, now, config.competition_start_time if due else config.competition_end_time)
    if series is None or config.timer_series_started is None:
        return None
    started, made, schedule = config.timer_series_started, config.timer_series_attempt, config.timer_series_schedule
    if made >= TIMER_ATTEMPTS:
        return GiveUp(series, made, started, schedule, f"still incomplete after {TIMER_ATTEMPTS} attempts")
    if now - started > TIMER_RETRY_WINDOW:
        minutes = int(TIMER_RETRY_WINDOW.total_seconds() // 60)
        return GiveUp(series, made, started, schedule, f"its first attempt was over {minutes} minutes ago")
    return Attempt(series, made + 1, started, schedule)


def give_up_timer_series(plan: GiveUp) -> bool:
    """End the series the timer gives up on, and drop the schedule it carried out so it doesn't start over, unless a
    run or Close Out changed the series, or an admin the schedule, meanwhile; whether it ended the series."""
    schedule = "competition_start_time" if plan.enable else "competition_end_time"
    pk = CompetitionConfig.get_config().pk
    with transaction.atomic():
        ended = CompetitionConfig.objects.filter(
            pk=pk,
            timer_series_enable=plan.enable,
            timer_series_attempt=plan.attempt,
            timer_series_started=plan.first_started,
        ).update(**no_timer_series())
        if ended:
            CompetitionConfig.objects.filter(pk=pk, **{schedule: plan.schedule}).update(**{schedule: None})
            QueuedTask.enqueue(CompetitionStatusChanged())
            AuditLog.objects.create(
                action=TIMER_GAVE_UP,
                admin_user=TIMER_ACTOR,
                target_entity="competition_config",
                target_id=CompetitionConfig.get_config().pk,
                details={"enable": plan.enable, "attempts": plan.attempt, "reason": plan.reason},
            )
    return bool(ended)


def competition_schedule_context() -> dict[str, object]:
    config = CompetitionConfig.get_config()
    start = config.competition_start_time
    end = config.competition_end_time
    return {
        "competition_start_time": start,
        "competition_start_time_display": format_competition_time(start) if start else "",
        "competition_end_time": end,
        "competition_end_time_display": format_competition_time(end) if end else "",
    }


def _due_countdown_milestone(config: CompetitionConfig, now: datetime) -> tuple[int, str] | None:
    if not config.applications_enabled or config.competition_end_time is None:
        return None
    remaining = config.competition_end_time - now
    for minutes, label in COUNTDOWN_MILESTONES:
        threshold = timedelta(minutes=minutes)
        if threshold - COUNTDOWN_WINDOW <= remaining <= threshold:
            return minutes, label
    return None


def queue_due_countdown(now: datetime) -> str | None:
    if _due_countdown_milestone(CompetitionConfig.get_config(), now) is None:
        return None
    with transaction.atomic():
        config = CompetitionConfig.locked()
        milestone = _due_countdown_milestone(config, now)
        if milestone is None or config.competition_end_time is None:
            return None
        minutes, label = milestone
        end_time = config.competition_end_time
        end_iso = end_time.isoformat()
        if AuditLog.objects.filter(
            action=COMPETITION_COUNTDOWN_QUEUED,
            details__end_time=end_iso,
            details__minutes_remaining=minutes,
        ).exists():
            return None
        verb = "is" if minutes == 60 else "are"
        end_display = format_competition_time(end_time)
        message = (
            f"There {verb} {label} remaining in the competition. "
            f"The competition ends at {end_display} (<t:{int(end_time.timestamp())}:t>)."
        )
        tasks = QueuedTask.enqueue(BroadcastMessage(target="all-teams", message=message, sender=COUNTDOWN_SENDER))
        AuditLog.objects.create(
            action=COMPETITION_COUNTDOWN_QUEUED,
            admin_user=TIMER_ACTOR,
            target_entity="competition_config",
            target_id=config.pk,
            details={
                "end_time": end_iso,
                "minutes_remaining": minutes,
                "task_ids": [t.pk for t in tasks],
            },
        )
        return label


@dataclass(frozen=True)
class PreflightMark:
    """A preflight report due: the scheduled start it is for and how many minutes before it; once queued, its audit
    entry, so no pass or restart queues it again."""

    ACTION: ClassVar = "preflight_report_queued"

    start: datetime
    minutes: int

    def _details(self) -> dict[str, object]:
        return {"start_time": self.start.isoformat(), "minutes": self.minutes}

    def queued(self) -> bool:
        return AuditLog.objects.filter(action=self.ACTION, details=self._details()).exists()

    def record(self, config: CompetitionConfig) -> None:
        AuditLog.objects.create(
            action=self.ACTION,
            admin_user=TIMER_ACTOR,
            target_entity="competition_config",
            target_id=config.pk,
            details=self._details(),
        )


def _passed_preflight_mark(config: CompetitionConfig, now: datetime) -> PreflightMark | None:
    """The nearest PREFLIGHT_REPORT_MINUTES mark now has passed, before a scheduled start the competition hasn't
    reached."""
    start = config.competition_start_time
    if start is None or config.applications_enabled or now >= start:
        return None
    passed = [m for m in PREFLIGHT_REPORT_MINUTES if now >= start - timedelta(minutes=m)]
    return PreflightMark(start, min(passed)) if passed else None


def due_preflight_report(now: datetime) -> PreflightMark | None:
    """The preflight report due now and not yet queued, if any; none while Quotient isn't configured. A later mark
    covers an earlier one missed."""
    if not settings.QUOTIENT_API_URL:
        return None
    mark = _passed_preflight_mark(CompetitionConfig.get_config(), now)
    return None if mark is None or mark.queued() else mark


def queue_preflight_report(mark: PreflightMark, report: str, now: datetime) -> None:
    """Queue report for ops as mark's report and record it, unless mark is no longer due (the schedule moved or the
    competition started) or was queued while Quotient was read."""
    with transaction.atomic():
        config = CompetitionConfig.locked()
        if _passed_preflight_mark(config, now) != mark or mark.queued():
            return
        notify_ops(report, actor=TIMER_ACTOR)
        mark.record(config)


class ConfigEditError(ValueError):
    """A competition setting was refused; the message says why."""


def _audit_config(action: str, actor: str, config: CompetitionConfig, details: dict[str, object]) -> None:
    AuditLog.objects.create(
        action=action, admin_user=actor, target_entity="competition_config", target_id=config.pk, details=details
    )


@transaction.atomic
def set_max_members(max_members: int, actor: str) -> int:
    """Set how many members a team may link; returns the old limit."""
    if not 1 <= max_members <= MAX_TEAM_MEMBERS_LIMIT:
        raise ConfigEditError(f"Max members must be 1-{MAX_TEAM_MEMBERS_LIMIT}")
    config = CompetitionConfig.locked()
    old_max = config.max_team_members
    config.max_team_members = max_members
    config.save(update_fields=["max_team_members", "updated_at"])
    _audit_config("max_team_members_updated", actor, config, {"old_max": old_max, "new_max": max_members})
    return old_max


@transaction.atomic
def set_start_message(message: str, actor: str) -> None:
    """Set the start message; its audit records only the length, since it usually carries credentials."""
    config = CompetitionConfig.locked()
    config.start_message = message
    config.save(update_fields=["start_message", "updated_at"])
    _audit_config("competition_start_message_updated", actor, config, {"length": len(message)})


class Keep(Enum):
    """set_schedule's default for a time it leaves as stored."""

    KEEP = "keep"


KEEP = Keep.KEEP


@transaction.atomic
def set_schedule(
    actor: str = "", *, start: datetime | None | Keep = KEEP, end: datetime | None | Keep = KEEP
) -> CompetitionConfig:
    """Set the start and/or end time, None clearing one (or both); a time not given stays; queues a status refresh.
    Returns the saved config."""
    config = CompetitionConfig.locked()
    new_start = config.competition_start_time if isinstance(start, Keep) else start
    new_end = config.competition_end_time if isinstance(end, Keep) else end
    if new_start and new_end and new_end <= new_start:
        raise ConfigEditError("The end time must be after the start time")
    changes: dict[str, datetime | None] = {}
    if not isinstance(start, Keep):
        end_timer_series(True)
        changes["competition_start_time"] = new_start
    if not isinstance(end, Keep):
        end_timer_series(False)
        changes["competition_end_time"] = new_end
    for name, value in changes.items():
        setattr(config, name, value)
    window_reset = isinstance(start, datetime) or end is None
    if window_reset:
        config.started_this_window = False
    config.save(update_fields=[*changes, *(["started_this_window"] if window_reset else []), "updated_at"])
    details = {
        name.removeprefix("competition_"): value.isoformat() if value else None for name, value in changes.items()
    }
    _audit_config(
        "competition_schedule_set", actor, config, {**details, "controlled_apps": config.controlled_applications}
    )
    QueuedTask.enqueue(CompetitionStatusChanged())
    return config


@transaction.atomic
def clear_missed_window(actor: str) -> str:
    """Clear an end that passed while the competition was stopped, with any start before it. Returns "" when there was
    none, END_AFTER_STOP when a start ran in this window (a manual stop came before the end), else MISSED_WINDOW."""
    config = CompetitionConfig.locked()
    if not config.stale_end():
        return ""
    kind = END_AFTER_STOP if config.started_this_window else MISSED_WINDOW
    set_schedule(actor, start=None, end=None)
    return kind


MISSED_WINDOW = "missed_window"
END_AFTER_STOP = "end_after_stop"


@transaction.atomic
def set_controlled_apps(change: Callable[[list[str]], list[str]], actor: str, **details: object) -> list[str]:
    """Store change(the stored list of controlled app slugs), read under the row lock, and queue a status refresh;
    returns the new list."""
    config = CompetitionConfig.locked()
    apps = change(list(config.controlled_applications or []))
    config.controlled_applications = apps
    config.save(update_fields=["controlled_applications", "updated_at"])
    _audit_config("competition_apps_configured", actor, config, {"controlled_apps": apps, **details})
    QueuedTask.enqueue(CompetitionStatusChanged())
    return apps
