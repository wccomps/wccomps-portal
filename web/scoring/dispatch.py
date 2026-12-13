"""Gold's event-bound scorecard delivery ledger and enqueue operations."""

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from email.errors import HeaderParseError
from email.headerregistry import Address
from enum import Enum
from functools import cached_property, partial
from itertools import chain
from typing import TypedDict, cast

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import OperationalError, transaction
from django.db.models import Exists, Func, JSONField, OuterRef, Prefetch, QuerySet
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.utils.encoding import punycode
from django_stubs_ext import WithAnnotations
from registration.locks import school_list_held, school_list_lock, scorecard_snapshot
from registration.models import Event, EventResult, EventTeamAssignment

from core.models import AuditLog, QueuedTask
from core.queued_tasks import SendScorecardTeam
from core.validators import validate_jsonb_storable
from team.models import SchoolInfo

from .calculator import Standing, compute_standings
from .models import ScorecardAttempt, ScorecardDelivery, ScorecardDispatch, ScorecardPayload, ScorecardRecipient
from .scorecard import ScorecardPeerContext, build_peer_context, build_scorecard_context
from .scorecard_pdf import render_scorecard_html
from .snapshot import context_from_snapshot, read_frozen_scorecard, serialize_scorecard

ADDRESS_LIMIT = 10
Status = ScorecardAttempt.Status
Reconciliation = ScorecardAttempt.Reconciliation
_SETTLEMENTS = {
    "cancel_paused": None,
    "reconcile_accepted": Reconciliation.ACCEPTED,
    "reconcile_failed": Reconciliation.FAILED,
}
_REFRESH = "This event or its deliveries changed. Reload the page and try again."


class DispatchConflictError(Exception):
    """The requested action no longer applies to the displayed event, school, or address."""


def scorecard_wire_address(address: str) -> str:
    """Canonical SMTP addr-spec: ASCII lower-case domain, unchanged local-part case."""
    address = address.strip()
    local, _, domain = address.rpartition("@")
    try:
        domain = (domain if domain.isascii() else punycode(domain)).lower()
    except UnicodeError as exc:
        raise ValidationError("Enter a valid email address.") from exc
    wire = f"{local}@{domain}"
    if len(address) > 254 or len(wire) > 254:
        raise ValidationError("Enter an email address no longer than 254 characters.")
    validate_email(wire)
    if not local.isascii():
        raise ValidationError("Enter a valid email address with an ASCII local part.")
    try:
        return Address(addr_spec=wire).addr_spec
    except ValueError, HeaderParseError:
        raise ValidationError("Enter a valid email address.") from None


def scorecard_address_key(address: str) -> str:
    """Use the SMTP destination for identity, not the conservative ownership check."""
    # Preserve visibility of older ledger entries that cannot be submitted by SMTP.
    try:
        return scorecard_wire_address(address)
    except ValidationError:
        return address.strip()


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
    address_key: str
    enabled: bool
    attempts: list[ScorecardAttempt]
    latest: ScorecardAttempt | None
    legacy_untracked: bool
    legacy_delivered: bool
    can_queue: bool
    can_reconcile: bool
    can_cancel: bool
    address_conflict: bool = False
    resume_conflict: bool = False

    @property
    def status(self) -> ScorecardAttempt.Status | None:
        if self.latest:
            return Status(self.latest.reconciliation or self.latest.status)
        return Status.ACCEPTED if self.legacy_delivered else None

    @property
    def needs_attention(self) -> bool:
        return self.address_conflict or self.status in {Status.FAILED, Status.UNKNOWN, Status.PAUSED}


class CardProblem(Enum):
    WRONG_SLOT = "This school's saved scorecard is for a different team number."
    NO_RESULT = "This school has no recorded final scorecard."
    ROSTER_UNLOCKED = "Live scorecard mail requires a locked roster."
    UNAVAILABLE = "This school is unavailable for new delivery."
    UNRANKED = "This team is not ranked."


_CardSource = Standing | EventResult | CardProblem | None


