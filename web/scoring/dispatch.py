"""Gold's event-bound scorecard delivery ledger and enqueue operations."""

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from functools import cached_property
from typing import cast

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Prefetch, QuerySet
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from registration.locks import school_list_lock
from registration.models import Event, EventTeamAssignment
from registration.scorecard_source import LIVE_OWNERSHIP_UNPROVEN, live_scorecard_assignments, saved_scorecard

from core.models import QueuedTask
from core.queued_tasks import SendScorecardTeam
from core.validators import validate_jsonb_storable
from team.models import SchoolInfo

from .calculator import Standing, compute_standings
from .models import ScorecardAttempt, ScorecardDelivery, ScorecardDispatch, ScorecardPayload, ScorecardRecipient
from .scorecard import ScorecardPeerContext, build_peer_context, build_scorecard_context
from .snapshot import context_from_snapshot, read_frozen_scorecard, serialize_scorecard

Status = ScorecardAttempt.Status
Reconciliation = ScorecardAttempt.Reconciliation
IN_FLIGHT = (Status.QUEUED, Status.SENDING, Status.PAUSED)
_REFRESH = "This event or its deliveries changed. Reload the page and try again."
_DISABLED = "Scorecard delivery is disabled. Ask an administrator to enable it after updating the mail worker."


class DispatchConflictError(Exception):
    """The requested action no longer applies to the displayed event, school, or address."""


def _address_key(address: str) -> str:
    return address.strip().casefold()


def _clean_address(address: str) -> str:
    address = address.strip()
    if len(address) > 254:
        raise ValidationError("Enter an email address no longer than 254 characters.")
    validate_email(address)
    return address


def _token(parts: object) -> str:
    return salted_hmac("scorecard-delivery", json.dumps(parts, sort_keys=True), algorithm="sha256").hexdigest()


def card_fingerprint(team_number: int, snapshot: dict[str, object]) -> str:
    """Hash the scorecard actually used, independent of the message or its rendering time."""
    # Round-trip to give integer and string keys the same canonical ordering as saved JSON.
    data = json.loads(json.dumps([team_number, snapshot]))
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class RecipientRow:
    id: int | None
    address: str
    enabled: bool
    bulk_eligible: bool
    attempts: list[ScorecardAttempt]
    latest: ScorecardAttempt | None
    legacy_untracked: bool
    can_send: bool
    can_resend: bool
    can_reconcile: bool
    can_send_current: bool
    can_cancel: bool
    resume_conflict: bool = False


@dataclass(frozen=True)
class DeliveryRow:
    team_number: int
    team_id: int
    school_id: int
    school_name: str
    assignment_id: int | None
    delivery: ScorecardDelivery | None
    recipients: list[RecipientRow]
    token: str
    edit_token: str
    ranked: bool
    available: bool
    working: bool
    bulk_address_keys: frozenset[str]
    current_saved: bool
    source_error: str

    @property
    def has_capture(self) -> bool:
        return self.delivery is not None and self.delivery.payload_id is not None

    @property
    def can_edit(self) -> bool:
        return self.available and not self.working

    @property
    def processing(self) -> bool:
        return any(
            attempt.status in (Status.QUEUED, Status.SENDING)
            for recipient in self.recipients
            for attempt in recipient.attempts
        )


@dataclass(frozen=True)
class DispatchOverview:
    event: Event | None
    dispatch: ScorecardDispatch | None
    rows: list[DeliveryRow]
    roster_token: str
    delivery_enabled: bool
    legacy: bool = False
    working: bool = False
    processing: bool = False
    live: bool = False
    can_resume: bool = False
    resume_conflict: bool = False
    historical_rows: tuple[DeliveryRow, ...] = ()


