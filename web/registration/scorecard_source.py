"""School identity for scorecard delivery, independent of the reusable scoring team number."""

from django.db import connection
from django.db.models import Exists, F, Model, Q
from orange_team.models import OrangeAssignment
from scoring.models import (
    AttackType,
    IncidentReport,
    InjectScore,
    OrangeTeamScore,
    RedTeamScore,
    ScoringExclusion,
    ScoringTemplate,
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


# Orange approval updates the assignment before its score; service sync writes details before summaries.
_TEAM_SCORE_SOURCES = (
    OrangeAssignment,
    Ticket,
    IncidentReport,
    InjectScore,
    OrangeTeamScore,
    ServiceDetail,
    ServiceScore,
    ScoringExclusion,
)


def lock_scorecard_inputs(*, for_capture: bool = False) -> None:
    """Hold score inputs stable through commit, after taking the school-list lock."""
    sources: tuple[type[Model], ...] = (
        *_TEAM_SCORE_SOURCES,
        RedTeamScore,
        RedTeamScore.affected_teams.through,
        ServiceCorrectionBatch,
        ServiceCorrection,
    )
    if for_capture:
        # The first-use check only tests for scores; rendering also reads point scales and attack names.
        sources = (*sources, ScoringTemplate, AttackType)
    tables = ", ".join(connection.ops.quote_name(model._meta.db_table) for model in sources)
    with connection.cursor() as cursor:
        cursor.execute(f"LOCK TABLE {tables} IN SHARE MODE")


def _slot_has_scoring_inputs(assignment: EventTeamAssignment) -> bool:
    # A plain exists() can miss a source row inserted by an uncommitted score transaction.
    lock_scorecard_inputs()
    team_id = assignment.team_id
    inputs = Q(Exists(RedTeamScore.objects.filter(affected_teams=team_id))) | Q(
        Exists(ServiceCorrection.objects.filter(batch__event_id=assignment.event_id, team_id=team_id))
    )
    for model in _TEAM_SCORE_SOURCES:
        inputs |= Q(Exists(model._default_manager.filter(team_id=team_id)))
    return Team.objects.filter(inputs, pk=team_id).exists()
