"""The worker's queue: Nextcloud resets, Quotient metadata sync and school scorecard delivery."""

import asyncio
import logging
from collections.abc import Callable, Mapping
from functools import cached_property
from itertools import groupby
from typing import TypedDict, assert_never

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth.models import User
from django.db import transaction
from registration.services import teardown_problem
from registration.stage import event_stage
from scoring.dispatch_worker import ScorecardSender
from scoring.quotient_sync import sync_quotient_metadata

from core.heartbeat import QUEUE_WORKER
from core.models import AuditLog, InvalidPayloadError, QueuedTask
from core.nextcloud import NextcloudManager, nextcloud_configured
from core.queued_tasks import (
    PermanentTaskError,
    ReconcileNextcloud,
    ResetNextcloudTeam,
    SendScorecardTeam,
    SyncQuotientMetadata,
    WorkerTask,
)
from core.services.ops import notify_ops
from core.task_backends import TaskBackend
from core.task_queue import QueueProcessor, TaskProgress, _nothing, _target
from core.utils import run_blocking, shorten
from team.models import Team

logger = logging.getLogger(__name__)


class ReconcileState(TypedDict, total=False):
    """A Nextcloud reconcile's progress: accounts deleted and provisioned, and the last team number each pass
    finished."""

    deleted: int
    provisioned: int
    deleted_through: int
    provisioned_through: int


