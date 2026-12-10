"""Gold's event-bound scorecard delivery ledger and enqueue operations."""

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from email.errors import HeaderParseError
from email.headerregistry import Address
from functools import cached_property
from typing import TypedDict, cast

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import OperationalError, connection, transaction
from django.db.models import Exists, Func, JSONField, OuterRef, Prefetch, QuerySet
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.utils.encoding import punycode
from django_stubs_ext import WithAnnotations
from registration.locks import school_list_held, school_list_lock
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

Status = ScorecardAttempt.Status
Reconciliation = ScorecardAttempt.Reconciliation
_REFRESH = "This event or its deliveries changed. Reload the page and try again."
_DISABLED = "Scorecard delivery is disabled. Ask an administrator to enable it after updating the mail worker."
# Older forms hashed this legacy refusal verbatim. Changing UI copy must not invalidate reviewed actions.
_LEGACY_ROSTER_FINGERPRINT_INPUT = (
    "The school roster for earlier scores is unverified. Only saved school scorecards can be sent."
)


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
    bulk_eligible: bool
    attempts: list[ScorecardAttempt]
    latest: ScorecardAttempt | None
    legacy_untracked: bool
    legacy_delivered: bool
    can_send: bool
    can_resend: bool
    can_reconcile: bool
    can_send_current: bool
    can_cancel: bool
    address_conflict: bool = False
    resume_conflict: bool = False


@dataclass(frozen=True)
class _SavedCard:
    pk: int
    team_number: int
    rank: int | None


_CardSource = Standing | _SavedCard | str | None


@dataclass(frozen=True)
class DeliveryRow:
    team_number: int
    team_id: int
    school_id: int
    school_name: str
    delivery: ScorecardDelivery | None
    recipients: list[RecipientRow]
    token: str
    edit_token: str
    new_delivery_blocker: str
    available: bool
    working: bool
    processing: bool
    bulk_address_keys: frozenset[str]
    source: _CardSource

    @property
    def current_saved(self) -> bool:
        return isinstance(self.source, _SavedCard)

    @property
    def source_error(self) -> str:
        return self.source if isinstance(self.source, str) else ""

    @property
    def has_capture(self) -> bool:
        return self.delivery is not None and self.delivery.payload_id is not None

    @property
    def can_edit(self) -> bool:
        return self.available and not self.working


@dataclass(frozen=True)
class DispatchOverview:
    event: Event | None
    dispatch: ScorecardDispatch | None
    rows: list[DeliveryRow]
    roster_token: str
    delivery_enabled: bool
    legacy: bool = False
    processing: bool = False
    live: bool = False
    can_resume: bool = False
    resume_conflict: bool = False
    historical_rows: tuple[DeliveryRow, ...] = ()
    current_card_notice: str = ""


