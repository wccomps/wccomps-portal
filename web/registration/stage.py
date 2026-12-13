"""Where the event lifecycle stands: one reading the import, Close Out, Clear leftover data and the pages share."""

from dataclasses import dataclass
from enum import StrEnum
from functools import cached_property
from typing import ClassVar

from django.db import OperationalError, connection, transaction
from django.db.models import Exists, Model, OuterRef, Q, QuerySet
from orange_team.models import OrangeAssignment, OrangeAssignmentResult
from packets.models import packets_sent
from scoring.models import IncidentReport, InjectScore, OrangeTeamScore, RedTeamScore, ServiceDetail, ServiceScore

from core.competition_utils import live_competition_data_exists
from core.models import AuditLog, CompetitionConfig
from team.models import Team
from ticketing.models import Ticket

from .models import Event, EventArchive

# The audit actions Close Out Event and Clear leftover data record: no live data from before either is left
EVENT_CLOSED_OUT = "event_closed_out"
LEFTOVER_DATA_CLEARED = "leftover_data_cleared"


@dataclass(frozen=True)
class ScorecardsEmailed:
    """An Email Scorecards send as its audit entry: the open event's id (None with none open), the teams emailed and
    failed, and the standings fingerprint."""

    ACTION: ClassVar = "scorecards_emailed"

    event: int | None
    teams: int
    failed: int
    scorecards_hash: str

    @classmethod
    def sends(cls, event: Event | None) -> QuerySet[AuditLog]:
        return AuditLog.objects.filter(action=cls.ACTION, details__event=event.pk if event else None)

    @classmethod
    def latest(cls, event: Event | None) -> ScorecardsEmailed | None:
        entry = cls.sends(event).order_by("-created_at", "-pk").first()
        return None if entry is None else cls(**entry.details)


class Stage(StrEnum):
    IDLE = "idle"
    READY = "ready"
    PLAYED = "played"
    UNRECORDED = "unrecorded"
    LEFTOVERS = "leftovers"


# What each stage says about the event; {event} is the open event
STAGE_SENTENCES: dict[Stage, str] = {
    Stage.IDLE: "No event is open and there is no live data.",
    Stage.READY: "{event} is open. No team has scores yet.",
    Stage.PLAYED: "{event} is open and teams have scores.",
    Stage.UNRECORDED: "No event is open, but teams have scores that are not recorded at any event yet. "
    "Finish grading before Close Out. Scorecard delivery requires an event roster.",
    Stage.LEFTOVERS: "No event is open, but there is live data with no scores (Discord links, tickets or orange "
    "assignments) that is not recorded at any event.",
}


class Action(StrEnum):
    """The things an operator does to an event, in the order of an event."""

    IMPORT = "import"
    SEND_PACKETS = "packets"
    START = "start"
    STOP = "stop"
    FINISH = "finish"
    CLOSE_OUT = "close_out"
    CANCEL = "cancel"
    CLEAR = "clear"


@dataclass(frozen=True)
class ActionText:
    """How the pages tell the operator to take the action ({event} is the open event), and the name of the link to
    where it is taken."""

    instruction: str
    link_label: str


ACTIONS: dict[Action, ActionText] = {
    Action.IMPORT: ActionText("Import the next school list to open an event.", "Import the school list"),
    Action.SEND_PACKETS: ActionText(
        "Send the packets for {event}: upload one on the Packets page and press Distribute.", "Send packets"
    ),
    Action.START: ActionText(
        "Run the Readiness Check, then start the competition when it is time.", "Check readiness and start"
    ),
    Action.STOP: ActionText(
        "When the competition ends, stop it with Stop Competition on the Competition page.", "Stop the competition"
    ),
    Action.FINISH: ActionText(
        "Finish grading and review scorecard email for ranked teams with recipients.", "Email scorecards"
    ),
    Action.CLOSE_OUT: ActionText(
        "Close out the event with Close Out Event on the Competition page; with no event open, it asks for the "
        "event's name, date and type.",
        "Close out the event",
    ),
    Action.CANCEL: ActionText(
        "To call the event off, use Cancel event under Advanced on the Competition page.", "Cancel the event"
    ),
    Action.CLEAR: ActionText(
        "Remove it with Clear leftover data under Advanced on the Competition page, then import the next school list.",
        "Clear leftover data",
    ),
}