@dataclass
class _EventScores:
    standings: list[Standing]
    live: dict[int, Standing]
    live_assignments: set[int]
    saved_ranks: dict[int, tuple[int, int | None, bool]]
    uses_saved_scores: bool

    @classmethod
    def read(cls, event: Event) -> _EventScores:
        saved_ranks = {
            school_id: (number, rank, verified)
            for school_id, number, rank, verified in event.results.values_list(
                "school_id", "team_number", "rank", "email_ownership_verified"
            )
        }
        uses_saved_scores = event.is_finalized or bool(saved_ranks)
        standings = [] if uses_saved_scores else compute_standings()
        return cls(
            standings,
            {score.team.pk: score for score in standings},
            set() if uses_saved_scores else live_scorecard_assignments(event),
            saved_ranks,
            uses_saved_scores,
        )

    def source(self, assignment: EventTeamAssignment) -> tuple[bool, int | None, str]:
        """Whether current delivery uses a saved record, its rank, and any ownership error."""
        saved = self.saved_ranks.get(assignment.school_id)
        if saved is not None:
            number, rank, verified = saved
            if number != assignment.team.team_number:
                return True, None, "This school's saved scorecard is for a different team number."
            return True, rank, "" if verified else LIVE_OWNERSHIP_UNPROVEN
        if self.uses_saved_scores:
            return False, None, "This school has no recorded final scorecard."
        if assignment.pk not in self.live_assignments:
            return False, None, LIVE_OWNERSHIP_UNPROVEN
        live = self.live.get(assignment.team_id)
        return False, live.rank if live is not None else None, ""

    @cached_property
    def peer_context(self) -> ScorecardPeerContext:
        return build_peer_context(self.standings)

    def snapshot(self, event: Event, row: DeliveryRow) -> tuple[dict[str, object], dict[str, object]]:
        # Select the source once for this review. Never blend live cards with an official cohort.
        if self.uses_saved_scores:
            try:
                result = saved_scorecard(event, row.school_id, row.team_number)
                if result is None:
                    raise DispatchConflictError(_REFRESH)
                snapshot = cast("dict[str, object]", result.scorecard)
                _, context = read_frozen_scorecard(
                    snapshot, result.version, result.team_number, row.school_name, result.rank, result.total_score
                )
                return snapshot, context
            except ValueError as exc:
                raise DispatchConflictError(str(exc)) from exc
        if row.assignment_id not in self.live_assignments:
            raise DispatchConflictError(LIVE_OWNERSHIP_UNPROVEN)
        snapshot = serialize_scorecard(
            build_scorecard_context(self.live[row.team_id], self.standings, peer_context=self.peer_context)
        )
        return snapshot, context_from_snapshot(snapshot)


def _ledger(dispatch: ScorecardDispatch | None) -> QuerySet[ScorecardDelivery]:
    deliveries = ScorecardDelivery.objects.filter(dispatch=dispatch) if dispatch else ScorecardDelivery.objects.none()
    return deliveries.prefetch_related(
        Prefetch("recipients", queryset=ScorecardRecipient.objects.order_by("pk").prefetch_related("attempts"))
    )


def _default_addresses(info: SchoolInfo | None, school_id: int) -> list[str]:
    if not info or info.school_id != school_id:
        return []
    addresses: dict[str, str] = {}
    for address in info.emails:
        try:
            address = _clean_address(address)
        except ValidationError:
            continue  # An invalid imported contact must be corrected explicitly for dispatch.
        addresses.setdefault(_address_key(address), address)
    return list(addresses.values())


