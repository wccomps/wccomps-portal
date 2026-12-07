"""Deliver frozen scorecards without replaying an SMTP submission whose outcome is unknown."""

import asyncio
import re
import smtplib
from contextlib import suppress
from dataclasses import dataclass, field
from email import policy
from functools import partial
from typing import TYPE_CHECKING, cast

import weasyprint
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core import mail
from django.core.mail.backends.smtp import EmailBackend
from django.db import transaction
from django.utils import timezone

from scoring.models import ScorecardAttempt, ScorecardDelivery, ScorecardDispatch, ScorecardPayload

if TYPE_CHECKING:
    from collections.abc import Callable

Status = ScorecardAttempt.Status


@dataclass(frozen=True)
class _Outcome:
    status: ScorecardAttempt.Status
    detail: str = ""


_AUTH = _Outcome(Status.PAUSED, "SMTP authentication was refused. Fix the mail configuration and resume.")
_CONNECT_FAILED = _Outcome(Status.FAILED, "Could not connect to the SMTP server before submission.")
_NOT_ACCEPTED = _Outcome(Status.FAILED, "The SMTP server did not accept the message.")
_UNKNOWN = _Outcome(Status.UNKNOWN, "The SMTP server did not confirm whether it accepted the message.")
_INTERRUPTED = "The worker stopped before recording the submission outcome."


@dataclass(frozen=True)
class _Job:
    card_id: int
    dispatch_id: int
    revision: int
    task_id: int
    team_number: int
    payload: ScorecardPayload
    attempts: list[ScorecardAttempt]


@dataclass
class _LoginGate:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    revision: int | None = None


def _lock_target(dispatch_id: int, card_id: int, task_id: int) -> ScorecardDispatch | None:
    dispatch = ScorecardDispatch.objects.select_for_update().filter(pk=dispatch_id).first()
    if dispatch is None:
        return None
    card = ScorecardDelivery.objects.select_for_update().filter(pk=card_id, dispatch_id=dispatch_id).first()
    return dispatch if card is not None and card.task_id == task_id else None


@sync_to_async
@transaction.atomic
def _load_job(card_id: int, task_id: int) -> _Job | None:
    card = ScorecardDelivery.objects.filter(pk=card_id, task_id=task_id).first()
    if card is None:
        return None
    dispatch = _lock_target(card.dispatch_id, card_id, task_id)
    if dispatch is None:
        return None
    attempts = ScorecardAttempt.objects.filter(task_id=task_id, recipient__delivery_id=card_id)
    # A retry (including restart recovery) must not submit an unrecorded outcome again.
    attempts.filter(status=Status.SENDING).update(
        status=Status.UNKNOWN, detail=_INTERRUPTED, finished_at=timezone.now()
    )
    if dispatch.paused_at is not None:
        return None
    pending = list(attempts.filter(status=Status.QUEUED).order_by("pk"))
    if not pending:
        return None
    return _Job(card_id, card.dispatch_id, dispatch.revision, task_id, card.team_number, pending[0].payload, pending)


@sync_to_async
@transaction.atomic
def _claim(job: _Job, attempt: ScorecardAttempt) -> bool:
    dispatch = _lock_target(job.dispatch_id, job.card_id, job.task_id)
    if dispatch is None or dispatch.paused_at is not None:
        return False
    return bool(
        ScorecardAttempt.objects.filter(pk=attempt.pk, task_id=job.task_id, status=Status.QUEUED).update(
            status=Status.SENDING, started_at=timezone.now(), detail=""
        )
    )


@sync_to_async
@transaction.atomic
def _finish(job: _Job, attempt: ScorecardAttempt, outcome: _Outcome) -> None:
    dispatch = _lock_target(job.dispatch_id, job.card_id, job.task_id)
    if dispatch is None:
        return
    current = ScorecardAttempt.objects.filter(pk=attempt.pk, task_id=job.task_id, status=Status.SENDING)
    now = timezone.now()
    if outcome.status == Status.PAUSED:
        # An auth refusal is definitive, so this address has not received a submission either.
        if not current.update(status=Status.PAUSED, detail=outcome.detail, started_at=None):
            return
        if dispatch.paused_at is None:
            dispatch.paused_at = now
            dispatch.revision += 1
            dispatch.save(update_fields=["paused_at", "revision"])
            ScorecardAttempt.objects.filter(recipient__delivery__dispatch=dispatch, status=Status.QUEUED).update(
                status=Status.PAUSED, detail=outcome.detail
            )
    else:
        current.update(status=outcome.status, detail=outcome.detail, finished_at=now)


@sync_to_async
@transaction.atomic
def _render_failed(job: _Job) -> None:
    if _lock_target(job.dispatch_id, job.card_id, job.task_id) is not None:
        ScorecardAttempt.objects.filter(task_id=job.task_id, status__in=(Status.QUEUED, Status.SENDING)).update(
            status=Status.FAILED, detail="Scorecard PDF rendering failed before submission.", finished_at=timezone.now()
        )


class _BlockedPDFResource(BaseException):
    """Abort rendering without WeasyPrint logging the blocked URL."""


def _block_url(_url: str) -> dict[str, object]:
    raise _BlockedPDFResource