@dataclass(frozen=True)
class DeliveryRow:
    team_number: int
    team_id: int
    school_id: int
    school_name: str
    delivery: ScorecardDelivery | None
    recipients: list[RecipientRow]
    unresolved_addresses: set[str]
    token: str
    new_delivery_blocker: CardProblem | None
    available: bool
    working: bool
    processing: bool
    bulk_recipients: tuple[RecipientRow, ...]
    paused: bool
    source: _CardSource

    @property
    def current_saved(self) -> bool:
        return isinstance(self.source, EventResult)

    @property
    def can_edit(self) -> bool:
        return self.available and not self.working

    @property
    def email_slots(self) -> list[RecipientRow | None]:
        slots: list[RecipientRow | None] = [recipient for recipient in self.recipients if recipient.enabled]
        slots.extend([None] * (2 - len(slots)))
        return slots

    @property
    def other_recipients(self) -> list[RecipientRow]:
        return [r for r in self.recipients if not r.enabled and (r.attempts or r.legacy_delivered)]

    @cached_property
    def delivery_counts(self) -> tuple[int, int, int]:
        addresses = sent = attention = 0
        for recipient in self.recipients:
            if recipient.enabled:
                addresses += 1
                sent += recipient.status == Status.ACCEPTED
                attention += recipient.needs_attention
        return addresses, sent, attention

    @property
    def team_status(self) -> str:
        addresses, sent, attention = self.delivery_counts
        if not addresses:
            return "No address"
        if attention:
            return "Needs attention"
        if sent == addresses:
            return "Sent"
        if sent:
            return "Partially sent"
        return "Ready"

    @property
    def resend(self) -> bool:
        return any(recipient.attempts or recipient.legacy_delivered for recipient in self.recipients)

    @property
    def possible_duplicate(self) -> bool:
        return self.resend or any(r.legacy_untracked for r in self.recipients)

    @property
    def can_send_team(self) -> bool:
        return not (self.new_delivery_blocker or self.working or self.paused)


@dataclass(frozen=True)
class DispatchOverview:
    event: Event | None
    dispatch: ScorecardDispatch | None
    rows: list[DeliveryRow]
    roster_token: str
    processing: bool = False
    live: bool = False
    can_resume: bool = False
    resume_conflict: bool = False
    historical_rows: tuple[DeliveryRow, ...] = ()

    @property
    def all_rows(self) -> list[DeliveryRow]:
        return [*self.rows, *self.historical_rows] if self.historical_rows else self.rows


@dataclass
class _EventScores:
    standings: list[Standing]
    live: dict[int, Standing]
    saved: dict[int, EventResult]

    @classmethod
    def read(cls, event: Event) -> _EventScores:
        saved = {result.school_id: result for result in event.results.order_by().defer("scorecard")}
        needs_live_scores = not (saved or event.is_finalized)
        standings = compute_standings() if needs_live_scores and event.roster_is_locked else []
        return cls(standings, {score.team.pk: score for score in standings}, saved)

    def source(self, event: Event, assignment: EventTeamAssignment) -> _CardSource:
        saved = self.saved.get(assignment.school_id)
        if saved is not None:
            if saved.team_number != assignment.team.team_number:
                return CardProblem.WRONG_SLOT
            return saved
        if self.saved or event.is_finalized:
            return CardProblem.NO_RESULT
        if not event.roster_is_locked:
            return CardProblem.ROSTER_UNLOCKED
        return self.live.get(assignment.team_id)

    @cached_property
    def peer_context(self) -> ScorecardPeerContext:
        return build_peer_context(self.standings)

    def snapshot(self, row: DeliveryRow) -> tuple[dict[str, object], dict[str, object]]:
        source = row.source
        if isinstance(source, EventResult):
            try:
                snapshot = cast("dict[str, object]", source.scorecard)
                _, context = read_frozen_scorecard(
                    snapshot, source.version, source.team_number, row.school_name, source.rank, source.total_score
                )
                return snapshot, context
            except ValueError as exc:
                raise DispatchConflictError(str(exc)) from exc
        snapshot = serialize_scorecard(
            build_scorecard_context(cast(Standing, source), self.standings, peer_context=self.peer_context)
        )
        return snapshot, context_from_snapshot(snapshot)


