from collections.abc import Set
from dataclasses import dataclass, field

from django.db.models import Prefetch, prefetch_related_objects
from registration.models import Event

from .calculator import get_leaderboard
from .dispatch import current_delivery_history, legacy_delivered_recipients, recipients_with_receipts
from .models import ScorecardAttempt, ScorecardDelivery


@dataclass
class DispatchCoverage:
    # Earlier receipts establish delivery, not which version of the card was sent.
    earlier_delivered: int = 0
    accepted: dict[int, set[str]] = field(default_factory=dict)
    outstanding: int = 0
    without_address: int = 0
    untracked: int = 0

    @property
    def complete(self) -> bool:
        return bool(self.accepted or self.earlier_delivered) and not (
            self.outstanding or self.without_address or self.untracked
        )


def dispatch_coverage(event: Event, *, ranked: Set[tuple[int | None, int]] | None = None) -> DispatchCoverage | None:
    """Review delivery coverage for the open event's ranked schools and current contacts."""
    attempts = ScorecardAttempt.objects.filter(recipient__delivery__dispatch__event=event)
    if not attempts.exists() and not legacy_delivered_recipients().filter(delivery__dispatch__event=event).exists():
        return None  # A legacy bulk receipt has no per-address history.
    if ranked is None:
        if event.results.exists():
            ranked = set(event.results.exclude(rank=None).values_list("school_id", "team_number"))
        else:
            schools = dict(event.team_assignments.values_list("team_id", "school_id"))
            ranked = {(schools.get(s.team.pk), s.team.team_number) for s in get_leaderboard()}
    cards = [
        card
        for card in ScorecardDelivery.objects.filter(dispatch__event=event).only("school_id", "team_id", "team_number")
        if (card.school_id, card.team_number) in ranked
    ]
    coverage = DispatchCoverage(untracked=len(ranked) - len(cards))
    recipients = recipients_with_receipts().prefetch_related(
        Prefetch(
            "attempts",
            queryset=attempts.select_related("payload").only(
                "recipient_id", "address", "status", "reconciliation", "payload__fingerprint"
            ),
        )
    )
    prefetch_related_objects(cards, Prefetch("recipients", queryset=recipients))
    for school_id, destinations in current_delivery_history(cards):
        if not destinations:
            coverage.without_address += 1
        for history in destinations:
            if history is None:
                coverage.outstanding += 1
                continue
            latest = history.latest
            if latest is None:
                coverage.earlier_delivered += 1
                continue
            if history.accepted is None:
                coverage.outstanding += 1
                continue
            delivered = history.accepted.payload.fingerprint
            coverage.accepted.setdefault(school_id, set()).add(delivered)
            status = latest.reconciliation or latest.status
            # A refused resend does not take back an earlier acceptance of the same content.
            covered = status == ScorecardAttempt.Status.ACCEPTED or (
                status in {ScorecardAttempt.Status.FAILED, ScorecardAttempt.Status.CANCELED}
                and latest.payload.fingerprint == delivered
            )
            if history.unresolved or not covered:
                coverage.outstanding += 1
    return coverage