@dataclass
class _EventScores:
    standings: list[Standing]
    live: dict[int, Standing]
    saved: dict[int, _SavedCard]
    current_card_notice: str

    @classmethod
    def read(cls, event: Event) -> _EventScores:
        saved = {
            school_id: _SavedCard(pk, number, rank)
            for school_id, pk, number, rank in event.results.order_by().values_list(
                "school_id", "pk", "team_number", "rank"
            )
        }
        needs_live_scores = not (saved or event.is_finalized)
        standings = compute_standings() if needs_live_scores and event.roster_state == Event.RosterState.FROZEN else []
        notice = (
            "You can view earlier deliveries, but you can’t email a new scorecard from this event’s live standings."
            if needs_live_scores and event.roster_state == Event.RosterState.LEGACY
            else ""
        )
        return cls(standings, {score.team.pk: score for score in standings}, saved, notice)

    def source(self, event: Event, assignment: EventTeamAssignment) -> _CardSource:
        saved = self.saved.get(assignment.school_id)
        if saved is not None:
            if saved.team_number != assignment.team.team_number:
                return "This school's saved scorecard is for a different team number."
            return saved
        if self.saved or event.is_finalized:
            return "This school has no recorded final scorecard."
        if event.roster_state == Event.RosterState.SETUP:
            return (
                "Live scorecard mail requires a roster frozen at Start and no earlier scoring evidence for this team."
            )
        if self.current_card_notice:
            return self.current_card_notice
        if assignment.prestart_score_evidence:
            return "This team has scoring or grading evidence from before Start. Only its saved scorecard can be sent."
        return self.live.get(assignment.team_id)

    @cached_property
    def peer_context(self) -> ScorecardPeerContext:
        return build_peer_context(self.standings)

    def snapshot(self, row: DeliveryRow) -> tuple[dict[str, object], dict[str, object]]:
        source = row.source
        if isinstance(source, _SavedCard):
            result = EventResult.objects.get(pk=source.pk)
            try:
                snapshot = cast("dict[str, object]", result.scorecard)
                _, context = read_frozen_scorecard(
                    snapshot, result.version, result.team_number, row.school_name, result.rank, result.total_score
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


type _AddressOwners = dict[str, set[tuple[str, int]]]


def _address_owners(contacts: Iterable[tuple[int, dict[str, str]]]) -> _AddressOwners:
    owners: _AddressOwners = defaultdict(set)
    for school_id, addresses in contacts:
        for key in addresses:
            owners[key.casefold()].add((key, school_id))
    return owners


def _address_conflicts(address_key: str, school_id: int, owners: _AddressOwners) -> bool:
    matches = owners.get(address_key.casefold())
    if not matches:
        return False
    # SMTP preserves local-part case, but the receiving system can treat case variants as aliases.
    # Exact sharing is allowed only when this school also lists the destination.
    listed_here = (address_key, school_id) in matches
    return any(owner != school_id and (key != address_key or not listed_here) for key, owner in matches)


@dataclass
class _Contacts:
    by_team: dict[int, tuple[int, dict[str, str]]]
    owners: _AddressOwners

    @classmethod
    def read(cls) -> _Contacts:
        by_team = dict(_school_contacts())
        return cls(by_team, _address_owners(by_team.values()))


def _current_addresses(defaults: dict[str, str], stored: Iterable[ScorecardRecipient]) -> dict[str, str]:
    addresses = defaults.copy()
    for recipient in stored:
        if not recipient.enabled:
            addresses.pop(recipient.address_key, None)
        elif not recipient.bulk_eligible:
            addresses[recipient.address_key] = recipient.address
    return addresses


def current_delivery_address_keys(deliveries: Iterable[ScorecardDelivery]) -> Iterator[tuple[int, str]]:
    """Effective address keys for coverage of an open event, including unattempted defaults."""
    by_team = dict(_school_contacts())
    for delivery in deliveries:
        school_id, defaults = by_team.get(delivery.team_id, (None, {}))
        for key in _current_addresses(defaults if school_id == delivery.school_id else {}, delivery.recipients.all()):
            yield delivery.pk, key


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
    owners: _AddressOwners,
) -> list[RecipientRow]:
    recipients: list[tuple[int | None, str, str, bool, bool, list[ScorecardAttempt]]] = []
    latest_by_address: dict[str, ScorecardAttempt] = {}
    earlier_addresses: set[str] = set()
    unresolved_addresses = set()
    has_capture = delivery is not None and delivery.payload_id is not None
    stored = cast("_RecipientsWithEvidence", delivery.recipients.all()) if delivery else ()
    addresses = _current_addresses(defaults, stored) if live else {}
    for recipient in stored:
        key = recipient.address_key
        current = addresses.pop(key, None) if recipient.enabled else None
        enabled = recipient.enabled and (not live or current is not None)
        attempts = list(recipient.attempts.all())
        if recipient.has_earlier_receipt:
            # Editing or re-adding a mailbox creates a new recipient, but does not erase its history.
            earlier_addresses.add(scorecard_address_key(recipient.address))
        if not attempts and not recipient.has_earlier_receipt and recipient.enabled and not enabled:
            continue
        for attempt in attempts:
            attempt_key = scorecard_address_key(attempt.address)
            if attempt.status == Status.UNKNOWN and not attempt.reconciliation:
                unresolved_addresses.add(attempt_key)
            previous = latest_by_address.get(attempt_key)
            if previous is None or attempt.pk > previous.pk:
                latest_by_address[attempt_key] = attempt
        recipients.append((recipient.pk, current or recipient.address, key, enabled, recipient.bulk_eligible, attempts))
    recipients.extend((None, address, key, True, True, []) for key, address in addresses.items())

    rows = []
    for pk, address, key, enabled, bulk_eligible, attempts in recipients:
        wire_key = scorecard_address_key(address)
        latest = latest_by_address.get(wire_key)
        # Settle the actual attempt even if an older ledger has multiple spellings for this mailbox.
        own_latest = attempts[0] if attempts else None
        if own_latest and (
            own_latest.status == Status.PAUSED
            or (own_latest.status == Status.UNKNOWN and not own_latest.reconciliation)
        ):
            latest = own_latest
        legacy_delivered = wire_key in earlier_addresses
        legacy_untracked = legacy and not legacy_delivered and latest is None
        conflict = _address_conflicts(key, school_id, owners)
        ready = enabled and sendable and not conflict and wire_key not in unresolved_addresses
        can_cancel = bool(paused and own_latest and own_latest.status == Status.PAUSED)
        rows.append(
            RecipientRow(
                pk,
                address,
                key,
                enabled,
                bulk_eligible,
                attempts,
                latest,
                legacy_untracked,
                legacy_delivered,
                can_send=ready and not (legacy_untracked or legacy_delivered) and latest is None,
                can_resend=ready and (latest is not None or (legacy_untracked and has_capture)),
                can_reconcile=bool(
                    own_latest and own_latest.status == Status.UNKNOWN and not own_latest.reconciliation
                ),
                can_send_current=ready and (has_capture or legacy_untracked or legacy_delivered),
                can_cancel=can_cancel,
                address_conflict=live and (enabled or bool(attempts)) and conflict,
                resume_conflict=(
                    can_cancel
                    and own_latest is not None
                    and _address_conflicts(scorecard_address_key(own_latest.address), school_id, owners)
                ),
            )
        )
    return rows


