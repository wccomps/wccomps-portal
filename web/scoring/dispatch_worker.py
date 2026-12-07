"""Deliver frozen scorecards without replaying an SMTP submission whose outcome is unknown."""

import asyncio
import re
import smtplib
import ssl
from contextlib import suppress
from contextvars import copy_context
from dataclasses import dataclass, field
from datetime import datetime
from email import policy
from functools import partial
from io import BufferedReader, RawIOBase
from ipaddress import ip_address
from socket import create_connection
from time import monotonic
from typing import TYPE_CHECKING

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core import mail
from django.core.mail.backends.smtp import EmailBackend
from django.core.mail.utils import DNS_NAME
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone
from registration.locks import school_list_lock

from core.models import QueuedTask
from scoring.dispatch import address_held_by_other_school, scorecard_wire_address
from scoring.models import ScorecardAttempt, ScorecardDelivery, ScorecardDispatch, ScorecardPayload
from scoring.scorecard_pdf import render_pdf

if TYPE_CHECKING:
    from collections.abc import Buffer, Callable
    from socket import socket

    from _typeshed import WriteableBuffer

Status = ScorecardAttempt.Status


@dataclass(frozen=True)
class _Outcome:
    status: ScorecardAttempt.Status
    detail: str = ""


_AUTH = _Outcome(Status.PAUSED, "SMTP authentication failed or is unsupported. Fix the mail configuration and resume.")
_CONFIG = _Outcome(Status.PAUSED, "Configure an SMTP mailer with a valid sender and credentials, then resume.")
_TLS = _Outcome(Status.PAUSED, "The SMTP relay requires a verified TLS connection. Fix TLS settings and resume.")
_CONNECT_FAILED = _Outcome(Status.FAILED, "Could not connect to the SMTP relay before submission.")
_NOT_ACCEPTED = _Outcome(Status.FAILED, "The SMTP relay did not accept the message.")
_UNKNOWN = _Outcome(Status.UNKNOWN, "The SMTP relay did not confirm whether it accepted the message.")
_INTERRUPTED = "The worker stopped before recording the submission outcome."
_TASK_FAILED = "The delivery job ended before submitting this message."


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
    revision: int = -1


def _lock_target(dispatch_id: int, card_id: int, task_id: int) -> tuple[ScorecardDispatch, ScorecardDelivery] | None:
    if not QueuedTask.objects.select_for_update(no_key=True).filter(pk=task_id, status="processing").exists():
        return None
    dispatch = ScorecardDispatch.objects.select_for_update().filter(pk=dispatch_id).first()
    if dispatch is None:
        return None
    card = ScorecardDelivery.objects.select_for_update().filter(pk=card_id, dispatch_id=dispatch_id).first()
    return (dispatch, card) if card is not None and card.task_id == task_id else None


def _mark_interrupted(attempts: QuerySet[ScorecardAttempt], now: datetime) -> None:
    attempts.filter(status=Status.SENDING).update(status=Status.UNKNOWN, detail=_INTERRUPTED, finished_at=now)


@sync_to_async
@transaction.atomic
def _load_job(card_id: int, task_id: int) -> _Job | None:
    card = ScorecardDelivery.objects.filter(pk=card_id, task_id=task_id).first()
    if card is None:
        return None
    target = _lock_target(card.dispatch_id, card_id, task_id)
    if target is None:
        return None
    dispatch, card = target
    attempts = ScorecardAttempt.objects.filter(task_id=task_id, recipient__delivery_id=card_id)
    # A retry after losing the DB write of the final result must never replay a submission.
    _mark_interrupted(attempts, timezone.now())
    if dispatch.paused_at is not None:
        return None
    pending = list(attempts.filter(status=Status.QUEUED).order_by("pk"))
    if not pending:
        return None
    return _Job(
        card_id,
        card.dispatch_id,
        dispatch.revision,
        task_id,
        card.team_number,
        pending[0].payload,
        pending,
    )


def _still_current(dispatch: ScorecardDispatch, job: _Job) -> bool:
    return dispatch.revision == job.revision and dispatch.paused_at is None


@sync_to_async
@transaction.atomic
def _ready(job: _Job, attempt: ScorecardAttempt) -> bool:
    target = _lock_target(job.dispatch_id, job.card_id, job.task_id)
    return bool(
        target is not None
        and _still_current(target[0], job)
        and ScorecardAttempt.objects.filter(pk=attempt.pk, task_id=job.task_id, status=Status.QUEUED).exists()
    )