class _RecipientEvidence(TypedDict):
    has_earlier_receipt: bool


type _RecipientsWithEvidence = QuerySet[WithAnnotations[ScorecardRecipient, _RecipientEvidence]]


def _earlier_receipt() -> Exists:
    return Exists(
        AuditLog.objects.filter(
            action="legacy_scorecard_delivered",
            target_entity="scorecard_recipient",
            target_id=OuterRef("pk"),
            details__event=Func(
                OuterRef("delivery__dispatch__event_id"), function="TO_JSONB", output_field=JSONField()
            ),
        )
    )


def _ledger(dispatch: ScorecardDispatch | None) -> dict[tuple[int, int], ScorecardDelivery]:
    if dispatch is None:
        return {}
    cards = ScorecardDelivery.objects.filter(dispatch=dispatch).prefetch_related(
        Prefetch(
            "recipients",
            queryset=ScorecardRecipient.objects.annotate(has_earlier_receipt=_earlier_receipt())
            .order_by("pk")
            .prefetch_related("attempts"),
        )
    )
    return {(card.team_number, card.school_id): card for card in cards}


def _school_contacts() -> Iterator[tuple[int, tuple[int, dict[str, str]]]]:
    contacts = SchoolInfo.objects.order_by().values_list("team_id", "school_id", "contact_email", "secondary_email")
    for team_id, school_id, primary, secondary in contacts:
        addresses: dict[str, str] = {}
        for value in (primary, secondary):
            if not value:
                continue
            address = value.strip()
            try:
                key = scorecard_wire_address(address)
            except ValidationError:
                continue  # An invalid imported contact must be corrected explicitly for dispatch.
            addresses.setdefault(key, address)
        yield team_id, (school_id, addresses)


@dataclass
class _Contacts:
    by_team: dict[int, tuple[int, dict[str, str]]]

    @classmethod
    def read(cls) -> _Contacts:
        return cls(dict(_school_contacts()))

    @cached_property
    def owners(self) -> dict[str, set[tuple[str, int]]]:
        owners: dict[str, set[tuple[str, int]]] = defaultdict(set)
        for school, addresses in self.by_team.values():
            for key in addresses:
                owners[key.casefold()].add((key, school))
        return owners

    def conflicts(self, key: str, school_id: int) -> bool:
        # Case variants can alias. Exact sharing is safe only when both schools list the address.
        matches = self.owners.get(key.casefold(), ())
        listed = (key, school_id) in matches
        return any(owner != school_id and (address != key or not listed) for address, owner in matches)


def _current_addresses(defaults: dict[str, str], stored: Iterable[ScorecardRecipient]) -> dict[str, str]:
    addresses = defaults.copy()
    for recipient in stored:
        if not recipient.enabled:
            addresses.pop(recipient.address_key, None)
        elif not recipient.bulk_eligible:
            addresses[recipient.address_key] = recipient.address
    return addresses


@dataclass
class _DestinationHistory:
    latest: ScorecardAttempt
    accepted: ScorecardAttempt | None = None
    unresolved: bool = False


def _destination_history(recipients: Iterable[ScorecardRecipient]) -> dict[str, _DestinationHistory]:
    """Group attempts within one school delivery, including old spellings of the same SMTP destination."""
    history: dict[str, _DestinationHistory] = {}
    for recipient in recipients:
        for attempt in recipient.attempts.all():
            key = scorecard_address_key(attempt.address)
            entry = history.get(key)
            if entry is None:
                history[key] = entry = _DestinationHistory(attempt)
            elif attempt.pk > entry.latest.pk:
                entry.latest = attempt
            status = attempt.reconciliation or attempt.status
            if status == Status.ACCEPTED and (entry.accepted is None or attempt.pk > entry.accepted.pk):
                entry.accepted = attempt
            elif status == Status.UNKNOWN:
                entry.unresolved = True
    return history


