from collections.abc import Callable
from dataclasses import dataclass

from django.db.models import Model, QuerySet
from orange_team.models import OrangeAssignment, OrangeCheckIn
from scoring.models import (
    IncidentReport,
    IncidentScreenshot,
    InjectScore,
    OrangeTeamScore,
    RedTeamScore,
    RedTeamScreenshot,
    ScoringExclusion,
    ServiceDetail,
    ServiceScore,
)

from core.models import QueuedAnnouncement
from team.models import DiscordLink
from ticketing.models import Ticket, TicketAttachment, TicketComment, TicketHistory
from ticketing.utils import purge_tickets, used_ticket_counters

TEAM_LINKS = "BlueTeamDiscordLink"
QUEUED_ANNOUNCEMENTS = "QueuedAnnouncement"

_TICKET_MODELS = (TicketAttachment, TicketComment, TicketHistory, Ticket)

# What the wipe deletes after the tickets, in order: (count label, the rows)
_OTHER_COMPETITION_DATA: tuple[tuple[str, Callable[[], QuerySet[Model]]], ...] = (
    ("RedTeamScreenshot", RedTeamScreenshot.objects.all),
    ("IncidentScreenshot", IncidentScreenshot.objects.all),
    ("IncidentReport", IncidentReport.objects.all),
    ("RedTeamScore", RedTeamScore.objects.all),
    ("InjectScore", InjectScore.objects.all),
    ("OrangeTeamScore", OrangeTeamScore.objects.all),
    ("ServiceDetail", ServiceDetail.objects.all),
    ("ServiceScore", ServiceScore.objects.all),
    ("ScoringExclusion", ScoringExclusion.objects.all),
    ("OrangeAssignment", OrangeAssignment.objects.all),
    ("OrangeCheckIn", OrangeCheckIn.objects.all),
    # Blue team Discord links only (staff/volunteer links preserved)
    (TEAM_LINKS, lambda: DiscordLink.objects.filter(team__isnull=False)),
    (QUEUED_ANNOUNCEMENTS, QueuedAnnouncement.objects.all),
)


COMPETITION_DATA = (*((model.__name__, model.objects.all) for model in _TICKET_MODELS), *_OTHER_COMPETITION_DATA)


@dataclass(frozen=True)
class WipedData:
    """What wipe_competition_data did: deleted rows by label, and how many team ticket counters it reset."""

    deleted: dict[str, int]
    ticket_counters_reset: int


def wipe_competition_data() -> WipedData:
    """Wipe competition data for a fresh start, in the caller's transaction.

    Preserves teams, orange checks (reusable rubrics), AuditLog, BotState, unrelated QueuedTask rows and
    LinkToken/LinkAttempt.
    Each team's ticket counter is reset with its tickets, so the next event's numbering starts at T0NN-001.
    """
    ticket_deletions, counters_reset = purge_tickets()
    deleted = {model.__name__: ticket_deletions.get(model._meta.label, 0) for model in _TICKET_MODELS}
    # The event total includes other ticket dependents (e.g. queued tasks) under Ticket.
    deleted["Ticket"] += sum(ticket_deletions.values()) - sum(deleted.values())
    deleted.update((label, rows().delete()[0]) for label, rows in _OTHER_COMPETITION_DATA)
    return WipedData(deleted=deleted, ticket_counters_reset=counters_reset)


def competition_data_counts() -> WipedData:
    """Count live rows and used ticket counters, without implicit cascades."""
    return WipedData(
        deleted={label: rows().count() for label, rows in COMPETITION_DATA},
        ticket_counters_reset=used_ticket_counters().count(),
    )


def live_competition_data_exists() -> bool:
    """Whether teams still use their numbers: a row the wipe deletes, an active team link (inactive ones are history
    until the next wipe) or a used ticket counter. Queued announcements don't count: the import that opens an event
    deletes them all, and a hand-over its team's."""
    return (
        used_ticket_counters().exists()
        or any(rows().exists() for label, rows in COMPETITION_DATA if label not in (TEAM_LINKS, QUEUED_ANNOUNCEMENTS))
        or DiscordLink.objects.filter(team__isnull=False, is_active=True).exists()
    )