# Each stage's actions in order. While the competition runs the next action is Stop; otherwise it is the first of the
# stage's actions that isn't done, or its last.
STAGE_ACTIONS: dict[Stage, tuple[Action, ...]] = {
    Stage.IDLE: (Action.IMPORT,),
    Stage.READY: (Action.SEND_PACKETS, Action.START),
    Stage.PLAYED: (Action.FINISH, Action.CLOSE_OUT),
    Stage.UNRECORDED: (Action.CLOSE_OUT,),
    Stage.LEFTOVERS: (Action.CLEAR,),
}


type _EvidenceSource = tuple[QuerySet[Model], tuple[type[Model], ...]]


def _score_sources(team: OuterRef) -> tuple[_EvidenceSource, ...]:
    return (
        (ServiceScore.objects.filter(team=team), ()),
        (ServiceDetail.objects.filter(team=team), ()),
        (InjectScore.objects.filter(team=team), ()),
        (OrangeTeamScore.objects.filter(team=team), ()),
        (IncidentReport.objects.filter(team=team), ()),
        (RedTeamScore.objects.filter(affected_teams=team), (RedTeamScore.affected_teams.through,)),
        (Ticket.objects.filter(team=team, is_approved=True).exclude(points_charged=0), ()),
    )


def _scoring_evidence_sources(team: OuterRef) -> tuple[_EvidenceSource, ...]:
    return (
        *_score_sources(team),
        (OrangeAssignment.objects.filter(team=team).exclude(status="pending"), (OrangeAssignmentResult,)),
    )


class ScoringEvidenceBusyError(Exception):
    """A concurrent transaction is writing scoring evidence."""


def _teams_with_evidence(sources: tuple[_EvidenceSource, ...]) -> QuerySet[Team]:
    return Team.objects.filter(Q(*(Exists(rows) for rows, _ in sources), _connector=Q.OR))


def scored_teams() -> QuerySet[Team]:
    """Teams whose live score rows must be covered by Close Out."""
    return _teams_with_evidence(_score_sources(OuterRef("pk")))


def teams_with_scoring_evidence() -> QuerySet[Team]:
    """Slots with scores or grading already underway."""
    return _teams_with_evidence(_scoring_evidence_sources(OuterRef("pk")))


def _lock_evidence(sources: tuple[_EvidenceSource, ...]) -> None:
    tables = {model._meta.db_table for rows, related in sources for model in (rows.model, *related)}
    names = ", ".join(connection.ops.quote_name(table) for table in sorted(tables))
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"LOCK TABLE {names} IN SHARE MODE NOWAIT")
    except OperationalError as exc:
        if getattr(exc.__cause__, "pgcode", None) != "55P03":
            raise
        raise ScoringEvidenceBusyError from exc


def lock_scoring_evidence() -> None:
    """Keep score and grading inputs stable through a roster change."""
    _lock_evidence(_scoring_evidence_sources(OuterRef("pk")))


@transaction.atomic
def freeze_roster(event: Event) -> str:
    """Freeze the setup roster under the school list lock, or explain why Start cannot proceed."""
    lock_scoring_evidence()

    assignments = event.team_assignments
    earlier = teams_with_scoring_evidence()
    if earlier.exclude(pk__in=assignments.values("team_id")).exists():
        return (
            "Some teams with scoring or incident activity have no school in this event. "
            "Reconcile those slots before starting."
        )
    if not event.results.exists():
        tickets = Ticket.objects.filter(team=OuterRef("team_id"))
        assignments.filter(Q(team_id__in=earlier.values("pk")) | Exists(tickets)).update(needs_score_review=True)
    event.roster_state = Event.RosterState.FROZEN
    event.save(update_fields=["roster_state", "updated_at"])
    return ""