def _recipient_rows(
    delivery: ScorecardDelivery | None,
    defaults: list[str],
    *,
    legacy: bool,
    sendable: bool,
    paused: bool,
    owners: dict[str, set[int]],
) -> list[RecipientRow]:
    recipients: list[tuple[int | None, str, bool, bool, list[ScorecardAttempt]]] = []
    latest_by_address: dict[str, ScorecardAttempt] = {}
    unresolved_addresses = set()
    has_capture = delivery is not None and delivery.payload_id is not None
    if delivery:
        for recipient in delivery.recipients.all():
            attempts = list(recipient.attempts.all())
            for attempt in attempts:
                if attempt.status == Status.UNKNOWN and not attempt.reconciliation:
                    unresolved_addresses.add(attempt.address_key)
                previous = latest_by_address.get(attempt.address_key)
                if previous is None or attempt.pk > previous.pk:
                    latest_by_address[attempt.address_key] = attempt
            recipients.append((recipient.pk, recipient.address, recipient.enabled, recipient.bulk_eligible, attempts))
    else:
        recipients.extend((None, address, True, True, []) for address in defaults)

    rows = []
    for pk, address, enabled, bulk_eligible, attempts in recipients:
        key = _address_key(address)
        latest = latest_by_address.get(key)
        # Settle an attempt through the actual recipient, even if that address was subsequently disabled.
        own_latest = latest if latest is not None and latest.recipient_id == pk else None
        legacy_untracked = legacy and latest is None
        ready = enabled and sendable and key not in unresolved_addresses
        can_cancel = bool(paused and own_latest and own_latest.status == Status.PAUSED)
        rows.append(
            RecipientRow(
                pk,
                address,
                enabled,
                bulk_eligible,
                attempts,
                latest,
                legacy_untracked,
                can_send=ready and not legacy_untracked and latest is None,
                can_resend=ready and (latest is not None or (legacy_untracked and has_capture)),
                can_reconcile=bool(
                    own_latest and own_latest.status == Status.UNKNOWN and not own_latest.reconciliation
                ),
                can_send_current=ready and (has_capture or legacy_untracked),
                can_cancel=can_cancel,
                resume_conflict=(
                    can_cancel and delivery is not None and _belongs_to_other_school(key, delivery.school_id, owners)
                ),
            )
        )
    return rows


def _delivery_row(  # noqa: PLR0913
    event: Event,
    dispatch: ScorecardDispatch | None,
    assignment: EventTeamAssignment | None,
    delivery: ScorecardDelivery | None,
    info: SchoolInfo | None,
    scores: _EventScores | None,
    *,
    working: bool,
    legacy: bool,
    owners: dict[str, set[int]],
) -> DeliveryRow:
    if assignment is None:
        delivery = cast(ScorecardDelivery, delivery)
        team_number, school_id, school_name = delivery.team_number, delivery.school_id, delivery.school_name
        team_id = delivery.team_id
        assignment_id = delivery.assignment_id
        available = ranked = False
        current_saved, source_error = False, ""
    else:
        scores = cast(_EventScores, scores)
        team_number, school_id, school_name = assignment.team.team_number, assignment.school_id, assignment.school.name
        team_id = assignment.team_id
        assignment_id = assignment.pk
        current_saved, rank, source_error = scores.source(assignment)
        available = assignment.team.is_active and not source_error and (info is None or info.school_id == school_id)
        ranked = rank is not None
    paused = bool(dispatch and dispatch.paused_at)
    sendable = available and ranked and not working and not paused and settings.SCORECARD_DELIVERY_ENABLED
    recipients = _recipient_rows(
        delivery,
        _default_addresses(info, school_id),
        legacy=legacy,
        sendable=sendable,
        paused=paused,
        owners=owners,
    )
    identity = [event.pk, event.is_active, assignment_id, team_id, team_number, school_id, school_name, available]
    edit_token = _token([identity, [(r.id, r.address, r.enabled) for r in recipients]])
    bulk_address_keys = frozenset(
        _address_key(r.address) for r in recipients if sendable and r.enabled and r.bulk_eligible and r.latest is None
    )
    token = _token(
        [
            edit_token,
            legacy,
            settings.SCORECARD_DELIVERY_ENABLED,
            delivery.payload_id if delivery else None,
            dispatch.revision if dispatch else 0,
            working,
            ranked,
            current_saved,
            sorted(bulk_address_keys),
            [(r.latest.pk, r.latest.status, r.latest.reconciliation) if r.latest else None for r in recipients],
        ]
    )
    return DeliveryRow(
        team_number,
        team_id,
        school_id,
        school_name,
        assignment_id,
        delivery,
        recipients,
        token,
        edit_token,
        ranked,
        available,
        working,
        bulk_address_keys,
        current_saved,
        source_error,
    )


