"""Close Out reads delivery records, not the lifetime of the request that queued them."""

from dataclasses import dataclass, field

from django.db.models import Exists, OuterRef, Q
from registration.models import Event, EventTeamAssignment

from .models import ScorecardAttempt, ScorecardDelivery, ScorecardDispatch, ScorecardRecipient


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


def dispatch_coverage(event: Event) -> DispatchCoverage | None:
    dispatch = ScorecardDispatch.objects.only("pk", "reviewed_assignments").filter(event=event).first()
    if dispatch is None or not dispatch.reviewed_assignments:
        return None  # No submitted cohort: earlier releases recorded bulk summaries only.
    reviewed = set(dispatch.reviewed_assignments)
    assignment = EventTeamAssignment.objects.filter(
        pk=OuterRef("assignment_id"), event=event, school_id=OuterRef("school_id"), team_id=OuterRef("team_id")
    )
    cards = list(
        ScorecardDelivery.objects.filter(Exists(assignment), dispatch=dispatch, assignment_id__in=reviewed).values_list(
            "pk", "school_id", "assignment_id"
        )
    )
    deliveries = {pk: school for pk, school, _ in cards}
    attempts = ScorecardAttempt.objects.filter(recipient__delivery_id__in=deliveries)
    per_address = ("recipient__delivery_id", "address_key")
    last = attempts.order_by(*per_address, "-pk").distinct(*per_address)
    latest = {
        (delivery, address): (resolution or status, fingerprint)
        for delivery, address, status, resolution, fingerprint in last.values_list(
            *per_address, "status", "reconciliation", "payload__fingerprint"
        )
    }
    # A refused resend does not take back an earlier acceptance of the same content.
    accepted = {
        (delivery, address): fingerprint
        for delivery, address, fingerprint in last.filter(
            Q(status=ScorecardAttempt.Status.ACCEPTED) | Q(reconciliation=ScorecardAttempt.Reconciliation.ACCEPTED)
        ).values_list(*per_address, "payload__fingerprint")
    }
    coverage = DispatchCoverage(untracked=len(reviewed - {assignment for _, _, assignment in cards}))
    addressed = set()
    for delivery, address in ScorecardRecipient.objects.filter(delivery_id__in=deliveries, enabled=True).values_list(
        "delivery_id", "address_key"
    ):
        addressed.add(delivery)
        key = (delivery, address)
        delivered = accepted.get(key)
        if delivered is not None:
            coverage.accepted.setdefault(deliveries[delivery], set()).add(delivered)
        outcome = latest.get(key)
        if outcome is None or (
            outcome[0] != ScorecardAttempt.Status.ACCEPTED
            and not (outcome[0] == ScorecardAttempt.Status.FAILED and outcome[1] == delivered)
        ):
            coverage.outstanding += 1
    coverage.without_address = len(deliveries.keys() - addressed)
    return coverage