def _render_pdf(payload: ScorecardPayload) -> bytes:
    try:
        pdf: bytes = weasyprint.HTML(string=payload.pdf_html, url_fetcher=_block_url).write_pdf()
    except _BlockedPDFResource:
        raise ValueError("External resources are disabled for scorecard PDFs") from None
    return pdf


def _new_connection() -> EmailBackend | None:
    connection = mail.mailers.create_connection("default")
    # Console/file backends would log or write confidential contents without submitting them.
    if not isinstance(connection, EmailBackend):
        return None
    connection.timeout = settings.SCORECARD_SMTP_TIMEOUT
    return connection


def _open_connection(backend: EmailBackend) -> _Outcome | None:
    try:
        backend.open()
    except smtplib.SMTPAuthenticationError:
        return _AUTH
    except Exception:
        return _CONNECT_FAILED
    return None


def _refusal(code: int) -> _Outcome:
    return _AUTH if code in (530, 534, 535) else _NOT_ACCEPTED


def _submit(backend: EmailBackend, job: _Job, address: str, pdf: bytes) -> _Outcome:
    """Send to one address, distinguishing envelope/DATA refusal from a lost final acknowledgement."""
    body_started = False
    try:
        payload = job.payload
        message = mail.EmailMultiAlternatives(
            subject=payload.subject, body=payload.text_body, from_email=payload.from_email, to=[address]
        )
        message.attach_alternative(payload.html_body, "text/html")
        message.attach(f"team-{job.team_number:02d}-scorecard.pdf", pdf, "application/pdf")
        data = message.message(policy=policy.SMTP).as_bytes()
        data = re.sub(rb"(?m)^\.", b"..", data)
        if not data.endswith(b"\r\n"):
            data += b"\r\n"
        smtp = cast(smtplib.SMTP, backend.connection)
        smtp.ehlo_or_helo_if_needed()
        code, _ = smtp.mail(backend.prep_address(payload.from_email))
        if code != 250:
            return _refusal(code)
        code, _ = smtp.rcpt(backend.prep_address(address))
        if code not in (250, 251):
            return _refusal(code)
        code, _ = smtp.docmd("DATA")
        if code != 354:
            return _refusal(code)
        # Once the body can go out, a send or receive exception cannot prove that it was not accepted.
        body_started = True
        smtp.send(data + b".\r\n")
        code, _ = smtp.getreply()
        if code == 250:
            return _Outcome(Status.ACCEPTED)
        return _refusal(code) if 400 <= code <= 599 else _UNKNOWN
    except Exception:
        # No SMTP replies, template errors, envelope addresses, or message bodies go to logs or status detail.
        return _UNKNOWN if body_started else _NOT_ACCEPTED


async def _io[**P, R](func: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    """Blocking PDF/SMTP runs are awaited even on cancellation before the job's connection is closed."""
    work = asyncio.get_running_loop().run_in_executor(None, partial(func, *args, **kwargs))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        with suppress(Exception):
            await asyncio.shield(work)
        raise


async def _close(backend: EmailBackend) -> None:
    with suppress(Exception):
        await _io(backend.close)


class ScorecardSender:
    """One sender in the sole worker process. Gold's resume increments the dispatch's login-gate revision."""

    def __init__(self) -> None:
        self._gates: dict[int, _LoginGate] = {}

    @staticmethod
    async def recover_interrupted() -> None:
        # This runs before the sole worker claims any rows. Even an orphaned attempt needs reconciliation.
        await ScorecardAttempt.objects.filter(status=Status.SENDING).aupdate(
            status=Status.UNKNOWN, detail=_INTERRUPTED, finished_at=timezone.now()
        )

    async def _open_next(self, job: _Job, attempt: ScorecardAttempt, gate: _LoginGate) -> EmailBackend | None:
        if gate.revision != job.revision:
            async with gate.lock:
                if gate.revision != job.revision:
                    return await self._connect(job, attempt, gate)
        return await self._connect(job, attempt, gate)

    async def _connect(self, job: _Job, attempt: ScorecardAttempt, gate: _LoginGate) -> EmailBackend | None:
        if not await _claim(job, attempt):
            return None
        try:
            backend = _new_connection()
        except Exception:
            backend = None
        if backend is None:
            await _finish(job, attempt, _Outcome(Status.FAILED, "The scorecard worker requires SMTP mail settings."))
            return None
        keep_open = False
        try:
            outcome = await _io(_open_connection, backend)
            if outcome is not None:
                await _finish(job, attempt, outcome)
                return None
            gate.revision = job.revision
            keep_open = True
            return backend
        finally:
            if not keep_open:
                await _close(backend)

    async def send(self, card_id: int, task_id: int) -> None:
        job = await _load_job(card_id, task_id)
        if job is None:
            return
        pdf = None
        gate = self._gates.setdefault(job.dispatch_id, _LoginGate())
        backend = None
        try:
            for attempt in job.attempts:
                if backend is None:
                    backend = await self._open_next(job, attempt, gate)
                    if backend is None:
                        continue
                elif not await _claim(job, attempt):
                    break
                if pdf is None:
                    try:
                        pdf = await _io(_render_pdf, job.payload)
                    except Exception:
                        await _render_failed(job)
                        return
                outcome = await _io(_submit, backend, job, attempt.address, pdf)
                await _finish(job, attempt, outcome)
                if outcome.status != Status.ACCEPTED:
                    await _close(backend)
                    backend = None
        finally:
            if backend is not None:
                await _close(backend)