def _delivery_row(  # noqa: PLR0913
    event: Event,
    dispatch: ScorecardDispatch | None,
    assignment: EventTeamAssignment | None,
    delivery: ScorecardDelivery | None,
    contacts: _Contacts,
    scores: _EventScores | None,
    *,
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
    ranked = isinstance(source, (Standing, _SavedCard)) and source.rank is not None
    source_error = source if isinstance(source, str) else ""
    new_delivery_blocker = ""
    if not available:
        new_delivery_blocker = "This school is unavailable for new delivery."
    elif source_error:
        new_delivery_blocker = source_error
    elif not ranked:
        new_delivery_blocker = "New deliveries can be queued only for ranked teams. This team is not ranked."
    working = team_number in busy_teams
    paused = bool(dispatch and dispatch.paused_at)
    sendable = not new_delivery_blocker and not working and not paused and settings.SCORECARD_DELIVERY_ENABLED
    recipients = _recipient_rows(
        delivery,
        defaults,
        school_id=school_id,
        live=assignment is not None,
        legacy=legacy,
        sendable=sendable,
        paused=paused,
        owners=contacts.owners,
    )
    identity = [event.pk, event.is_active, subject, team_id, team_number, school_id, school_name, available]
    edit_token = _token([identity, [(r.id, r.address, r.enabled) for r in recipients]])
    bulk_address_keys = frozenset(
        r.address_key
        for r in recipients
        if sendable
        and r.enabled
        and r.bulk_eligible
        and not r.address_conflict
        and not r.legacy_delivered
        and r.latest is None
    )
    token = _token(
        [
            edit_token,
            event.roster_state,
            legacy,
            settings.SCORECARD_DELIVERY_ENABLED,
            delivery.payload_id if delivery else None,
            dispatch.revision if dispatch else 0,
            working,
            ranked,
            source.pk if isinstance(source, _SavedCard) else None,
            _LEGACY_ROSTER_FINGERPRINT_INPUT if assignment and scores and scores.current_card_notice else source_error,
            sorted(bulk_address_keys),
            [
                (
                    r.address_conflict,
                    r.legacy_delivered,
                    (r.latest.pk, r.latest.status, r.latest.reconciliation) if r.latest else None,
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
        token,
        edit_token,
        new_delivery_blocker,
        available,
        working,
        (team_number, school_id) in processing_deliveries,
        bulk_address_keys,
        source,
    )


def _overview(
    event: Event,
    dispatch: ScorecardDispatch | None,
    deliveries: dict[tuple[int, int], ScorecardDelivery],
    scores: _EventScores | None,
    contacts: _Contacts,
) -> DispatchOverview:
    from registration.stage import ScorecardsEmailed

    legacy = bool((dispatch and dispatch.legacy) or ScorecardsEmailed.sends(event).exists())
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
    if scores is not None:
        assignments = event.team_assignments.select_related("school", "team").order_by("team__team_number")
        rows = [
            _delivery_row(
                event,
                dispatch,
                assignment,
                deliveries.pop((assignment.team.team_number, assignment.school_id), None),
                contacts,
                scores,
                busy_teams=busy_teams,
                processing_deliveries=processing_deliveries,
                legacy=legacy,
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
            contacts,
            scores,
            busy_teams=busy_teams,
            processing_deliveries=processing_deliveries,
            legacy=legacy,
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
        processing=bool(processing_deliveries),
        can_resume=settings.SCORECARD_DELIVERY_ENABLED and paused and not sending and not resume_conflict,
        resume_conflict=resume_conflict,
        historical_rows=historical_rows,
        current_card_notice=scores.current_card_notice if scores is not None else "",
    )


def dispatch_overview(event_id: int | None = None) -> DispatchOverview:
    """Current event or persisted history; a GET never materializes contacts or creates a dispatch."""
    event = Event.objects.open() if event_id is None else Event.objects.filter(pk=event_id).first()
    if event is None:
        return DispatchOverview(None, None, [], "", settings.SCORECARD_DELIVERY_ENABLED)
    # Read the pause and its attempts under the worker's lock, then release it before computing standings.
    with transaction.atomic():
        dispatch = ScorecardDispatch.objects.select_for_update().filter(event=event).first()
        deliveries = _ledger(dispatch)
    contacts = _Contacts.read() if event.is_active or (dispatch and dispatch.paused_at) else _Contacts({}, {})
    return _overview(event, dispatch, deliveries, _EventScores.read(event) if event.is_active else None, contacts)


@contextmanager
def _capture_transaction() -> Iterator[None]:
    """Hold the roster lock and read standings and card details from one PostgreSQL snapshot."""
    try:
        # Wait for roster writers BEFORE the first statement establishes the snapshot.
        with school_list_held(), transaction.atomic(durable=True):
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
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
        return ScorecardDelivery.objects.get(pk=row.delivery.pk)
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
    recipients: list[RecipientRow],
    actor: str,
) -> None:
    task = _task_for(delivery)
    ScorecardAttempt.objects.bulk_create(
        ScorecardAttempt(
            recipient_id=recipient.id
            if recipient.id is not None
            else delivery.recipients.create(address=recipient.address, address_key=recipient.address_key).pk,
            task=task,
            payload=payload,
            address=recipient.address,
            requested_by=actor,
        )
        for recipient in recipients
    )


def _require_delivery_enabled() -> None:
    if not settings.SCORECARD_DELIVERY_ENABLED:
        raise DispatchConflictError(_DISABLED)


def address_conflicts_with_other_schools(address: str, school_id: int) -> bool:
    """Check the SMTP destination against other schools' contacts under the school-list lock."""
    owners = _address_owners(contacts for _, contacts in _school_contacts())
    return _address_conflicts(scorecard_address_key(address), school_id, owners)


def _reject_conflicting_address(address_key: str, school_id: int, owners: _AddressOwners) -> None:
    if _address_conflicts(address_key, school_id, owners):
        raise DispatchConflictError("This address conflicts with another school's contact. Correct it before sending.")


@_capture_transaction()
def queue_unsent(  # noqa: PLR0913
    *,
    event_id: int,
    roster_token: str,
    actor: str,
    custom_message: str = "",
    team_school: tuple[int, int] | None = None,
    confirm_legacy: bool = False,
) -> int:
    """Queue new default addresses, requiring explicit opt-in for untracked legacy deliveries."""
    validate_jsonb_storable(custom_message)
    event, dispatch = _locked_dispatch(event_id)
    _require_delivery_enabled()
    scores = _EventScores.read(event)
    overview = _overview(event, dispatch, _ledger(dispatch), scores, _Contacts.read())
    if not constant_time_compare(roster_token, overview.roster_token):
        raise DispatchConflictError(_REFRESH)
    rows = overview.rows
    if team_school is not None:
        rows = [row for row in rows if (row.team_number, row.school_id) == team_school]
        if not rows:
            raise DispatchConflictError(_REFRESH)
    if dispatch.paused_at:
        raise DispatchConflictError("Scorecard mail is paused. Fix the mail configuration and resume before sending.")
    if overview.legacy and not confirm_legacy:
        return 0
    queued = 0
    for row in rows:
        if not row.bulk_address_keys:
            continue
        delivery = _current_delivery(dispatch, row)
        recipients = [r for r in row.recipients if r.enabled and r.address_key in row.bulk_address_keys]
        payload = delivery.payload or _capture(event, delivery, scores, row, custom_message)
        _enqueue(delivery, payload, recipients, actor)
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
    contacts = _Contacts.read()
    overview = _overview(event, dispatch, _ledger(dispatch), scores, contacts)
    rows = (*overview.rows, *overview.historical_rows) if settling else overview.rows
    row = next((row for row in rows if row.team_number == team_number and row.school_id == school_id), None)
    if row is None or not constant_time_compare(token, row.edit_token if editing else row.token):
        raise DispatchConflictError(_REFRESH)
    if action == "add":
        if not row.can_edit:
            raise DispatchConflictError("This team's school or deliveries are not ready for an address change.")
        _replace_recipient(dispatch, row, None, address, contacts.owners)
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
        _replace_recipient(dispatch, row, recipient, address if action == "edit" else None, contacts.owners)
        return

    if (latest.pk if latest else None) != attempt_id:
        raise DispatchConflictError(_REFRESH)
    _require_delivery_enabled()
    if latest and latest.status == Status.UNKNOWN and not latest.reconciliation:
        raise DispatchConflictError("Reconcile the previous unknown submission before sending to this address again.")
    _reject_conflicting_address(recipient.address_key, row.school_id, contacts.owners)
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
    delivery = _current_delivery(dispatch, row)
    if action == "resend":
        payload = latest.payload if latest is not None else cast(ScorecardPayload, delivery.payload)
    elif action == "send_current" or delivery.payload is None:
        validate_jsonb_storable(custom_message)
        payload = _capture(event, delivery, cast(_EventScores, scores), row, custom_message)
    else:
        payload = delivery.payload
    _enqueue(delivery, payload, [recipient], actor)


def _replace_recipient(
    dispatch: ScorecardDispatch,
    row: DeliveryRow,
    recipient: RecipientRow | None,
    address: str | None,
    owners: _AddressOwners,
) -> None:
    if address is not None:
        address = address.strip()
        key = scorecard_wire_address(address)
        if recipient and recipient.address == address:
            return
        _reject_conflicting_address(key, row.school_id, owners)
        if any(r.enabled and r is not recipient and r.address_key == key for r in row.recipients):
            raise ValidationError("That address is already on this scorecard.")
    delivery = _current_delivery(dispatch, row)
    if recipient is not None:
        if recipient.id is not None:
            delivery.recipients.filter(pk=recipient.id).update(enabled=False)
        else:
            delivery.recipients.create(address=recipient.address, address_key=recipient.address_key, enabled=False)
    if address is not None:
        delivery.recipients.filter(address_key=key, enabled=True).update(enabled=False)
        ScorecardRecipient.objects.create(delivery=delivery, address=address, address_key=key, bulk_eligible=False)


@transaction.atomic
def resume_dispatch(*, event_id: int, revision: int) -> int:
    """Requeue paused attempts the relay did not accept; never replay an unknown submission."""
    school_list_lock()
    _, dispatch = _locked_dispatch(event_id, settling=True)
    _require_delivery_enabled()
    attempts = ScorecardAttempt.objects.filter(recipient__delivery__dispatch=dispatch)
    if dispatch.paused_at is None or dispatch.revision != revision:
        raise DispatchConflictError(_REFRESH)
    if attempts.filter(status=Status.SENDING).exists():
        raise DispatchConflictError("Wait for the in-progress submissions to settle before resuming mail.")
    paused = attempts.filter(status=Status.PAUSED)
    owners = _address_owners(contacts for _, contacts in _school_contacts())
    if any(
        _address_conflicts(scorecard_address_key(address), school_id, owners)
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
