"""School identity for scorecard delivery, independent of the reusable scoring team number."""

from django.db import connection
from django.db.models import Exists, F, Q
from scoring.models import (
    IncidentReport,
    InjectScore,
    OrangeTeamScore,
    RedTeamScore,
    ScoringExclusion,
    ServiceCorrection,
    ServiceCorrectionBatch,
    ServiceDetail,
    ServiceScore,
)

from team.models import Team
from ticketing.models import Ticket

from .models import Event, EventResult, EventScoreSlot, EventTeamAssignment

LIVE_OWNERSHIP_UNPROVEN = "The ownership of this team's scores cannot be verified for this school."


def saved_scorecard(event: Event, school_id: int, team_number: int) -> EventResult | None:
    """An explicit event-school record outranks live scores. A mismatched record must not fall back to live."""
    result = event.results.filter(school_id=school_id).first()
    if result is not None:
        if result.team_number != team_number:
            raise ValueError("This school has no saved scorecard for this team number.")
        if not result.email_ownership_verified:
            raise ValueError(LIVE_OWNERSHIP_UNPROVEN)
    return result


def live_scorecard_assignments(event: Event) -> set[int]:
    """Assignment IDs eligible to generate a live scorecard; missing and legacy ownership fail closed."""
    owners = EventScoreSlot.objects.filter(
        event=event, owner__school_id=F("owner_school_id"), owner__team_id=F("team_id")
    ).values("owner_id")
    return set(event.team_assignments.filter(pk__in=owners).values_list("pk", flat=True))


def claim_live_score_slot(assignment: EventTeamAssignment, *, same_holder: bool) -> None:
    """Record the initial owner only from the roster writer, inside its school list lock and transaction."""
    slot, new = EventScoreSlot.objects.get_or_create(event_id=assignment.event_id, team_id=assignment.team_id)
    if not new or not same_holder:
        return
    if _slot_has_scoring_inputs(assignment):
        return
    slot.owner = assignment
    slot.owner_school_id = assignment.school_id
    slot.save(update_fields=["owner", "owner_school"])


def _slot_has_scoring_inputs(assignment: EventTeamAssignment) -> bool:
    # Serialize the empty-slot test with score writes, including unapproved rows that can affect the next card.
    # A plain exists() misses a source row inserted by a score transaction that hasn't committed yet. SHARE allows
    # readers but holds back new writes through roster commit. Most roster edits never need this first-use check.
    team_sources = (Ticket, IncidentReport, InjectScore, OrangeTeamScore, ServiceDetail, ServiceScore, ScoringExclusion)
    red_teams = RedTeamScore.affected_teams.through
    tables = ", ".join(
        connection.ops.quote_name(model._meta.db_table)
        for model in (*team_sources, RedTeamScore, red_teams, ServiceCorrectionBatch, ServiceCorrection)
    )
    with connection.cursor() as cursor:
        cursor.execute(f"LOCK TABLE {tables} IN SHARE MODE")
    team_id = assignment.team_id
    inputs = Q(Exists(RedTeamScore.objects.filter(affected_teams=team_id))) | Q(
        Exists(ServiceCorrection.objects.filter(batch__event_id=assignment.event_id, team_id=team_id))
    )
    for model in team_sources:
        inputs |= Q(Exists(model._default_manager.filter(team_id=team_id)))
    return Team.objects.filter(inputs, pk=team_id).exists()