@sync_to_async
@transaction.atomic(durable=True)
def _begin_body(job: _Job, attempt: ScorecardAttempt) -> ScorecardAttempt.Status | None:
    # SMTP has answered 354 but has no body yet. Serialize the ownership check with roster writes and release both
    # the roster and delivery locks at commit, before any body bytes can leave this process.
    school_list_lock()
    target = _lock_target(job.dispatch_id, job.card_id, job.task_id)
    if target is None:
        return None
    dispatch, card = target
    if not _still_current(dispatch, job):
        return None
    current = ScorecardAttempt.objects.filter(pk=attempt.pk, task_id=job.task_id, status=Status.QUEUED)
    if address_held_by_other_school(attempt.address, card.school_id):
        failed = current.update(
            status=Status.FAILED,
            detail="The destination is now listed for a different school. The message was not submitted.",
            finished_at=timezone.now(),
        )
        return Status.FAILED if failed else None
    return Status.SENDING if current.update(status=Status.SENDING, started_at=timezone.now(), detail="") else None


@sync_to_async
@transaction.atomic
def _finish(job: _Job, attempt: ScorecardAttempt, previous: ScorecardAttempt.Status, outcome: _Outcome) -> None:
    target = _lock_target(job.dispatch_id, job.card_id, job.task_id)
    if target is None:
        return
    dispatch, _ = target
    if previous == Status.QUEUED and not _still_current(dispatch, job):
        return
    current = ScorecardAttempt.objects.filter(pk=attempt.pk, task_id=job.task_id, status=previous)
    now = timezone.now()
    if outcome.status != Status.PAUSED:
        current.update(status=outcome.status, detail=outcome.detail, finished_at=now)
    # A definitive auth/config failure cannot accept the message. An older session cannot pause a resumed batch.
    elif current.update(status=Status.PAUSED, detail=outcome.detail, started_at=None) and _still_current(dispatch, job):
        dispatch.paused_at = now
        dispatch.revision += 1
        dispatch.save(update_fields=["paused_at", "revision"])
        ScorecardAttempt.objects.filter(recipient__delivery__dispatch=dispatch, status=Status.QUEUED).update(
            status=Status.PAUSED, detail=outcome.detail
        )


@sync_to_async
@transaction.atomic
def _render_failed(job: _Job) -> None:
    target = _lock_target(job.dispatch_id, job.card_id, job.task_id)
    if target is not None and _still_current(target[0], job):
        ScorecardAttempt.objects.filter(task_id=job.task_id, status=Status.QUEUED).update(
            status=Status.FAILED, detail="Scorecard PDF rendering failed before submission.", finished_at=timezone.now()
        )


def _loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


class _ReplyReader(RawIOBase):
    """Apply a whole-reply deadline to each socket read, including partial lines."""

    def __init__(self, sock: socket) -> None:
        self.sock = sock
        self.deadline = 0.0

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: WriteableBuffer) -> int:
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("SMTP reply timed out")
        self.sock.settimeout(remaining)
        return self.sock.recv_into(buffer)


class _ProgressSMTP(smtplib.SMTP):
    """Record completed network steps, not elapsed time during a blocked operation."""

    _reply_reader: _ReplyReader

    def __init__(self, progress: Callable[[], None], *, implicit_tls: ssl.SSLContext | None, loopback_only: bool):
        self._progress = progress
        self._implicit_tls = implicit_tls
        self._loopback_only = loopback_only
        super().__init__(timeout=settings.SCORECARD_SMTP_TIMEOUT, local_hostname=DNS_NAME.get_fqdn())

    def _get_socket(self, host: str, port: int, timeout: float) -> socket:
        # Use the same socket hook as SMTP_SSL so TCP and the TLS handshake report progress separately.
        sock = create_connection((host, port), timeout)
        self._progress()
        try:
            if self._loopback_only and not _loopback(sock.getpeername()[0]):
                raise ssl.SSLError("Cleartext SMTP peer is not loopback")
            if self._implicit_tls is not None:
                sock = self._implicit_tls.wrap_socket(sock, server_hostname=host)
                self._progress()
            return sock
        except Exception:
            sock.close()
            raise

    def send(self, s: str | Buffer) -> None:
        super().send(s)
        self._progress()

    def getreply(self) -> tuple[int, bytes]:
        sock = self.sock
        if sock is None:
            raise smtplib.SMTPServerDisconnected("Not connected")
        # SMTP resets its buffer after STARTTLS. Keep its parser and line limit,
        # but don't allow an unending reply to renew the timeout with every read.
        if self.file is None:
            self._reply_reader = _ReplyReader(sock)
            self.file = BufferedReader(self._reply_reader)
        timeout = sock.gettimeout()
        self._reply_reader.deadline = monotonic() + settings.SCORECARD_SMTP_TIMEOUT
        try:
            reply = super().getreply()
        finally:
            if self.sock is sock:
                sock.settimeout(timeout)
        self._progress()
        return reply


