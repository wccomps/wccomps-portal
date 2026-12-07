"""Gold's event-bound scorecard delivery ledger and enqueue operations."""

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, cast

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Prefetch, QuerySet
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from registration.locks import school_list_lock
from registration.models import Event, EventResult, EventTeamAssignment

from core.models import QueuedTask
from core.queued_tasks import SendScorecardTeam
from core.validators import validate_jsonb_storable
from team.models import SchoolInfo

from .calculator import Standing, compute_standings
from .models import ScorecardAttempt, ScorecardDelivery, ScorecardDispatch, ScorecardPayload, ScorecardRecipient
from .scorecard import ScorecardPeerContext, build_peer_context, build_scorecard_context
from .snapshot import context_from_snapshot, read_frozen_scorecard, serialize_scorecard

if TYPE_CHECKING:
    from registration.stage import ScorecardsEmailed


Status = ScorecardAttempt.Status
Reconciliation = ScorecardAttempt.Reconciliation
IN_FLIGHT = (Status.QUEUED, Status.SENDING, Status.PAUSED)
_REFRESH = "This event or its deliveries changed. Reload the page and try again."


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


@dataclass(frozen=True)
class DeliveryRow:
    team_number: int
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
    can_bulk_send: bool
    can_bulk_send_legacy: bool


@dataclass(frozen=True)
class DispatchOverview:
    event: Event | None
    dispatch: ScorecardDispatch | None
    rows: list[DeliveryRow]
    roster_token: str
    legacy_receipt: ScorecardsEmailed | None
    legacy: bool = False
    working: bool = False
    live: bool = False
    can_resume: bool = False
    historical_rows: tuple[DeliveryRow, ...] = ()