def current_delivery_history(
    deliveries: Iterable[ScorecardDelivery],
) -> Iterator[tuple[int, list[_DestinationHistory | None]]]:
    """Coverage for each school's current destinations, including defaults with no attempts."""
    by_team = dict(_school_contacts())
    for delivery in deliveries:
        school_id, defaults = by_team.get(delivery.team_id, (None, {}))
        recipients = delivery.recipients.all()
        addresses = _current_addresses(defaults if school_id == delivery.school_id else {}, recipients)
        history = _destination_history(recipients)
        yield delivery.school_id, [history.get(scorecard_address_key(address)) for address in addresses.values()]


def legacy_delivered_recipients() -> QuerySet[ScorecardRecipient]:
    """Recipients with historical evidence attached to their own event, not a current mail attempt."""
    return ScorecardRecipient.objects.filter(_earlier_receipt())


def _recipient_rows(  # noqa: PLR0913
    delivery: ScorecardDelivery | None,
    defaults: dict[str, str],
    *,
    school_id: int,
    live: bool,
    legacy: bool,
    sendable: bool,
    paused: bool,
    contacts: _Contacts,
) -> tuple[list[RecipientRow], set[str]]:
    recipients: list[tuple[int | None, str, str, bool, bool, list[ScorecardAttempt]]] = []
    earlier_addresses: set[str] = set()
    stored = cast("_RecipientsWithEvidence", delivery.recipients.all()) if delivery else ()
    history = _destination_history(stored)
    unresolved_addresses = {key for key, entry in history.items() if entry.unresolved}
    addresses = _current_addresses(defaults, stored) if live else {}
    # Try replacements in the gaps left by defaults before the editor compacts the row.
    replacements = iter(key for key in addresses if key not in defaults)
    order = [key if key in addresses else next(replacements, None) for key in defaults]
    order.extend(replacements)
    contact_order = {key: position for position, key in enumerate(order) if key is not None}
    for recipient in stored:
        key = recipient.address_key
        current = addresses.pop(key, None) if recipient.enabled else None
        enabled = recipient.enabled and (not live or current is not None)
        attempts = list(recipient.attempts.all())
        if recipient.has_earlier_receipt:
            # Older rows for the same SMTP destination can still hold receipt evidence.
            earlier_addresses.add(scorecard_address_key(recipient.address))
        if not attempts and not recipient.has_earlier_receipt and recipient.enabled and not enabled:
            continue
        recipients.append((recipient.pk, current or recipient.address, key, enabled, recipient.bulk_eligible, attempts))
    recipients.extend((None, address, key, True, True, []) for key, address in addresses.items())

    rows = []
    for pk, address, key, enabled, bulk_eligible, attempts in recipients:
        wire_key = scorecard_address_key(address)
        # Settle the actual attempt even if an older ledger has multiple spellings for this mailbox.
        own_latest = attempts[0] if attempts else None
        needs_review = bool(own_latest and own_latest.status == Status.UNKNOWN and not own_latest.reconciliation)
        held = bool(own_latest and own_latest.status == Status.PAUSED)
        entry = history.get(wire_key)
        latest = own_latest if held or needs_review else entry.latest if entry else None
        legacy_delivered = wire_key in earlier_addresses
        legacy_untracked = legacy and not legacy_delivered and latest is None
        conflict = contacts.conflicts(key, school_id)
        ready = enabled and sendable and not conflict and wire_key not in unresolved_addresses
        can_cancel = paused and held
        rows.append(
            RecipientRow(
                pk,
                address,
                key,
                enabled,
                [latest, *attempts] if latest and latest.recipient_id != pk else attempts,
                latest,
                legacy_untracked,
                legacy_delivered,
                can_queue=ready and bulk_eligible and latest is None and not legacy_delivered,
                can_reconcile=needs_review,
                can_cancel=can_cancel,
                address_conflict=live and (enabled or bool(attempts)) and conflict,
                resume_conflict=(
                    can_cancel
                    and own_latest is not None
                    and contacts.conflicts(scorecard_address_key(own_latest.address), school_id)
                ),
            )
        )
    if live:
        rows.sort(key=lambda row: contact_order[row.address_key] if row.enabled else len(order))
    return rows, unresolved_addresses