@dataclass(frozen=True)
class _Relay:
    smtp: _ProgressSMTP
    sender: str
    envelope_sender: str


def _open_connection(progress: Callable[[], None]) -> _Relay | _Outcome:
    try:
        backend = mail.mailers.create_connection("default")
        sender = settings.DEFAULT_FROM_EMAIL
        if not isinstance(backend, EmailBackend) or not sender or not (backend.username and backend.password):
            return _CONFIG
        envelope_sender = backend.prep_address(sender)
    except Exception:
        return _CONFIG

    secure = backend.use_ssl or backend.use_tls
    try:
        context = backend.ssl_context if secure else None
        if (context is None and (secure or not _loopback(backend.host))) or (
            context is not None and (not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED)
        ):
            return _TLS
    except Exception:
        return _TLS

    smtp = _ProgressSMTP(progress, implicit_tls=context if backend.use_ssl else None, loopback_only=not secure)
    keep_open = False
    try:
        code, _ = smtp.connect(backend.host, backend.port)
        if code != 220:
            return _CONNECT_FAILED
        if backend.use_tls:
            try:
                smtp.starttls(context=context)
            except smtplib.SMTPNotSupportedError, smtplib.SMTPResponseException, ssl.SSLError:
                return _TLS
            progress()
        try:
            smtp.login(backend.username, backend.password)
        except smtplib.SMTPServerDisconnected:
            return _CONNECT_FAILED
        except smtplib.SMTPException:
            return _AUTH
        keep_open = True
    except ssl.SSLError:
        return _TLS
    except Exception:
        return _CONNECT_FAILED
    finally:
        if not keep_open:
            smtp.close()
    return _Relay(smtp, sender, envelope_sender)


def _refusal(code: int) -> _Outcome:
    return _AUTH if code in (530, 534, 535) else _NOT_ACCEPTED


def _prepare_submission(relay: _Relay, job: _Job, address: str, pdf: bytes) -> bytes | _Outcome:
    smtp = relay.smtp
    try:
        payload = job.payload
        recipient = scorecard_wire_address(address)
        message = mail.EmailMultiAlternatives(
            subject=payload.subject, body=payload.text_body, from_email=relay.sender, to=[recipient]
        )
        message.attach_alternative(payload.html_body, "text/html")
        message.attach(f"team-{job.team_number:02d}-scorecard.pdf", pdf, "application/pdf")
        data = re.sub(rb"(?m)^\.", b"..", message.message(policy=policy.SMTP).as_bytes())
        data += b".\r\n" if data.endswith(b"\r\n") else b"\r\n.\r\n"
        code, _ = smtp.mail(relay.envelope_sender)
        if code != 250:
            return _refusal(code)
        code, _ = smtp.rcpt(recipient)
        if code not in (250, 251):
            return _refusal(code)
        code, _ = smtp.docmd("DATA")
        return data if code == 354 else _refusal(code)
    except Exception:
        return _NOT_ACCEPTED


def _send_body(smtp: _ProgressSMTP, data: bytes) -> _Outcome:
    try:
        smtp.send(data)
        code, _ = smtp.getreply()
    except Exception:
        return _UNKNOWN
    if code == 250:
        return _Outcome(Status.ACCEPTED)
    return _refusal(code) if 400 <= code <= 599 else _UNKNOWN


