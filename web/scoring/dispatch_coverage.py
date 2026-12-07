from collections.abc import Set
from dataclasses import dataclass, field

from django.db.models import Prefetch, prefetch_related_objects
from registration.models import Event

from .calculator import get_leaderboard
from .dispatch import current_delivery_address_keys, scorecard_address_key
from .models import ScorecardAttempt, ScorecardDelivery, ScorecardRecipient


@dataclass
class DispatchCoverage:
    # Accepted fingerprints by school, including every enabled address's latest confirmed version.
    accepted: dict[int, set[str]] = field(default_factory=dict)
    outstanding: int = 0
    without_address: int = 0
    untracked: int = 0

    @property
    def complete(self) -> bool:
        return bool(self.accepted) and not (self.outstanding or self.without_address or self.untracked)


def dispatch_coverage(event: Event, *, ranked: Set[tuple[int | None, int]] | None = None) -> DispatchCoverage | None:
    attempts = ScorecardAttempt.objects.filter(recipient__delivery__dispatch__event=event)
    if not attempts.exists():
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
    deliveries = {card.pk: card.school_id for card in cards}
    attempts = attempts.filter(recipient__delivery_id__in=deliveries)
    latest: dict[tuple[int, str], tuple[str, str]] = {}
    accepted: dict[tuple[int, str], str] = {}
    # Recompute address keys so older Unicode and ASCII spellings still share their delivery history.
    for delivery, address, status, resolution, fingerprint in (
        attempts.order_by("-pk")
        .values_list("recipient__delivery_id", "address", "status", "reconciliation", "payload__fingerprint")
        .iterator()
    ):
        key = (delivery, scorecard_address_key(address))
        recorded_status = resolution or status
        latest.setdefault(key, (recorded_status, fingerprint))
        # A refused resend does not take back an earlier acceptance of the same content.
        if recorded_status == ScorecardAttempt.Status.ACCEPTED:
            accepted.setdefault(key, fingerprint)
    coverage = DispatchCoverage(untracked=len(ranked) - len(deliveries))
    addressed = set()
    if event.is_active:
        prefetch_related_objects(cards, Prefetch("recipients", queryset=ScorecardRecipient.objects.order_by("pk")))
        keys = current_delivery_address_keys(cards)
    else:
        keys = iter(
            ScorecardRecipient.objects.filter(delivery_id__in=deliveries, enabled=True).values_list(
                "delivery_id", "address_key"
            )
        )
    for key in keys:
        delivery, _ = key
        addressed.add(delivery)
        delivered = accepted.get(key)
        if delivered is not None:
            coverage.accepted.setdefault(deliveries[delivery], set()).add(delivered)
        outcome = latest.get(key)
        if outcome is None or (
            outcome[0] != ScorecardAttempt.Status.ACCEPTED
            and not (
                outcome[0] in {ScorecardAttempt.Status.FAILED, ScorecardAttempt.Status.CANCELED}
                and outcome[1] == delivered
            )
        ):
            coverage.outstanding += 1
    coverage.without_address = len(deliveries.keys() - addressed)
    return coverage