def _delivery_row(  # noqa: PLR0913
    event: Event,
    assignment: EventTeamAssignment | None,
    delivery: ScorecardDelivery | None,
    contacts: _Contacts,
    scores: _EventScores | None,
    *,
    paused: bool,
    busy_teams: set[int],
    processing_deliveries: set[tuple[int, int]],
    legacy: bool,
) -> DeliveryRow:
    defaults: dict[str, str] = {}
    if assignment is None:
        delivery = cast(ScorecardDelivery, delivery)
        team_number, school_id, school_name = delivery.team_number, delivery.school_id, delivery.school_name
        team_id = delivery.team_id
        subject = ("delivery", delivery.pk)
        available = False
        source: _CardSource = None
    else:
        scores = cast(_EventScores, scores)
        team_number, school_id, school_name = assignment.team.team_number, assignment.school_id, assignment.school.name
        team_id = assignment.team_id
        subject = ("assignment", assignment.pk)
        source = scores.source(event, assignment)
        contact_school, contact_addresses = contacts.by_team.get(team_id, (None, {}))
        if contact_school == school_id:
            defaults = contact_addresses
        available = assignment.team.is_active and contact_school == school_id
    ranked = isinstance(source, (Standing, EventResult)) and source.rank is not None
    new_delivery_blocker = None
    if not available:
        new_delivery_blocker = CardProblem.UNAVAILABLE
    elif isinstance(source, CardProblem):
        new_delivery_blocker = source
    elif not ranked:
        new_delivery_blocker = CardProblem.UNRANKED
    working = team_number in busy_teams
    sendable = not new_delivery_blocker and not working and not paused
    recipients, unresolved_addresses = _recipient_rows(
        delivery,
        defaults,
        school_id=school_id,
        live=assignment is not None,
        legacy=legacy,
        sendable=sendable,
        paused=paused,
        contacts=contacts,
    )
    processing = (team_number, school_id) in processing_deliveries
    bulk_recipients = tuple(r for r in recipients if r.can_queue)
    token = _token(
        [
            event.pk,
            event.is_active,
            subject,
            team_id,
            team_number,
            school_id,
            school_name,
            available,
            processing,
            event.roster_state,
            legacy,
            delivery.payload_id if delivery else None,
            paused,
            working,
            ranked,
            source.pk if isinstance(source, EventResult) else None,
            source.name if isinstance(source, CardProblem) else None,
            [
                (
                    r.id,
                    r.address,
                    r.enabled,
                    r.can_queue,
                    r.address_conflict,
                    r.resume_conflict,
                    r.legacy_delivered,
                    [(a.pk, a.status, a.reconciliation) for a in r.attempts],
                )
                for r in recipients
            ],
        ]
    )
    return DeliveryRow(
        team_number,
        team_id,
        school_id,
        school_name,
        delivery,
        recipients,
        unresolved_addresses,
        token,
        new_delivery_blocker,
        available,
        working,
        processing,
        bulk_recipients,
        paused,
        source,
    )


def _overview(
    event: Event,
    dispatch: ScorecardDispatch | None,
    deliveries: dict[tuple[int, int], ScorecardDelivery],
    scores: _EventScores | None,
    contacts: _Contacts,
) -> DispatchOverview:
    legacy = bool(dispatch and dispatch.legacy)
    busy_teams = set()
    processing_deliveries = set()
    sending = False
    for key, card in deliveries.items():
        for recipient in card.recipients.all():
            for attempt in recipient.attempts.all():
                status = attempt.status
                if status in (Status.QUEUED, Status.SENDING):
                    processing_deliveries.add(key)
                elif status != Status.PAUSED:
                    continue
                busy_teams.add(card.team_number)
                sending |= status == Status.SENDING
    paused = bool(dispatch and dispatch.paused_at)
    build_row = partial(
        _delivery_row,
        event,
        paused=paused,
        contacts=contacts,
        scores=scores,
        busy_teams=busy_teams,
        processing_deliveries=processing_deliveries,
        legacy=legacy,
    )
    rows = []
    if scores is not None:
        for assignment in event.team_assignments.select_related("school", "team").order_by("team__team_number"):
            key = (assignment.team.team_number, assignment.school_id)
            rows.append(build_row(assignment, deliveries.pop(key, None)))
    # Closed events have only history. For open events keep it out of counts and new sends.
    remaining = (build_row(None, card) for card in sorted(deliveries.values(), key=lambda c: (c.team_number, c.pk)))
    if scores is not None:
        history = tuple(remaining)
    else:
        rows.extend(remaining)
        history = ()
    resume_conflict = paused and any(r.resume_conflict for row in chain(rows, history) for r in row.recipients)
    roster_token = (
        _token([event.pk, legacy, dispatch.revision if dispatch else 0, [row.token for row in rows]]) if scores else ""
    )
    return DispatchOverview(
        event,
        dispatch,
        rows,
        roster_token,
        live=scores is not None,
        processing=bool(processing_deliveries),
        can_resume=paused and not sending and not resume_conflict,
        resume_conflict=resume_conflict,
        historical_rows=history,
    )