async def _io[**P, R](func: Callable[P, R], *args: P.args, **kwargs: P.kwargs) -> R:
    """Wait for blocking work on cancellation too, so the SMTP socket can then be closed safely."""
    work = asyncio.get_running_loop().run_in_executor(None, partial(func, *args, **kwargs))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        with suppress(Exception):
            result = await asyncio.shield(work)
            if isinstance(result, _Relay):
                result.smtp.close()
        raise


class ScorecardSender:
    """The sole worker's sender; serialize the first SMTP login for each dispatch revision."""

    def __init__(self, on_progress: Callable[[], None]) -> None:
        self._gates: dict[int, _LoginGate] = {}
        self._on_progress = on_progress

    @staticmethod
    async def recover_interrupted() -> None:
        # Only the sole worker does this at startup, before any new submission can start.
        await ScorecardAttempt.objects.filter(status=Status.SENDING).aupdate(
            status=Status.UNKNOWN, detail=_INTERRUPTED, finished_at=timezone.now()
        )
        await (
            ScorecardAttempt.objects.filter(status=Status.QUEUED)
            .filter(Q(task__isnull=True) | Q(task__status__in=("completed", "failed")))
            .aupdate(status=Status.FAILED, detail=_TASK_FAILED, finished_at=timezone.now())
        )

    @staticmethod
    @sync_to_async
    @transaction.atomic
    def recover_claims(task_ids: set[int]) -> None:
        claims = QueuedTask.objects.filter(pk__in=task_ids, status="processing")
        ids = list(claims.select_for_update(no_key=True).order_by("pk").values_list("pk", flat=True))
        _mark_interrupted(ScorecardAttempt.objects.filter(task_id__in=ids), timezone.now())
        claims.filter(pk__in=ids).update(status="pending", next_retry_at=None)

    @staticmethod
    def task_failed(task_id: int) -> None:
        attempts = ScorecardAttempt.objects.filter(task_id=task_id)
        now = timezone.now()
        _mark_interrupted(attempts, now)
        attempts.filter(status=Status.QUEUED).update(status=Status.FAILED, detail=_TASK_FAILED, finished_at=now)

    async def _connect(self, job: _Job, attempt: ScorecardAttempt, gate: _LoginGate) -> _Relay | None:
        if not await _ready(job, attempt):
            return None
        loop = asyncio.get_running_loop()
        context = copy_context()

        def progress() -> None:
            loop.call_soon_threadsafe(self._on_progress, context=context)

        relay = await _io(_open_connection, progress)
        if isinstance(relay, _Outcome):
            await _finish(job, attempt, Status.QUEUED, relay)
            return None
        gate.revision = max(gate.revision, job.revision)
        return relay

    async def _open_next(self, job: _Job, attempt: ScorecardAttempt, gate: _LoginGate) -> _Relay | None:
        if gate.revision < job.revision:
            async with gate.lock:
                if gate.revision < job.revision:
                    return await self._connect(job, attempt, gate)
        return await self._connect(job, attempt, gate)

    async def send(self, card_id: int, task_id: int) -> None:
        job = await _load_job(card_id, task_id)
        if job is None:
            return
        self._on_progress()
        try:
            pdf = await _io(render_pdf, job.payload.pdf_html)
        except Exception:
            await _render_failed(job)
            return
        self._on_progress()
        gate = self._gates.setdefault(job.dispatch_id, _LoginGate())
        relay = None
        try:
            for attempt in job.attempts:
                if relay is None:
                    relay = await self._open_next(job, attempt, gate)
                    if relay is None:
                        continue
                if not await _ready(job, attempt):
                    break
                data = await _io(_prepare_submission, relay, job, attempt.address, pdf)
                if isinstance(data, _Outcome):
                    await _finish(job, attempt, Status.QUEUED, data)
                    outcome = data
                else:
                    decision = await _begin_body(job, attempt)
                    if decision is None:
                        break
                    if decision == Status.FAILED:
                        relay.smtp.close()
                        relay = None
                        continue
                    outcome = await _io(_send_body, relay.smtp, data)
                    await _finish(job, attempt, Status.SENDING, outcome)
                self._on_progress()
                if outcome.status != Status.ACCEPTED:
                    relay.smtp.close()
                    relay = None
                if outcome.status == Status.PAUSED:
                    break
        finally:
            if relay is not None:
                # Never send QUIT/RSET on a socket that may be awaiting the message body.
                relay.smtp.close()