def _overview(event: Event, dispatch: ScorecardDispatch | None, scores: _EventScores | None) -> DispatchOverview:
    from registration.stage import ScorecardsEmailed

    legacy = bool((dispatch and dispatch.legacy) or ScorecardsEmailed.sends(event).exists())
    deliveries = {(card.team_number, card.school_id): card for card in _ledger(dispatch)}
    busy_teams = set()
    processing = False
    sending = False
    for card in deliveries.values():
        for recipient in card.recipients.all():
            for attempt in recipient.attempts.all():
                if attempt.status in IN_FLIGHT:
                    busy_teams.add(card.team_number)
                processing |= attempt.status in (Status.QUEUED, Status.SENDING)
                sending |= attempt.status == Status.SENDING
    paused = bool(dispatch and dispatch.paused_at)
    owners = _address_owners() if paused else {}
    if scores is not None:
        info_by_team = {
            info.team_id: info
            for info in SchoolInfo.objects.only("team_id", "school_id", "contact_email", "secondary_email")
        }
        assignments = event.team_assignments.select_related("school", "team").order_by("team__team_number")
        rows = [
            _delivery_row(
                event,
                dispatch,
                assignment,
                deliveries.pop((assignment.team.team_number, assignment.school_id), None),
                info_by_team.get(assignment.team_id),
                scores,
                working=assignment.team.team_number in busy_teams,
                legacy=legacy,
                owners=owners,
            )
            for assignment in assignments
        ]
    else:
        rows = []
    historical_rows = tuple(
        _delivery_row(
            event,
            dispatch,
            None,
            card,
            None,
            scores,
            working=card.team_number in busy_teams,
            legacy=legacy,
            owners=owners,
        )
        for card in sorted(deliveries.values(), key=lambda card: (card.team_number, card.pk))
    )
    if scores is None:
        rows = list(historical_rows)
        historical_rows = ()
    resume_conflict = paused and any(r.resume_conflict for row in (*rows, *historical_rows) for r in row.recipients)
    roster_token = (
        _token([event.pk, legacy, dispatch.revision if dispatch else 0, [row.token for row in rows]]) if scores else ""
    )
    return DispatchOverview(
        event,
        dispatch,
        rows,
        roster_token,
        settings.SCORECARD_DELIVERY_ENABLED,
        live=scores is not None,
        legacy=legacy,
        working=bool(busy_teams),
        processing=processing,
        can_resume=settings.SCORECARD_DELIVERY_ENABLED and paused and not sending and not resume_conflict,
        resume_conflict=resume_conflict,
        historical_rows=historical_rows,
    )


def dispatch_overview(event_id: int | None = None) -> DispatchOverview:
    """Current event or persisted history; a GET never materializes contacts or creates a dispatch."""
    event = Event.objects.open() if event_id is None else Event.objects.filter(pk=event_id).first()
    if event is None:
        return DispatchOverview(None, None, [], "", settings.SCORECARD_DELIVERY_ENABLED)
    dispatch = ScorecardDispatch.objects.filter(event=event).first()
    return _overview(event, dispatch, _EventScores.read(event) if event.is_active else None)


def _locked_dispatch(event_id: int, *, settling: bool = False) -> tuple[Event, ScorecardDispatch]:
    # Roster/event writers use this lock. Mail worker transitions serialize on the dispatch row below.
    school_list_lock()
    event = Event.objects.filter(pk=event_id).first()
    if event is not None:
        dispatches = ScorecardDispatch.objects.select_for_update()
        if settling:
            dispatch = dispatches.filter(event=event).first()
            if dispatch is not None:
                return event, dispatch
        elif event.is_active:
            dispatch, _ = dispatches.get_or_create(event=event)
            return event, dispatch
    raise DispatchConflictError(_REFRESH)