@dataclass(frozen=True)
class EventStage:
    """The stage, the open event, whether the competition runs, whether there is any live data (scores, tickets,
    Discord links, ...), whether any event was closed out before, and whether a packet went out for the open event."""

    stage: Stage
    event: Event | None
    running: bool
    live_data: bool
    closed_out_before: bool
    packets_sent: bool
    saved_results: bool = False
    archive_problem: str = ""

    @cached_property
    def scorecard_mail_recorded(self) -> bool:
        """Coverage of ranked teams, falling back to a legacy bulk receipt, which may include failures."""
        if not self.played:
            return False
        event = self.event
        if event is not None:
            from scoring.dispatch_coverage import dispatch_coverage

            if (coverage := dispatch_coverage(event)) is not None:
                return coverage.complete
        sends = ScorecardsEmailed.sends(event)
        if event is None:
            cleared = AuditLog.objects.filter(action__in=(EVENT_CLOSED_OUT, LEFTOVER_DATA_CLEARED))
            if (last := cleared.order_by("-created_at").first()) is not None:
                sends = sends.filter(created_at__gt=last.created_at)
        return sends.exists()

    @property
    def played(self) -> bool:
        """Whether teams have scores: the event was played, or scores came in with no event open."""
        return self.stage in (Stage.PLAYED, Stage.UNRECORDED)

    @property
    def status(self) -> str:
        sentence = STAGE_SENTENCES[self.stage].format(event=self.event)
        return f"{sentence} The competition is running." if self.running else sentence

    def done(self, action: Action) -> bool:
        """Whether the action is done for the live event. Close Out, Cancel and Clear leave no live event to ask
        about, so they are never done."""
        match action:
            case Action.IMPORT:
                return self.event is not None
            case Action.SEND_PACKETS:
                return self.packets_sent
            case Action.START:
                return self.running or self.played
            case Action.STOP:
                return not self.running and self.played
            case Action.FINISH:
                return self.scorecard_mail_recorded
            case Action.CLOSE_OUT | Action.CANCEL | Action.CLEAR:
                return False

    @property
    def next_action(self) -> Action:
        if self.running:
            return Action.STOP
        if self.saved_results or self.archive_problem:
            return Action.CLOSE_OUT
        actions = STAGE_ACTIONS[self.stage]
        return next((action for action in actions[:-1] if not self.done(action)), actions[-1])

    def instruction(self, action: Action) -> str:
        if action == Action.CLOSE_OUT and self.archive_problem:
            return self.archive_problem
        return ACTIONS[action].instruction.format(event=self.event)

    @property
    def next_step(self) -> str:
        return self.instruction(self.next_action)

    @property
    def actions_after_next(self) -> tuple[Action, ...]:
        """The stage's actions after the next one; none while the competition runs."""
        if self.running or self.saved_results or self.archive_problem:
            return ()
        actions = STAGE_ACTIONS[self.stage]
        return actions[actions.index(self.next_action) + 1 :]

    @property
    def alternative(self) -> str:
        """Before any team has scores, how to call the event off."""
        if self.running or self.archive_problem or self.stage != Stage.READY:
            return ""
        return f"No team has scores yet. {self.instruction(Action.CANCEL)}"

    @property
    def steps_left(self) -> str:
        """The next step and the stage's actions after it."""
        return " ".join(self.instruction(action) for action in (self.next_action, *self.actions_after_next))


def event_stage() -> EventStage:
    """Read the stage now. Writers read it again under the school list lock (and the locked config row)."""
    event = Event.objects.open()
    scores = scored_teams().exists()
    live_data = scores or live_competition_data_exists()
    saved = event is not None and event.results.exists()
    archive_problem = ""
    if event is not None:
        stage = Stage.PLAYED if scores or saved else Stage.READY
        archives = EventArchive.objects.filter(event=event)
        if archives.filter(close_out_data__isnull=False).exists():
            archive_problem = "This open event already has a Close Out capture. Reconcile it before proceeding."
        elif not saved and archives.exists():
            archive_problem = (
                "This open event has a retained archive but no saved cards. Reconcile it before proceeding."
            )
    elif scores:
        stage = Stage.UNRECORDED
    else:
        stage = Stage.LEFTOVERS if live_data else Stage.IDLE
    return EventStage(
        stage=stage,
        event=event,
        running=CompetitionConfig.get_config().applications_enabled,
        live_data=live_data,
        closed_out_before=Event.objects.filter(is_finalized=True).exists(),
        packets_sent=packets_sent(event),
        saved_results=saved,
        archive_problem=archive_problem,
    )