@dataclass
class _EventScores:
    ranks: dict[int, int | None]
    standings: list[Standing]
    live: dict[int, Standing]

    @classmethod
    def read(cls, event: Event) -> _EventScores:
        if event.is_finalized:
            return cls(dict(event.results.values_list("school_id", "rank")), [], {})
        standings = compute_standings()
        live = {score.team.pk: score for score in standings}
        return cls({team: score.rank for team, score in live.items()}, standings, live)

    @cached_property
    def peer_context(self) -> ScorecardPeerContext:
        return build_peer_context(self.standings)

    def snapshot(self, event: Event, delivery: ScorecardDelivery) -> dict[str, object]:
        if event.is_finalized:
            result = EventResult.objects.filter(event=event, school_id=delivery.school_id).first()
            if result is None or result.team_number != delivery.team_number:
                raise DispatchConflictError("This school has no saved scorecard for this team number.")
            try:
                read_frozen_scorecard(
                    result.scorecard,
                    result.version,
                    result.team_number,
                    delivery.school_name,
                    result.rank,
                    result.total_score,
                )
            except ValueError as exc:
                raise DispatchConflictError(str(exc)) from exc
            return cast("dict[str, object]", result.scorecard)
        return serialize_scorecard(
            build_scorecard_context(self.live[delivery.team_id], self.standings, peer_context=self.peer_context)
        )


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
    delivery: ScorecardDelivery | None, defaults: list[str], *, legacy: bool, sendable: bool, reconcile: bool
) -> list[RecipientRow]:
    recipients: list[tuple[int | None, str, bool, bool, list[ScorecardAttempt]]] = []
    latest_by_address: dict[str, ScorecardAttempt] = {}
    risky_addresses = set()
    unresolved_addresses = set()
    if delivery:
        for recipient in delivery.recipients.all():
            attempts = list(recipient.attempts.all())
            for attempt in attempts:
                if attempt.status == Status.ACCEPTED or attempt.reconciliation == Reconciliation.ACCEPTED:
                    risky_addresses.add(attempt.address_key)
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
        # Reconciliation is attached to the actual historical recipient, even if that address was disabled later.
        unknown = latest is not None and latest.status == Status.UNKNOWN and not latest.reconciliation
        failed = latest is not None and (
            latest.status == Status.FAILED or latest.reconciliation == Reconciliation.FAILED
        )
        legacy_untracked = legacy and latest is None
        needs_confirmation = legacy or key in risky_addresses
        ready = enabled and sendable and key not in unresolved_addresses
        rows.append(
            RecipientRow(
                pk,
                address,
                enabled,
                bulk_eligible,
                attempts,
                latest,
                legacy_untracked,
                can_send=ready and not needs_confirmation and (latest is None or failed),
                can_resend=ready and needs_confirmation,
                can_reconcile=reconcile and unknown and latest is not None and latest.recipient_id == pk,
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
) -> DeliveryRow:
    if assignment is None:
        delivery = cast(ScorecardDelivery, delivery)
        team_number, school_id, school_name = delivery.team_number, delivery.school_id, delivery.school_name
        assignment_id = delivery.assignment_id
        available = ranked = False
    else:
        scores = cast(_EventScores, scores)
        team_number, school_id, school_name = assignment.team.team_number, assignment.school_id, assignment.school.name
        assignment_id = assignment.pk
        score_key = school_id if event.is_finalized else assignment.team_id
        available = (
            assignment.team.is_active and score_key in scores.ranks and (info is None or info.school_id == school_id)
        )
        if delivery and delivery.team_number != team_number:
            available = False
        ranked = scores.ranks.get(score_key) is not None
    paused = bool(dispatch and dispatch.paused_at)
    sendable = available and not working and not paused
    recipients = _recipient_rows(
        delivery,
        _default_addresses(info, school_id),
        legacy=legacy,
        sendable=sendable,
        reconcile=assignment is not None,
    )
    identity = [event.pk, assignment_id, team_number, school_id, available]
    edit_token = _token([identity, [(r.id, r.address, r.enabled) for r in recipients]])
    token = _token(
        [
            edit_token,
            legacy,
            dispatch.revision if dispatch else 0,
            working,
            ranked,
            [(r.latest.pk, r.latest.status, r.latest.reconciliation) if r.latest else None for r in recipients],
        ]
    )
    unsent = [r for r in recipients if r.enabled and r.bulk_eligible and r.latest is None]
    return DeliveryRow(
        team_number,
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
        can_bulk_send=ranked and sendable and any(not r.legacy_untracked for r in unsent),
        can_bulk_send_legacy=ranked and sendable and any(r.legacy_untracked for r in unsent),
    )


def _overview(event: Event, dispatch: ScorecardDispatch | None, scores: _EventScores | None) -> DispatchOverview:
    from registration.stage import ScorecardsEmailed

    legacy_receipt = ScorecardsEmailed.latest(event)
    legacy = bool((dispatch and dispatch.legacy) or legacy_receipt)
    deliveries = {(card.team_id, card.school_id): card for card in _ledger(dispatch)}
    statuses = [
        (card.team_id, attempt.status)
        for card in deliveries.values()
        for recipient in card.recipients.all()
        for attempt in recipient.attempts.all()
        if attempt.status in IN_FLIGHT
    ]
    busy_teams = {team for team, _ in statuses}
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
                deliveries.pop((assignment.team_id, assignment.school_id), None),
                info_by_team.get(assignment.team_id),
                scores,
                working=assignment.team_id in busy_teams,
                legacy=legacy,
            )
            for assignment in assignments
        ]
    else:
        rows = []
    historical_rows = tuple(
        _delivery_row(event, dispatch, None, card, None, scores, working=card.team_id in busy_teams, legacy=legacy)
        for card in sorted(deliveries.values(), key=lambda card: (card.team_number, card.pk))
    )
    if scores is None:
        rows = list(historical_rows)
        historical_rows = ()
    roster_token = _token([event.pk, [(row.team_number, row.token) for row in rows]]) if scores else ""
    return DispatchOverview(
        event,
        dispatch,
        rows,
        roster_token,
        legacy_receipt,
        live=scores is not None,
        legacy=legacy,
        working=bool(statuses),
        can_resume=(
            scores is not None
            and bool(dispatch and dispatch.paused_at)
            and all(status != Status.SENDING for _, status in statuses)
        ),
        historical_rows=historical_rows,
    )


def dispatch_overview(event_id: int | None = None) -> DispatchOverview:
    """Current event or persisted history; a GET never materializes contacts or creates a dispatch."""
    event = Event.objects.open() if event_id is None else Event.objects.filter(pk=event_id).first()
    if event is None:
        return DispatchOverview(None, None, [], "", None)
    dispatch = ScorecardDispatch.objects.filter(event=event).first()
    return _overview(event, dispatch, _EventScores.read(event) if event.is_active else None)


def _locked_dispatch(event_id: int) -> tuple[Event, ScorecardDispatch]:
    # Roster/event writers use this lock. Mail worker transitions serialize on the dispatch row below.
    school_list_lock()
    event = Event.objects.open()
    if event is None or event.pk != event_id:
        raise DispatchConflictError(_REFRESH)
    dispatch, _ = ScorecardDispatch.objects.select_for_update().get_or_create(event=event)
    return event, dispatch