def _current_delivery(dispatch: ScorecardDispatch, row: DeliveryRow) -> ScorecardDelivery:
    if row.delivery is not None:
        return ScorecardDelivery.objects.select_for_update().get(pk=row.delivery.pk)
    delivery = ScorecardDelivery.objects.create(
        dispatch=dispatch,
        team_id=row.team_id,
        team_number=row.team_number,
        school_id=row.school_id,
        school_name=row.school_name,
        assignment_id=cast(int, row.assignment_id),
    )
    ScorecardRecipient.objects.bulk_create(
        ScorecardRecipient(delivery=delivery, address=r.address, address_key=_address_key(r.address))
        for r in row.recipients
    )
    return delivery


def _capture(
    event: Event,
    delivery: ScorecardDelivery,
    scores: _EventScores,
    row: DeliveryRow,
    custom_message: str,
) -> ScorecardPayload:
    snapshot, pdf_context = scores.snapshot(event, row)
    score = cast("dict[str, object]", pdf_context["score"])
    stats = cast("dict[str, object]", pdf_context["stats"])
    org = {"ORG_SHORT_NAME": settings.ORG_SHORT_NAME}
    context = {
        **score,
        **org,
        "school_name": row.school_name,
        "team_number": delivery.team_number,
        "event_date": event.date,
        "total_teams": stats["team_count"],
        "custom_message": custom_message,
    }
    subject = render_to_string("emails/scorecard_subject.txt", context).strip()
    if "\n" in subject or "\r" in subject:
        raise DispatchConflictError(
            "The school's name cannot be used in a mail subject. Correct the school name first."
        )
    text_body = render_to_string("emails/scorecard.txt", context)
    html_body = render_to_string("emails/scorecard.html", context)
    pdf_html = render_to_string(
        "scoring/scorecard_print.html", {**pdf_context, **org, "delivery_school": row.school_name}
    )
    payload = ScorecardPayload.objects.create(
        delivery=delivery,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        pdf_html=pdf_html,
        fingerprint=card_fingerprint(delivery.team_number, snapshot),
    )
    # Only capturing a version changes the default for new addresses. Resending an old one doesn't.
    delivery.payload = payload
    delivery.save(update_fields=["payload"])
    return payload


def _task_for(delivery: ScorecardDelivery) -> QueuedTask:
    _require_delivery_enabled()
    (task,) = QueuedTask.enqueue(SendScorecardTeam(card_id=delivery.pk))
    return task


def _enqueue(
    delivery: ScorecardDelivery,
    payload: ScorecardPayload,
    recipients: list[ScorecardRecipient],
    actor: str,
) -> None:
    task = _task_for(delivery)
    ScorecardAttempt.objects.bulk_create(
        ScorecardAttempt(
            recipient=recipient,
            task=task,
            payload=payload,
            address=recipient.address,
            address_key=recipient.address_key,
            requested_by=actor,
        )
        for recipient in recipients
    )
    delivery.task = task
    delivery.save(update_fields=["task"])


def _require_delivery_enabled() -> None:
    if not settings.SCORECARD_DELIVERY_ENABLED:
        raise DispatchConflictError(_DISABLED)


def _address_owners() -> dict[str, set[int]]:
    owners: dict[str, set[int]] = defaultdict(set)
    for school, primary, secondary in SchoolInfo.objects.values_list("school_id", "contact_email", "secondary_email"):
        for address in (primary, secondary):
            if address:
                owners[_address_key(address)].add(school)
    return owners


def _belongs_to_other_school(address: str, school_id: int, owners: dict[str, set[int]]) -> bool:
    # An address shared by schools is allowed; one listed only for other schools is not.
    return address in owners and school_id not in owners[address]


def address_held_by_other_school(address_key: str, school_id: int) -> bool:
    """Check a captured address against current contacts while holding the school-list lock."""
    return _belongs_to_other_school(address_key, school_id, _address_owners())


def _reject_other_school(addresses: frozenset[str], school_id: int, owners: dict[str, set[int]]) -> None:
    if any(_belongs_to_other_school(address, school_id, owners) for address in addresses):
        raise DispatchConflictError(
            "An address on this scorecard is listed for a different school. Correct it before sending."
        )