class WorkerQueueProcessor(QueueProcessor[WorkerTask]):
    backend = TaskBackend.WORKER
    heartbeat_name = QUEUE_WORKER
    REPLAYABLE_AFTER_RESTART = (SendScorecardTeam.task_type,)

    def __init__(self, *, on_start: Callable[[str], None] = _nothing, on_pass: Callable[[], None] = _nothing) -> None:
        super().__init__(on_start=on_start, on_pass=on_pass)
        self._stranded_scorecards: set[int] = set()

    @cached_property
    def scorecards(self) -> ScorecardSender:
        return ScorecardSender(self.on_pass)

    async def recover_stranded(self) -> None:
        await self.scorecards.recover_interrupted()
        await super().recover_stranded()

    def _on_claim_escaped(self, task: QueuedTask) -> None:
        if task.task_type == SendScorecardTeam.task_type:
            self._stranded_scorecards.add(task.pk)

    async def process_pending(self) -> None:
        # The previous batch has drained. Recover only claims this processor lost,
        # and keep them for the next poll if the database is still unavailable.
        if self._stranded_scorecards:
            await self.scorecards.recover_claims(self._stranded_scorecards)
            self._stranded_scorecards.clear()
        await super().process_pending()

    def _on_failed(self, task: QueuedTask) -> None:
        if task.task_type == SendScorecardTeam.task_type:
            self.scorecards.task_failed(task.pk)

    def _payload(self, task: QueuedTask) -> WorkerTask:
        try:
            return super()._payload(task)
        except InvalidPayloadError:
            if task.task_type == SendScorecardTeam.task_type:
                raise PermanentTaskError("The scorecard delivery job is invalid") from None
            raise

    async def _process_batch(self, tasks: list[QueuedTask]) -> None:
        self.on_pass()
        slots = asyncio.Semaphore(settings.SCORECARD_SEND_CONCURRENCY)

        async def send(task: QueuedTask) -> None:
            async with slots:
                await self._process_task(task)
                self.on_pass()

        for scorecards, group in groupby(tasks, key=lambda task: task.task_type == SendScorecardTeam.task_type):
            if scorecards:
                # Wait for every claimed job even if writing one queue row's outcome fails.
                outcomes = await asyncio.gather(*(send(task) for task in group), return_exceptions=True)
                for outcome in outcomes:
                    if isinstance(outcome, BaseException):
                        raise outcome
            else:
                for task in group:
                    await self._process_task(task)
                    self.on_pass()

    async def dispatch(self, payload: WorkerTask, task: QueuedTask) -> Mapping[str, object] | None:
        match payload:
            case ReconcileNextcloud():
                return await self._reconcile_nextcloud(payload, TaskProgress.of(task))
            case ResetNextcloudTeam():
                await self._reset_nextcloud_team(payload)
            case SyncQuotientMetadata():
                await self._sync_quotient_metadata(payload)
            case SendScorecardTeam(card_id=card_id):
                try:
                    await self.scorecards.send(card_id, task.pk)
                except Exception:
                    # The generic queue reports final exception messages to ops. Never pass delivery data to it.
                    raise RuntimeError("Could not process team scorecard delivery") from None
            case _:
                assert_never(payload)
        return None

    async def report(self, message: str) -> None:
        try:
            await sync_to_async(notify_ops)(message)
        except Exception:
            logger.exception(f"Could not queue the ops report: {message}")

    async def _reconcile_nextcloud(
        self, payload: ReconcileNextcloud, progress: TaskProgress[ReconcileState]
    ) -> dict[str, object] | None:
        """Each team's account is recorded in progress once done, so a retry resumes after the last one; the summary is
        posted when the task ends: here, or in the error the last failed attempt reports. A retry refused up front
        ends there, stopped, reporting what the earlier attempts did."""
        if not nextcloud_configured():
            return None

        def problem() -> str:
            return teardown_problem(event_stage(), payload.open_event_id)

        state = progress.state
        stopped = await sync_to_async(problem)()
        if stopped and not state:
            logger.info(f"Nextcloud reconcile skipped: {stopped}")
            return None
        failure: Exception | None = None
        try:
            if not stopped:
                stopped = await self._reconcile_teams(payload, progress, problem)
        except Exception as e:
            failure = e
        deleted, provisioned = state.get("deleted", 0), state.get("provisioned", 0)
        done = {"deleted": deleted, "provisioned": provisioned, "stopped": stopped}

        def record() -> None:
            # One transaction: the audit row and the queued summary are written together or not at all
            with transaction.atomic():
                AuditLog.objects.create(
                    action="nextcloud_reconciled",
                    admin_user=payload.requested_by,
                    target_entity="competition",
                    target_id=payload.open_event_id or 0,
                    details={"event": payload.open_event_id, **done, "finished": failure is None},
                )
                if failure is None and (deleted or provisioned or stopped):
                    notify_ops(_summary(deleted, provisioned, stopped, None), actor=payload.requested_by)

        await sync_to_async(record)()
        if failure:
            raise RuntimeError(_summary(deleted, provisioned, stopped, failure)) from failure
        return done

    async def _reconcile_teams(
        self, payload: ReconcileNextcloud, progress: TaskProgress[ReconcileState], problem: Callable[[], str]
    ) -> str:
        """Delete each team's account, then provision the active teams' when an event is open; what made it stop
        before the end, if anything."""
        state = progress.state
        teams = [t async for t in Team.objects.order_by("team_number").values_list("team_number", "is_active")]
        with NextcloudManager() as manager:
            for number, _active in teams:
                if number <= state.get("deleted_through", -1):
                    continue
                if stopped := await sync_to_async(problem)():
                    return stopped
                if await asyncio.to_thread(manager.delete_team_user, number):
                    state["deleted"] = state.get("deleted", 0) + 1
                state["deleted_through"] = number
                await progress.saved()
                self.on_pass()
            if payload.open_event_id is not None:
                for number, active in teams:
                    if active and number > state.get("provisioned_through", -1):
                        await asyncio.to_thread(manager.provision_team_user, number)
                        state["provisioned"] = state.get("provisioned", 0) + 1
                        state["provisioned_through"] = number
                        await progress.saved()
                        self.on_pass()
        return ""

    async def _reset_nextcloud_team(self, payload: ResetNextcloudTeam) -> None:
        if not nextcloud_configured():
            return
        team = await _target(Team.objects.all(), team_number=payload.team_number)

        def reset() -> None:
            with NextcloudManager() as manager:
                manager.delete_team_user(team.team_number)
                if team.is_active:
                    manager.provision_team_user(team.team_number)

        await asyncio.to_thread(reset)

    async def _sync_quotient_metadata(self, payload: SyncQuotientMetadata) -> None:
        """Quotient being down (ValueError) fails the attempt like any error, so it is retried with backoff and reported
        to ops once the retries run out; a retry is harmless, the sync writing the same snapshot again."""

        def sync() -> None:
            sync_quotient_metadata(User.objects.filter(username=payload.requested_by).first())

        await run_blocking(sync)


def _summary(deleted: int, provisioned: int, stopped: str, failure: Exception | None) -> str:
    line = f"Nextcloud: deleted {deleted} team accounts, provisioned {provisioned}"
    if stopped:
        line += f"; stopped before the end: {stopped}"
    if failure is not None:
        line += f"; failed partway: {shorten(str(failure), 200)}"
    return line