def _current_delivery(dispatch: ScorecardDispatch, row: DeliveryRow) -> ScorecardDelivery:
    if row.delivery is not None:
        return ScorecardDelivery.objects.select_for_update().get(pk=row.delivery.pk)
    if row.assignment_id is None:
        raise DispatchConflictError("A new scorecard delivery needs a current school assignment.")
    assignment = EventTeamAssignment.objects.get(pk=row.assignment_id)
    delivery = ScorecardDelivery.objects.create(
        dispatch=dispatch,
        team_id=assignment.team_id,
        team_number=row.team_number,
        school_id=row.school_id,
        school_name=row.school_name,
        assignment_id=assignment.pk,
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
    custom_message: str,
) -> ScorecardPayload:
    snapshot = scores.snapshot(event, delivery)
    pdf_context = context_from_snapshot(snapshot)
    score = cast("dict[str, object]", pdf_context["score"])
    stats = cast("dict[str, object]", pdf_context["stats"])
    org = {"ORG_SHORT_NAME": settings.ORG_SHORT_NAME}
    context = {
        **score,
        **org,
        "school_name": delivery.school_name,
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
        "scoring/scorecard_print.html", {**pdf_context, **org, "delivery_school": delivery.school_name}
    )
    return ScorecardPayload.objects.create(
        delivery=delivery,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        pdf_html=pdf_html,
        from_email=settings.DEFAULT_FROM_EMAIL,
        fingerprint=card_fingerprint(delivery.team_number, snapshot),
    )


def _task_for(delivery: ScorecardDelivery) -> QueuedTask:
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
    delivery.payload = payload
    delivery.save(update_fields=["task", "payload"])


def _record_reviewed_assignments(dispatch: ScorecardDispatch, overview: DispatchOverview) -> None:
    cohort = [row.assignment_id for row in overview.rows if row.ranked and row.assignment_id is not None]
    if dispatch.reviewed_assignments != cohort:
        dispatch.reviewed_assignments = cohort
        dispatch.save(update_fields=["reviewed_assignments"])


def _address_owners() -> dict[str, set[int]]:
    owners: dict[str, set[int]] = defaultdict(set)
    for school, primary, secondary in SchoolInfo.objects.values_list("school_id", "contact_email", "secondary_email"):
        for address in (primary, secondary):
            if address:
                owners[_address_key(address)].add(school)
    return owners


def _reject_other_school(addresses: set[str], school_id: int, owners: dict[str, set[int]]) -> None:
    # A Gold override can name a new address, but cannot redirect a school to another school on this list.
    if any(address in owners and school_id not in owners[address] for address in addresses):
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
    """Queue at most one job per team; a bulk send never repeats or picks up a manually changed address."""
    validate_jsonb_storable(custom_message)
    event, dispatch = _locked_dispatch(event_id)
    scores = _EventScores.read(event)
    overview = _overview(event, dispatch, scores)
    if not constant_time_compare(roster_token, overview.roster_token):
        raise DispatchConflictError(_REFRESH)
    if dispatch.paused_at:
        raise DispatchConflictError("Scorecard mail is paused. Fix the mail configuration and resume before sending.")
    queued = 0
    owners = _address_owners()
    for row in overview.rows:
        if team_number is not None and row.team_number != team_number:
            continue
        if not (row.can_bulk_send or (confirm_legacy and row.can_bulk_send_legacy)):
            continue
        addresses = {
            _address_key(r.address)
            for r in row.recipients
            if r.enabled and r.bulk_eligible and r.latest is None and (confirm_legacy or not r.legacy_untracked)
        }
        _reject_other_school(addresses, row.school_id, owners)
        delivery = _current_delivery(dispatch, row)
        recipients = list(delivery.recipients.filter(enabled=True, address_key__in=addresses))
        payload = delivery.payload or _capture(event, delivery, scores, custom_message)
        _enqueue(delivery, payload, recipients, actor)
        queued += 1
    if queued:
        _record_reviewed_assignments(dispatch, overview)
    return queued