@transaction.atomic
def queue_unsent(  # noqa: PLR0913
    *,
    event_id: int,
    roster_token: str,
    actor: str,
    custom_message: str = "",
    team_number: int | None = None,
    confirm_legacy: bool = False,
) -> int:
    """Queue new default addresses, requiring explicit opt-in for untracked legacy deliveries."""
    validate_jsonb_storable(custom_message)
    event, dispatch = _locked_dispatch(event_id)
    _require_delivery_enabled()
    scores = _EventScores.read(event)
    overview = _overview(event, dispatch, scores)
    if not constant_time_compare(roster_token, overview.roster_token):
        raise DispatchConflictError(_REFRESH)
    if dispatch.paused_at:
        raise DispatchConflictError("Scorecard mail is paused. Fix the mail configuration and resume before sending.")
    if overview.legacy and not confirm_legacy:
        return 0
    queued = 0
    owners = _address_owners()
    for row in overview.rows:
        if (team_number is not None and row.team_number != team_number) or not row.bulk_address_keys:
            continue
        _reject_other_school(row.bulk_address_keys, row.school_id, owners)
        delivery = _current_delivery(dispatch, row)
        recipients = list(delivery.recipients.filter(enabled=True, address_key__in=row.bulk_address_keys))
        payload = delivery.payload or _capture(event, delivery, scores, row, custom_message)
        _enqueue(delivery, payload, recipients, actor)
        queued += 1
    return queued


@transaction.atomic
def delivery_action(  # noqa: PLR0913
    *,
    event_id: int,
    team_number: int,
    school_id: int,
    token: str,
    action: str,
    actor: str,
    recipient_id: int | None = None,
    attempt_id: int | None = None,
    source_address: str = "",
    address: str = "",
    confirm: bool = False,
    custom_message: str = "",
) -> None:
    """Mutate only the school, address and attempt that Gold reviewed."""
    editing = action in {"add", "edit", "remove"}
    settling = action in {"reconcile_accepted", "reconcile_failed", "cancel_paused"}
    if not (editing or settling or action in {"send", "resend", "send_current"}):
        raise DispatchConflictError("Unknown scorecard delivery action.")
    event, dispatch = _locked_dispatch(event_id, settling=settling)
    scores = _EventScores.read(event) if event.is_active else None
    overview = _overview(event, dispatch, scores)
    rows = (*overview.rows, *overview.historical_rows) if settling else overview.rows
    row = next((row for row in rows if row.team_number == team_number and row.school_id == school_id), None)
    if row is None or not constant_time_compare(token, row.edit_token if editing else row.token):
        raise DispatchConflictError(_REFRESH)
    if action == "add":
        if not row.can_edit:
            raise DispatchConflictError("This team's school or deliveries are not ready for an address change.")
        _replace_recipient(dispatch, row, None, address)
        return

    recipient = next(
        (
            r
            for r in row.recipients
            if (r.id == recipient_id if recipient_id is not None else r.id is None and r.address == source_address)
        ),
        None,
    )
    if recipient is None:
        raise DispatchConflictError(_REFRESH)
    latest = recipient.latest
    if action == "cancel_paused":
        if not (confirm and recipient.can_cancel and latest and latest.pk == attempt_id):
            raise DispatchConflictError("Confirm the current paused attempt before canceling it.")
        latest.status = Status.CANCELED
        latest.detail = ""
        latest.reconciled_by = actor
        latest.reconciled_at = latest.finished_at = timezone.now()
        latest.save(update_fields=["status", "detail", "reconciled_by", "reconciled_at", "finished_at"])
        return
    if action in {"reconcile_accepted", "reconcile_failed"}:
        if not (confirm and recipient.can_reconcile and latest and latest.pk == attempt_id):
            raise DispatchConflictError("Confirm the current unknown attempt before reconciling it.")
        latest.reconciliation = Reconciliation.ACCEPTED if action == "reconcile_accepted" else Reconciliation.FAILED
        latest.reconciled_by = actor
        latest.reconciled_at = timezone.now()
        latest.save(update_fields=["reconciliation", "reconciled_by", "reconciled_at"])
        return
    if editing:
        if not row.can_edit or not recipient.enabled:
            raise DispatchConflictError(
                "This address cannot be edited while a delivery is pending or the school is unavailable."
            )
        _replace_recipient(dispatch, row, recipient, address if action == "edit" else None)
        return

    if (latest.pk if latest else None) != attempt_id:
        raise DispatchConflictError(_REFRESH)
    _require_delivery_enabled()
    if latest and latest.status == Status.UNKNOWN and not latest.reconciliation:
        raise DispatchConflictError("Reconcile the previous unknown submission before sending to this address again.")
    if row.source_error:
        raise DispatchConflictError(row.source_error)
    if action == "resend":
        if not (confirm and recipient.can_resend):
            raise DispatchConflictError("Confirm sending the previously captured card to this address again.")
    elif action == "send_current":
        if not (confirm and recipient.can_send_current):
            raise DispatchConflictError("Confirm sending the current scorecard to this address.")
    elif not recipient.can_send:
        raise DispatchConflictError("This address is not ready to send. Review its delivery status first.")
    key = _address_key(recipient.address)
    _reject_other_school(frozenset({key}), row.school_id, _address_owners())
    delivery = _current_delivery(dispatch, row)
    target = delivery.recipients.get(enabled=True, address_key=key)
    if action == "resend":
        payload = latest.payload if latest is not None else cast(ScorecardPayload, delivery.payload)
    elif action == "send_current" or delivery.payload is None:
        validate_jsonb_storable(custom_message)
        payload = _capture(event, delivery, cast(_EventScores, scores), row, custom_message)
    else:
        payload = delivery.payload
    _enqueue(delivery, payload, [target], actor)