def dispatch_overview(event_id: int | None = None) -> DispatchOverview:
    """Current event or persisted history; a GET never materializes contacts or creates a dispatch."""
    event = Event.objects.open() if event_id is None else Event.objects.filter(pk=event_id).first()
    if event is None:
        return DispatchOverview(None, None, [], "")
    # Read the pause and its attempts under the worker's lock, then release it before computing standings.
    with transaction.atomic():
        dispatch = ScorecardDispatch.objects.select_for_update().filter(event=event).first()
        deliveries = _ledger(dispatch)
    contacts = _Contacts.read() if event.is_active or (dispatch and dispatch.paused_at) else _Contacts({})
    return _overview(event, dispatch, deliveries, _EventScores.read(event) if event.is_active else None, contacts)


@contextmanager
def _capture_transaction() -> Iterator[None]:
    """Hold the roster lock and read standings and card details from one PostgreSQL snapshot."""
    try:
        with school_list_held(), scorecard_snapshot():
            yield
    except OperationalError as exc:
        if getattr(exc.__cause__, "pgcode", None) == "40001":
            raise DispatchConflictError(_REFRESH) from exc
        raise


def _locked_dispatch(event_id: int, *, settling: bool = False) -> tuple[Event, ScorecardDispatch]:
    # Callers hold the school-list lock; mail worker transitions serialize on the dispatch row.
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
        return row.delivery
    return ScorecardDelivery.objects.create(
        dispatch=dispatch,
        team_id=row.team_id,
        team_number=row.team_number,
        school_id=row.school_id,
        school_name=row.school_name,
    )


def _capture(
    event: Event,
    delivery: ScorecardDelivery,
    scores: _EventScores,
    row: DeliveryRow,
    custom_message: str,
) -> ScorecardPayload:
    snapshot, pdf_context = scores.snapshot(row)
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
    pdf_html = render_scorecard_html({**pdf_context, "delivery_school": row.school_name})
    payload = ScorecardPayload.objects.create(
        delivery=delivery,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        pdf_html=pdf_html,
        fingerprint=card_fingerprint(delivery.team_number, snapshot),
    )
    if delivery.payload_id is None:
        delivery.payload = payload
        delivery.save(update_fields=["payload"])
    return payload


def _task_for(delivery: ScorecardDelivery) -> QueuedTask:
    (task,) = QueuedTask.enqueue(SendScorecardTeam(card_id=delivery.pk))
    return task


def _enqueue(
    delivery: ScorecardDelivery,
    payload: ScorecardPayload,
    targets: Iterable[tuple[int | None, str]],
    actor: str,
) -> None:
    task = _task_for(delivery)
    ScorecardAttempt.objects.bulk_create(
        ScorecardAttempt(
            recipient_id=recipient_id
            if recipient_id is not None
            else delivery.recipients.create(address=address, address_key=scorecard_address_key(address)).pk,
            task=task,
            payload=payload,
            address=address,
            requested_by=actor,
        )
        for recipient_id, address in targets
    )


def address_conflicts_with_other_schools(address: str, school_id: int) -> bool:
    """Check the SMTP destination against other schools' contacts under the school-list lock."""
    return _Contacts.read().conflicts(scorecard_address_key(address), school_id)