@transaction.atomic
def delivery_action(  # noqa: PLR0913
    *,
    event_id: int,
    team_number: int,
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
    """Mutate only the address or attempt that the current event's Gold page showed."""
    validate_jsonb_storable(custom_message)
    event, dispatch = _locked_dispatch(event_id)
    scores = _EventScores.read(event)
    overview = _overview(event, dispatch, scores)
    row = next((row for row in overview.rows if row.team_number == team_number), None)
    editing = action in {"add", "edit", "remove"}
    if row is None or not constant_time_compare(token, row.edit_token if editing else row.token):
        raise DispatchConflictError(_REFRESH)
    if action not in {"add", "edit", "remove", "send", "resend", "reconcile_accepted", "reconcile_failed"}:
        raise DispatchConflictError("Unknown scorecard delivery action.")
    if action == "add":
        if not row.available or row.working:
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
    if action in {"reconcile_accepted", "reconcile_failed"}:
        if not (confirm and recipient.can_reconcile and latest and latest.pk == attempt_id):
            raise DispatchConflictError("Confirm the current unknown attempt before reconciling it.")
        latest.reconciliation = Reconciliation.ACCEPTED if action == "reconcile_accepted" else Reconciliation.FAILED
        latest.reconciled_by = actor
        latest.reconciled_at = timezone.now()
        latest.save(update_fields=["reconciliation", "reconciled_by", "reconciled_at"])
        return
    if editing:
        if not row.available or row.working or not recipient.enabled:
            raise DispatchConflictError(
                "This address cannot be edited while a delivery is pending or the school is unavailable."
            )
        _replace_recipient(dispatch, row, recipient, address if action == "edit" else None)
        return

    if (latest.pk if latest else None) != attempt_id:
        raise DispatchConflictError(_REFRESH)
    if latest and latest.status == Status.UNKNOWN and not latest.reconciliation:
        raise DispatchConflictError("Reconcile the previous unknown submission before sending to this address again.")
    if action == "resend":
        if not (confirm and recipient.can_resend):
            raise DispatchConflictError(
                "Confirm a resend to this address; the previous message may already have been accepted."
            )
    elif not recipient.can_send:
        raise DispatchConflictError("This address is not ready to send. Review its delivery status first.")
    _reject_other_school({_address_key(recipient.address)}, row.school_id, _address_owners())
    delivery = _current_delivery(dispatch, row)
    target = delivery.recipients.get(enabled=True, address_key=_address_key(recipient.address))
    # Correcting an address or retrying an old attempt must not silently substitute new scores or an advisory.
    payload = (latest.payload if latest else delivery.payload) or _capture(event, delivery, scores, custom_message)
    _enqueue(delivery, payload, [target], actor)
    _record_reviewed_assignments(dispatch, overview)


def _replace_recipient(
    dispatch: ScorecardDispatch,
    row: DeliveryRow,
    recipient: RecipientRow | None,
    address: str | None,
) -> None:
    delivery = _current_delivery(dispatch, row)
    if address is not None:
        address = _clean_address(address)
        key = _address_key(address)
        _reject_other_school({key}, row.school_id, _address_owners())
        if recipient and recipient.address == address:
            return
        if any(r.enabled and r is not recipient and _address_key(r.address) == key for r in row.recipients):
            raise ValidationError("That address is already on this scorecard.")
    if recipient is not None:
        delivery.recipients.filter(enabled=True, address_key=_address_key(recipient.address)).update(enabled=False)
    if address is not None:
        ScorecardRecipient.objects.create(delivery=delivery, address=address, address_key=key, bulk_eligible=False)


@transaction.atomic
def resume_dispatch(*, event_id: int, revision: int) -> int:
    """Requeue only the definitely unsubmitted work held by this pause; never replay an unknown submission."""
    _, dispatch = _locked_dispatch(event_id)
    attempts = ScorecardAttempt.objects.filter(recipient__delivery__dispatch=dispatch)
    if dispatch.paused_at is None or dispatch.revision != revision:
        raise DispatchConflictError(_REFRESH)
    if attempts.filter(status=Status.SENDING).exists():
        raise DispatchConflictError("Wait for the in-progress submissions to settle before resuming mail.")
    paused = attempts.filter(status=Status.PAUSED)
    deliveries = list(
        ScorecardDelivery.objects.select_for_update().filter(
            dispatch=dispatch, pk__in=paused.order_by().values_list("recipient__delivery_id", flat=True)
        )
    )
    for delivery in deliveries:
        task = _task_for(delivery)
        paused.filter(recipient__delivery=delivery).update(task=task, status=Status.QUEUED)
        delivery.task = task
        delivery.save(update_fields=["task"])
    dispatch.paused_at = None
    dispatch.revision += 1
    dispatch.save(update_fields=["paused_at", "revision"])
    return len(deliveries)