def _replace_recipient(
    dispatch: ScorecardDispatch,
    row: DeliveryRow,
    recipient: RecipientRow | None,
    address: str | None,
) -> None:
    if address is not None:
        address = _clean_address(address)
        key = _address_key(address)
        if recipient and recipient.address == address:
            return
        _reject_other_school(frozenset({key}), row.school_id, _address_owners())
        if any(r.enabled and r is not recipient and _address_key(r.address) == key for r in row.recipients):
            raise ValidationError("That address is already on this scorecard.")
    delivery = _current_delivery(dispatch, row)
    if recipient is not None:
        delivery.recipients.filter(enabled=True, address_key=_address_key(recipient.address)).update(enabled=False)
    if address is not None:
        ScorecardRecipient.objects.create(delivery=delivery, address=address, address_key=key, bulk_eligible=False)


@transaction.atomic
def resume_dispatch(*, event_id: int, revision: int) -> int:
    """Requeue only the definitely unsubmitted work held by this pause; never replay an unknown submission."""
    _, dispatch = _locked_dispatch(event_id, settling=True)
    _require_delivery_enabled()
    attempts = ScorecardAttempt.objects.filter(recipient__delivery__dispatch=dispatch)
    if dispatch.paused_at is None or dispatch.revision != revision:
        raise DispatchConflictError(_REFRESH)
    if attempts.filter(status=Status.SENDING).exists():
        raise DispatchConflictError("Wait for the in-progress submissions to settle before resuming mail.")
    paused = attempts.filter(status=Status.PAUSED)
    owners = _address_owners()
    if any(
        _belongs_to_other_school(address, school_id, owners)
        for address, school_id in paused.values_list("address_key", "recipient__delivery__school_id")
    ):
        raise DispatchConflictError(
            "A paused address is listed for a different school. Cancel that attempt before resuming."
        )
    deliveries = list(
        ScorecardDelivery.objects.select_for_update().filter(
            dispatch=dispatch, pk__in=paused.order_by().values_list("recipient__delivery_id", flat=True)
        )
    )
    for delivery in deliveries:
        task = _task_for(delivery)
        paused.filter(recipient__delivery=delivery).update(task=task, status=Status.QUEUED, detail="")
        delivery.task = task
        delivery.save(update_fields=["task"])
    dispatch.paused_at = None
    dispatch.revision += 1
    dispatch.save(update_fields=["paused_at", "revision"])
    return len(deliveries)