@_capture_transaction()
def queue_unsent(
    *,
    event_id: int,
    roster_token: str,
    actor: str,
    custom_message: str = "",
) -> int:
    """Queue default addresses with no recorded delivery or attempt."""
    validate_jsonb_storable(custom_message)
    event, dispatch = _locked_dispatch(event_id)
    scores = _EventScores.read(event)
    overview = _overview(event, dispatch, _ledger(dispatch), scores, _Contacts.read())
    if not constant_time_compare(roster_token, overview.roster_token):
        raise DispatchConflictError(_REFRESH)
    if dispatch.paused_at:
        raise DispatchConflictError("Scorecard mail is paused. Fix the mail configuration and resume before sending.")
    queued = 0
    for row in overview.rows:
        if not row.bulk_recipients:
            continue
        delivery = _current_delivery(dispatch, row)
        payload = delivery.payload or _capture(event, delivery, scores, row, custom_message)
        _enqueue(delivery, payload, ((r.id, r.address) for r in row.bulk_recipients), actor)
        queued += 1
    return queued


@_capture_transaction()
def delivery_action(  # noqa: PLR0913
    *,
    event_id: int,
    team_number: int,
    school_id: int,
    token: str,
    action: str,
    actor: str,
    addresses: tuple[str, ...] = (),
    recipient_id: int | None = None,
    attempt_id: int | None = None,
    confirm: bool = False,
    custom_message: str = "",
) -> None:
    sending = action == "send_team"
    settling = action in _SETTLEMENTS
    if not (sending or settling or action == "save_team"):
        raise DispatchConflictError("Unknown scorecard delivery action.")
    event, dispatch = _locked_dispatch(event_id, settling=settling)
    scores = _EventScores.read(event) if event.is_active else None
    contacts = _Contacts.read()
    overview = _overview(event, dispatch, _ledger(dispatch), scores, contacts)
    rows = overview.all_rows if settling else overview.rows
    row = next((row for row in rows if row.team_number == team_number and row.school_id == school_id), None)
    if row is None or not constant_time_compare(token, row.token):
        raise DispatchConflictError(_REFRESH)
    if settling:
        _settle_attempt(row, recipient_id, attempt_id, _SETTLEMENTS[action], actor, confirm)
        return

    if not confirm:
        raise DispatchConflictError("Confirm the current scorecard delivery action.")
    if sending and row.new_delivery_blocker:
        raise DispatchConflictError(row.new_delivery_blocker.value)
    if sending and row.paused:
        raise DispatchConflictError("Scorecard mail is paused. Fix the mail configuration and resume before sending.")
    if not row.can_edit:
        raise DispatchConflictError("This team's school or deliveries are not ready for this action.")
    current = {r.address_key: r for r in row.recipients if r.enabled}
    submitted = _submitted_addresses(addresses, current, contacts, row, sending=sending)
    if sending:
        validate_jsonb_storable(custom_message)
    elif len(current) == len(submitted) and all(submitted.get(k) == r.address for k, r in current.items()):
        return
    delivery = _current_delivery(dispatch, row)
    targets: list[tuple[int | None, str]] | None = [] if sending else None
    _save_recipients(delivery, current, submitted, targets)
    if targets is not None:
        payload = _capture(event, delivery, cast(_EventScores, scores), row, custom_message)
        _enqueue(delivery, payload, targets, actor)


def _settle_attempt(
    row: DeliveryRow,
    recipient_id: int | None,
    attempt_id: int | None,
    resolution: ScorecardAttempt.Reconciliation | None,
    actor: str,
    confirm: bool,
) -> None:
    recipient = next((r for r in row.recipients if r.id == recipient_id), None)
    if recipient_id is None or recipient is None:
        raise DispatchConflictError(_REFRESH)
    latest = recipient.latest
    allowed = recipient.can_cancel if resolution is None else recipient.can_reconcile
    if not (confirm and allowed and latest and latest.pk == attempt_id):
        if resolution is None:
            raise DispatchConflictError("Confirm the current paused attempt before canceling it.")
        raise DispatchConflictError("Confirm the current unknown attempt before reconciling it.")
    latest.reconciled_by = actor
    latest.reconciled_at = timezone.now()
    if resolution is None:
        latest.status = Status.CANCELED
        latest.detail = ""
        latest.finished_at = latest.reconciled_at
        latest.save(update_fields=["status", "detail", "reconciled_by", "reconciled_at", "finished_at"])
        return
    latest.reconciliation = resolution
    latest.save(update_fields=["reconciliation", "reconciled_by", "reconciled_at"])


def _submitted_addresses(
    addresses: tuple[str, ...],
    current: dict[str, RecipientRow],
    contacts: _Contacts,
    row: DeliveryRow,
    *,
    sending: bool,
) -> dict[str, str]:
    if len(addresses) < max(2, len(current)):
        raise DispatchConflictError(_REFRESH)
    submitted: dict[str, str] = {}
    for value in addresses:
        if not (address := value.strip()):
            continue
        key = scorecard_wire_address(address)
        if key in submitted:
            raise ValidationError("That address is already on this scorecard.")
        changed = key not in current or current[key].address != address
        if (sending or changed) and contacts.conflicts(key, row.school_id):
            raise DispatchConflictError(
                "This address conflicts with another school's contact. Correct it before sending."
            )
        submitted[key] = address
        if len(submitted) > ADDRESS_LIMIT:
            raise ValidationError(f"Use at most {ADDRESS_LIMIT} email addresses per team.")

    if sending:
        if not submitted:
            raise ValidationError("Enter at least one email address before sending.")
        if not row.unresolved_addresses.isdisjoint(submitted):
            raise DispatchConflictError(
                "Reconcile the previous unknown submission before sending to this address again."
            )
    return submitted


def _save_recipients(
    delivery: ScorecardDelivery,
    current: dict[str, RecipientRow],
    submitted: dict[str, str],
    targets: list[tuple[int | None, str]] | None,
) -> None:
    for key, removed in current.items():
        if key in submitted:
            continue
        if removed.id is None:
            delivery.recipients.create(address=removed.address, address_key=key, enabled=False)
        else:
            delivery.recipients.filter(pk=removed.id).update(enabled=False)

    for key, address in submitted.items():
        previous = current.get(key)
        recipient_id = previous.id if previous is not None else None
        if previous is None or previous.address != address:
            if recipient_id is None:
                recipient_id = (
                    delivery.recipients.filter(address_key=key)
                    .order_by("-enabled", "-pk")
                    .values_list("pk", flat=True)
                    .first()
                )
            if recipient_id is None:
                recipient_id = delivery.recipients.create(address=address, address_key=key, bulk_eligible=False).pk
            else:
                delivery.recipients.filter(pk=recipient_id).update(address=address, enabled=True, bulk_eligible=False)
        if targets is not None:
            targets.append((recipient_id, address))


@transaction.atomic
def resume_dispatch(*, event_id: int, revision: int) -> int:
    """Requeue paused attempts the relay did not accept; never replay an unknown submission."""
    school_list_lock()
    _, dispatch = _locked_dispatch(event_id, settling=True)
    attempts = ScorecardAttempt.objects.filter(recipient__delivery__dispatch=dispatch)
    if dispatch.paused_at is None or dispatch.revision != revision:
        raise DispatchConflictError(_REFRESH)
    if attempts.filter(status=Status.SENDING).exists():
        raise DispatchConflictError("Wait for the in-progress submissions to settle before resuming mail.")
    paused = attempts.filter(status=Status.PAUSED)
    contacts = _Contacts.read()
    if any(
        contacts.conflicts(scorecard_address_key(address), school_id)
        for address, school_id in paused.values_list("address", "recipient__delivery__school_id")
    ):
        raise DispatchConflictError(
            "A paused address conflicts with another school's contact. Cancel that attempt before resuming."
        )
    deliveries = ScorecardDelivery.objects.filter(
        dispatch=dispatch, pk__in=paused.order_by().values_list("recipient__delivery_id", flat=True)
    )
    for delivery in deliveries:
        task = _task_for(delivery)
        paused.filter(recipient__delivery=delivery).update(task=task, status=Status.QUEUED, detail="")
    dispatch.paused_at = None
    dispatch.revision += 1
    dispatch.save(update_fields=["paused_at", "revision"])
    return len(deliveries)
