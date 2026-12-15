import json
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, TypedDict

from django.contrib.auth.models import User
from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Exists, F, OuterRef, Q, QuerySet
from django.utils.crypto import constant_time_compare, salted_hmac
from packets.models import Packet, packets_sent
from scoring.calculator import Standing, compute_standings
from scoring.dispatch import legacy_delivered_recipients
from scoring.export import CloseOutExport, export_all_zip_bytes
from scoring.models import (
    IncidentReport,
    QuotientMetadataCache,
    ScorecardAttempt,
    ScorecardDispatch,
    ServiceCorrectionBatch,
    ServiceDetail,
    ServiceScore,
)
from scoring.scorecard import build_peer_context, build_scorecard_context
from scoring.service_corrections import correction_problem
from scoring.snapshot import (
    SNAPSHOT_VERSION,
    FinalScore,
    frozen_final_score,
    serialize_scorecard,
    validate_frozen_ranks,
)

from core.auth_utils import lock_account, sign_out_everywhere
from core.competition_utils import WipedData, wipe_competition_data
from core.models import AuditLog, CompetitionConfig, QueuedAnnouncement, QueuedTask
from core.queued_tasks import (
    ClearTeamChannels,
    CompetitionStatusChanged,
    ReconcileNextcloud,
    ReconcileTeams,
    ResetNextcloudTeam,
)
from core.services.competition import run_lock
from core.services.linking import COMPETITION_CLEANUP, SCHOOL_CHANGED, unlink_teams
from core.team_accounts import is_team_account, team_folder
from team.models import (
    DiscordLink,
    SchoolInfo,
    Team,
    default_team_name,
    single_account,
    team_username,
)
from ticketing.models import Ticket

from .close_out_checks import CloseOutWarning, close_out_warnings
from .locks import school_list_held, school_list_lock, scorecard_snapshot
from .models import (
    Event,
    EventArchive,
    EventResult,
    EventRosterLockedError,
    EventScoringEvidence,
    EventTeamAssignment,
    RegistrationEventEnrollment,
    School,
    Season,
    TeamRegistration,
    collapse_whitespace,
    normalize_school_name,
)
from .stage import (
    EVENT_CLOSED_OUT,
    LEFTOVER_DATA_CLEARED,
    Action,
    EventStage,
    ScoringEvidenceBusyError,
    Stage,
    event_stage,
    lock_scoring_evidence,
    scored_teams,
    teams_with_scoring_evidence,
)


class PacketsSentError(Exception):
    """Packets went out for the open event, so its teams' schools can only be changed, not removed."""


def roster_edit_problem(event: Event | None) -> str:
    """Why school-to-team changes are blocked, or ''."""
    if event is not None and event.roster_is_locked:
        return f"The roster for {event} is locked. You can still update a school's contacts and notes."
    return ""


class SchoolTakenError(Exception):
    """Another team already holds the school; the message names the school and that team."""


class SchoolChangedError(Exception):
    """The team's school is no longer the one the page showed."""


LINKED_TEAM_REMOVE = (
    "The team has linked Discord members. If it has no scores, grading work, tickets or incident reports, "
    'edit School Info and choose "A different school" to unlink them. Check the account reset before sharing access.'
)


LINKED_TEAMS_CLEAR = (
    "Teams have linked Discord members. Close Out Event or Clear leftover data unlinks them first; to change one "
    'team\'s school, edit it and choose "A different school".'
)


class TeamLinkedError(Exception):
    """The team has linked Discord members, so taking its school away would leave them on it."""


class SchoolHasPrivateRecordsError(Exception):
    """A different school must not inherit this slot's tickets or incident reports."""


class SchoolChangeRequiredError(Exception):
    """The edit must say whether the changed name is a rename or a different school."""


class SchoolChange(StrEnum):
    UNSPECIFIED = ""
    RENAME = "rename"
    NEW_SCHOOL = "new_school"


@dataclass(frozen=True)
class SchoolChangeResult:
    info: SchoolInfo
    reset_credentials: bool = False
    unlinked: int = 0
    signed_out: int = 0


@dataclass(frozen=True)
class SchoolClash:
    """Why the review page flags a registration: the other pending or approved registrations of its school for one of
    its events, oldest first, and the team already holding its school."""

    same_school: list[TeamRegistration]
    held_by: Team | None

    @property
    def approved_twin(self) -> bool:
        """Another approved one: the review page offers Reject on an approved registration then."""
        return any(other.status == "approved" for other in self.same_school)


def school_clashes() -> dict[int, SchoolClash]:
    """The pending and approved registrations for events still to come whose school (by normalize_school_name)
    another such registration names for one of the same events, or a team holds that wasn't given to it; by id.

    A student can register a rival school's name with their own email: approving both, or the wrong one, would send
    the rival's team password to them. Earlier seasons' registrations of a school don't count: it registers again.
    """
    school_of: dict[int, str] = {}
    at_event: defaultdict[tuple[str, int], set[int]] = defaultdict(set)
    for registration_id, school_name, event_id in RegistrationEventEnrollment.objects.filter(
        registration__status__in=("pending", "approved"), event__is_finalized=False
    ).values_list("registration_id", "registration__school_name", "event_id"):
        school_of[registration_id] = key = normalize_school_name(school_name)
        at_event[key, event_id].add(registration_id)

    same_school: defaultdict[int, set[int]] = defaultdict(set)
    for registration_ids in at_event.values():
        for registration_id in registration_ids:
            same_school[registration_id] |= registration_ids - {registration_id}

    holders = {info.school.name_key: info.team for info in SchoolInfo.objects.select_related("school", "team")}
    given = set(
        EventTeamAssignment.objects.filter(registration_id__in=school_of).values_list("registration_id", "team_id")
    )
    held_by = {
        registration_id: team
        for registration_id, key in school_of.items()
        if (team := holders.get(key)) is not None and (registration_id, team.pk) not in given
    }

    flagged = {registration_id for registration_id, others in same_school.items() if others} | held_by.keys()
    shown = TeamRegistration.objects.prefetch_related("contacts").in_bulk(
        set[int]().union(*(same_school[registration_id] for registration_id in flagged))
    )
    return {
        registration_id: SchoolClash(
            same_school=sorted(
                (shown[other] for other in same_school[registration_id]), key=lambda r: (r.submitted_at, r.pk)
            ),
            held_by=held_by.get(registration_id),
        )
        for registration_id in flagged
    }


def lock_team_accounts(teams: Iterable[Team]) -> dict[int, list[User]]:
    """Lock the batch's accounts before taking any team row locks."""
    numbers_by_group: defaultdict[str, list[int]] = defaultdict(list)
    for team in teams:
        numbers_by_group[team.authentik_group].append(team.team_number)
    if not numbers_by_group:
        return {}
    # JSONB's top-level key check also matches strings in the stored group array.
    members = User.objects.filter(usergroups__groups__has_any_keys=list(numbers_by_group)).select_related("usergroups")
    folder = team_folder()
    literal_username = single_account()
    by_number: defaultdict[int, list[User]] = defaultdict(list)
    for user in members.order_by("usergroups__authentik_id"):
        # Folder mode derives team groups from the provider's current account, not the cached local username.
        numbers = {
            number
            for group in user.usergroups.groups
            for number in numbers_by_group.get(group, ())
            if folder
            or (user.username == team_username(number) if literal_username else is_team_account(number, user.username))
        }
        if numbers:
            lock_account(user.usergroups.authentik_id)
            for number in numbers:
                by_number[number].append(user)
    return by_number


def _sign_out_team_accounts(accounts: Collection[User]) -> int:
    """End the Portal sessions of the team accounts already locked in this transaction."""
    for account in accounts:
        sign_out_everywhere(account)
    return len(accounts)


@transaction.atomic
def set_team_school(
    team: Team,
    school_name: str,
    *,
    contact_email: str,
    secondary_email: str = "",
    notes: str = "",
    updated_by: str = "",
    registration: TeamRegistration | None = None,
    change: SchoolChange = SchoolChange.NEW_SCHOOL,
    shown_school: tuple[int, str] | None | Literal[False] = False,
) -> SchoolChangeResult:
    school_list_lock()
    info = SchoolInfo.objects.filter(team=team).select_related("school").first()
    reviewed = shown_school is not False
    shown_now = (info.school_id, info.school.name_key) if info is not None else None
    if reviewed and shown_now != shown_school:
        raise SchoolChangedError(f"Team {team.team_number}'s school changed since you opened this page; reload.")
    key = normalize_school_name(school_name)
    event = Event.objects.open()
    if event is not None and (problem := roster_edit_problem(event)):
        if (
            info is None
            or key != info.school.name_key
            or not event.team_assignments.filter(team=team, school_id=info.school_id).exists()
        ):
            raise EventRosterLockedError(problem)
        info.contact_email = contact_email
        info.secondary_email = secondary_email
        info.notes = notes
        info.updated_by = updated_by
        info.save(update_fields=["contact_email", "secondary_email", "notes", "updated_by", "updated_at"])
        return SchoolChangeResult(info)

    renamed = info is not None and info.school.name_key != key
    if renamed and change == SchoolChange.UNSPECIFIED:
        raise SchoolChangeRequiredError(
            "The school name changed: say whether it is a rename of the same school or a different school."
        )
    renaming = info is not None and change == SchoolChange.RENAME
    assignment = (
        event.team_assignments.select_related("school", "registration").filter(team=team).first() if event else None
    )
    occupants = [old.school for old in (info, assignment) if old is not None]
    identity = info.school.name_key if renaming and info is not None else key
    handover = not occupants or any(old.name_key != identity for old in occupants)
    unlinked = signed_out = 0
    if handover:
        accounts = lock_team_accounts((team,)).get(team.team_number, [])
        Team.objects.filter(pk=team.pk).lock()
        if Team.objects.filter(_with_private_records(), pk=team.pk).exists():
            raise SchoolHasPrivateRecordsError(
                f"Team {team.team_number} has tickets or incident reports and cannot be given to another school. "
                "Choose an unused team, or use Close Out Event or Clear leftover data before reusing this team."
            )
        if occupants:
            _require_unscored_slots((team.pk,))
        if reviewed:
            unlinked = len(unlink_teams(Team.objects.filter(pk=team.pk), updated_by, SCHOOL_CHANGED))
        elif DiscordLink.objects.filter(team=team, is_active=True).exists():
            raise TeamLinkedError(LINKED_TEAM_REMOVE)
        signed_out = _sign_out_team_accounts(accounts)
        _clean_handover(team)
    school = _rename(info.school, school_name, event) if renaming and info is not None else School.for_name(school_name)
    holder: SchoolInfo | EventTeamAssignment | None = (
        SchoolInfo.objects.filter(school=school).exclude(team=team).select_related("team").first()
    )
    if holder is None and event is not None:
        holder = event.team_assignments.filter(school=school).exclude(team=team).select_related("team").first()
    if holder is not None:
        raise SchoolTakenError(f"{school.name} already has a team: Team {holder.team.team_number}.")

    if renaming and not handover and registration is None and assignment is not None:
        registration = assignment.registration
    saved = _save_team_school(
        team,
        school,
        info,
        event,
        assignment,
        registration=registration,
        contact_email=contact_email,
        secondary_email=secondary_email,
        notes=notes,
        updated_by=updated_by,
    )
    return SchoolChangeResult(saved, handover and (bool(occupants) or unlinked > 0), unlinked, signed_out)


def _save_team_school(
    team: Team,
    school: School,
    info: SchoolInfo | None,
    event: Event | None,
    assignment: EventTeamAssignment | None,
    *,
    registration: TeamRegistration | None = None,
    contact_email: str,
    secondary_email: str = "",
    notes: str = "",
    updated_by: str,
) -> SchoolInfo:
    fields = {
        "school": school,
        "contact_email": contact_email,
        "secondary_email": secondary_email,
        "notes": notes,
        "updated_by": updated_by,
    }
    if info is None:
        info = SchoolInfo.objects.create(team=team, **fields)
    else:
        # Never the password: a packet send or password reset may have set it since this row was read
        for name, value in fields.items():
            setattr(info, name, value)
        info.save(update_fields=[*fields, "updated_at"])

    if event is not None:
        if assignment is None:
            assignment = EventTeamAssignment.objects.create(
                event=event, team=team, school=school, registration=registration
            )
        elif assignment.school_id != school.pk or (registration and assignment.registration_id != registration.pk):
            # Another school's registration doesn't follow the team to its new school
            assignment.school = school
            assignment.registration = registration
            assignment.save(update_fields=["school", "registration"])
        registration = assignment.registration
    if registration is not None and registration.school_id != school.pk:
        registration.school = school
        registration.save(update_fields=["school"])
    return info


def _with_private_records() -> Q:
    return Q(Exists(Ticket.objects.filter(team=OuterRef("pk")))) | Q(
        Exists(IncidentReport.objects.filter(team=OuterRef("pk")))
    )


def _lock_live_scores() -> None:
    try:
        lock_scoring_evidence()
    except ScoringEvidenceBusyError as exc:
        raise EventRosterLockedError(
            "Scoring data is being saved. Try the roster change again when it finishes."
        ) from exc


def _require_unscored_slots(team_ids: Iterable[int]) -> None:
    _lock_live_scores()
    scored = list(
        teams_with_scoring_evidence()
        .filter(pk__in=team_ids)
        .order_by("team_number")
        .values_list("team_number", flat=True)
    )
    if scored:
        raise EventRosterLockedError(
            f"{_team_list(scored)} cannot change schools or be removed while scores or grading work remain. "
            "Resolve unfinished grading or correct misattributed grades first. "
            "Use Close Out Event to keep recorded scores."
        )


def _advance_school_revision(team_ids: Iterable[int]) -> None:
    Team.objects.filter(pk__in=team_ids).update(school_revision=F("school_revision") + 1)


def _clean_handover(team: Team) -> None:
    _advance_school_revision([team.pk])
    QueuedAnnouncement.objects.filter(team=team).delete()
    left = Team.objects.filter(pk=team.pk).filter(
        Q(discord_role_id__isnull=False) | Q(discord_category_id__isnull=False) | Q(channels_need_clearing=True)
    )
    if left.update(channels_need_clearing=True):
        _enqueue_unless_pending(ClearTeamChannels(team_number=team.team_number))
    _enqueue_unless_pending(ResetNextcloudTeam(team_number=team.team_number))


def _rename(school: School, name: str, event: Event | None) -> School:
    """The team's school under its new name: the record that already has that name (set_team_school refuses it when
    another team holds it), or else the team's own record renamed. The open event's registrations under the old name
    take the new one, so the old name doesn't read as a school with no team."""
    name = collapse_whitespace(name)
    key = normalize_school_name(name)
    old_key = school.name_key
    target = School.objects.filter(name_key=key).exclude(pk=school.pk).first()
    if target is None:
        school.name, school.name_key = name, key
        school.save(update_fields=["name", "name_key"])
        target = school
    if event is not None and key != old_key:
        for registration in TeamRegistration.objects.filter(event_enrollments__event=event).distinct():
            if normalize_school_name(registration.school_name) == old_key:
                registration.school_name = target.name
                registration.save(update_fields=["school_name"])
    return target


def _enqueue_unless_pending(payload: ClearTeamChannels | ResetNextcloudTeam) -> None:
    """Queue payload unless a row of its type for its team is already pending."""
    pending = QueuedTask.objects.filter(
        task_type=payload.task_type, status="pending", payload__team_number=payload.team_number
    )
    if not pending.exists():
        QueuedTask.enqueue(payload)


def queue_team_reconcile(actor: str, open_event_id: int | None) -> None:
    """Queue the teardown and set-up of the team channels and of the Nextcloud accounts, for the open event
    open_event_id (None, none open), in the caller's transaction."""
    QueuedTask.enqueue(ReconcileTeams(requested_by=actor, open_event_id=open_event_id))
    QueuedTask.enqueue(ReconcileNextcloud(requested_by=actor, open_event_id=open_event_id))


def activate_teams(teams: list[Team]) -> int:
    """Activate the teams given a school: only active teams show on School Info, get packets and count in standings.

    Returns how many were inactive."""
    with transaction.atomic():
        locked = Team.objects.filter(pk__in=[team.pk for team in teams], is_active=False).lock()
        return Team.objects.filter(pk__in=locked).update(is_active=True)


@transaction.atomic
def remove_team_school(team: Team, expected_school_id: int | None = None) -> None:
    """Take the team out of the school list and out of the open event; earlier events keep their assignments.

    PacketsSentError when packets went out for the open event: they reached the team under this school.
    SchoolChangedError when expected_school_id (the school the page showed) is no longer the team's school.
    EventRosterLockedError if the roster is locked or the slot has live scoring evidence.
    TeamLinkedError while the team has linked Discord members, checked under the team row's lock as a link takes it.
    """
    school_list_lock()
    event = Event.objects.open()
    if problem := roster_edit_problem(event):
        raise EventRosterLockedError(problem)
    current = SchoolInfo.objects.filter(team=team).values_list("school_id", flat=True).first()
    if current is None and event is not None:
        current = event.team_assignments.filter(team=team).values_list("school_id", flat=True).first()
    if expected_school_id is not None and current != expected_school_id:
        raise SchoolChangedError(f"Team {team.team_number}'s school changed since you opened this page; reload.")
    if packets_sent(event):
        raise PacketsSentError(
            f"Packets have already been sent for {event}. If the slot has no grading work, scores, tickets or "
            "incident reports, you can change its school on its School Info page."
        )
    accounts = lock_team_accounts((team,)).get(team.team_number, []) if current is not None else []
    Team.objects.filter(pk=team.pk).lock()
    if DiscordLink.objects.filter(team=team, is_active=True).exists():
        raise TeamLinkedError(LINKED_TEAM_REMOVE)
    if current is not None:
        _require_unscored_slots((team.pk,))
        _advance_school_revision([team.pk])
    _sign_out_team_accounts(accounts)
    SchoolInfo.objects.filter(team=team).delete()
    if event is not None:
        event.team_assignments.filter(team=team).delete()


@transaction.atomic
def clear_school_list() -> int:
    """Empty the school list and the open event's assignments with it; earlier events keep theirs.

    Returns how many school info records were deleted; PacketsSentError when packets went out for the open event,
    TeamLinkedError while any team has linked Discord members.
    EventRosterLockedError if the roster is locked or an occupied slot has live scoring evidence.
    """
    school_list_lock()
    return _clear_school_list(Event.objects.open())


def _clear_school_list(event: Event | None, *, incoming: Mapping[int, str] | None = None, opening: bool = False) -> int:
    if problem := roster_edit_problem(event):
        raise EventRosterLockedError(problem)
    if packets_sent(event):
        raise PacketsSentError(
            f"Packets have already been sent for {event}. Change individual schools on School Info only for slots "
            "without grading work, scores, tickets or incident reports."
        )
    current = dict(SchoolInfo.objects.values_list("team_id", "school__name_key"))
    assigned = dict(event.team_assignments.values_list("team_id", "school__name_key")) if event and not opening else {}
    staying = {
        team_id
        for team_id, key in (incoming or {}).items()
        if (team_id in current or team_id in assigned)
        and current.get(team_id, key) == assigned.get(team_id, key) == key
    }
    retiring = (current.keys() | assigned.keys() | (incoming or {}).keys()) - staying
    accounts = lock_team_accounts(Team.objects.filter(pk__in=retiring))
    Team.objects.all().lock()
    if DiscordLink.objects.filter(team__isnull=False, is_active=True).exists():
        raise TeamLinkedError(LINKED_TEAMS_CLEAR)
    if incoming is None and retiring:
        _require_unscored_slots(retiring)
    removed = retiring - (incoming or {}).keys()
    _advance_school_revision(removed)
    for account in {user for matching in accounts.values() for user in matching}:
        sign_out_everywhere(account)
    if incoming is not None:
        for team in Team.objects.filter(pk__in=incoming.keys() - staying):
            _clean_handover(team)
    deleted, _ = SchoolInfo.objects.all().delete()
    if event is not None:
        event.team_assignments.all().delete()
    return deleted


class ImportBlockedError(Exception):
    """Why a school list can't be imported into or added to the event now."""


SEASON_CHANGED = "The active season changed since this page loaded. Reopen the page and review the current season."


def _unused_event_problem(event: Event) -> str:
    if not event.season.is_active:
        return SEASON_CHANGED
    if problem := event.reopen_problem():
        return problem
    if (
        Event.objects.filter(pk=event.pk)
        .filter(_event_records() | Exists(EventTeamAssignment.objects.filter(event_id=OuterRef("pk"))))
        .exists()
    ):
        return f"{event} already has a roster or event records. Choose an unused event."
    return ""


def _event_records() -> Q:
    event = OuterRef("pk")
    # The scorecard migration seeded every existing event, even those never played.
    dispatches = ScorecardDispatch.objects.filter(event_id=event).exclude(
        legacy=True, paused_at__isnull=True, revision=0, deliveries__isnull=True
    )
    return Q(
        Exists(EventResult.objects.filter(event_id=event)),
        Exists(EventArchive.objects.filter(event_id=event)),
        Exists(EventScoringEvidence.objects.filter(event_id=event)),
        Exists(Packet.objects.sent().filter(event_id=event)),
        Exists(dispatches),
        Exists(ServiceCorrectionBatch.objects.filter(event_id=event)),
        _connector=Q.OR,
    )


def open_for_roster_problem(event: Event, stage: EventStage) -> str:
    if stage.running:
        return _running_refusal(stage)
    if stage.event is not None:
        return f"{stage.event} is already open. Close or cancel it before opening another event."
    if problem := _unused_event_problem(event):
        return problem
    if stage.live_data:
        return f"{stage.status} {stage.steps_left}"
    if SchoolInfo.objects.exists():
        return "A school list already exists. Review and clear it on School Info, or explicitly replace it by CSV."
    return ""


OPENING_CLEANUP_WARNING = (
    "Opening queues cleanup of earlier events’ Discord team channels and roles, if Discord is configured. "
    "If Nextcloud is configured when cleanup runs, it can delete team accounts and files. "
    "Preserve any needed files before opening, then wait for cleanup to finish before provisioning or starting. "
    "Earlier queued announcements are discarded."
)


def _open_for_roster(event: Event, actor: str) -> None:
    event.open()
    queue_team_reconcile(actor, event.pk)
    # Announcements queued under earlier team numbers must not reach new schools.
    QueuedAnnouncement.objects.all().delete()


def event_revision(event: Event) -> str:
    identity = json.dumps([event.pk, event.updated_at.isoformat(), str(event), event.date.isoformat()])
    return salted_hmac("event-revision", identity, algorithm="sha256").hexdigest()


def open_event_for_roster(event_id: int, shown_revision: str, actor: str) -> None:
    """Open an empty event for roster setup, without taking over any live competition."""
    with run_lock() as no_run:
        if not no_run:
            raise ImportBlockedError("A competition start or stop is running. Open the event when it finishes.")
        with transaction.atomic():
            school_list_lock()
            CompetitionConfig.locked()
            event = Event.objects.select_related("season").select_for_update().filter(pk=event_id).first()
            if event is None or event_revision(event) != shown_revision:
                raise ImportBlockedError("This event changed since the page loaded. Review it before opening.")
            try:
                _lock_live_scores()
            except EventRosterLockedError as refused:
                raise ImportBlockedError(str(refused)) from refused
            Team.objects.all().lock()
            if problem := open_for_roster_problem(event, event_stage()):
                raise ImportBlockedError(problem)
            _open_for_roster(event, actor)
            AuditLog.objects.create(action="event_opened", admin_user=actor, target_entity="event", target_id=event.pk)


def import_problem(event: Event) -> str:
    """Why this event can't be imported into now, or ''."""
    stage = event_stage()
    open_now = stage.event
    if open_now and open_now != event:
        instead = Action.CANCEL if stage.stage == Stage.READY else Action.CLOSE_OUT
        return f"{open_now} is still open. {stage.instruction(instead)} Then import the list for another event."
    if stage.running:
        return _running_refusal(stage)
    target = open_now or Event.objects.select_related("season").filter(pk=event.pk).first()
    if target is None:
        return "This event no longer exists."
    if not target.season.is_active:
        return SEASON_CHANGED
    if problem := roster_edit_problem(target) if open_now else target.reopen_problem():
        return problem
    if not open_now and Event.objects.filter(pk=target.pk).filter(_event_records()).exists():
        return f"{target} already has event records. Choose another event."
    if packets_sent(open_now):
        return (
            f"Packets have already been sent for {open_now}. Re-importing reassigns team numbers, so sent credentials "
            "would reach the wrong school. "
            "Change individual schools on School Info only for slots without grading work, scores, tickets or incident "
            "reports. To add late schools, use Add schools."
        )
    if not stage.live_data:
        return ""
    if open_now is None:
        return f"{stage.status} {stage.steps_left}"
    return (
        f"Teams have already started using their team numbers for {open_now} (scores, tickets or Discord links). "
        "Re-importing reassigns team numbers under them. "
        "Change individual schools on School Info only for slots without grading work, scores, tickets or incident "
        "reports. Reconcile grades with the original schools, then use Close Out Event to keep recorded scores "
        "before reusing a scored slot. To add late schools, use Add schools."
    )


@dataclass(frozen=True)
class SchoolListRow:
    """One line of an imported school list: the school that holds the team, and its contacts."""

    team_number: int
    school_name: str
    contact_email: str
    secondary_email: str = ""
    notes: str = ""


def school_list_revision(event: Event) -> str:
    """Bind Replace to the slots, school list and event assignments it will overwrite, never to passwords."""
    slots = Team.objects.order_by("pk").values_list("pk", "team_number", "is_active", "team_name", "school_revision")
    schools = SchoolInfo.objects.order_by("pk").values_list(
        "pk", "team_id", "school_id", "school__name", "contact_email", "secondary_email", "notes"
    )
    assignments = (
        EventTeamAssignment.objects.filter(event_id=event.pk)
        .order_by("pk")
        .values_list("pk", "team_id", "school_id", "school__name", "registration_id")
    )
    payload = json.dumps([event_revision(event), list(slots), list(schools), list(assignments)])
    return salted_hmac("replace-school-list-preview", payload, algorithm="sha256").hexdigest()


def import_school_list(
    event: Event, rows: list[SchoolListRow], updated_by: str, *, reviewed_roster: str
) -> dict[str, int]:
    """Replace the school list and open the event, unless a start or stop is in flight."""
    with run_lock() as no_run:
        if not no_run:
            raise ImportBlockedError("A competition start or stop is running. Import when it finishes.")
        return _import_school_list(event, rows, updated_by, reviewed_roster)


@transaction.atomic
def _import_school_list(
    event: Event, rows: list[SchoolListRow], updated_by: str, reviewed_roster: str
) -> dict[str, int]:
    """Replace the roster under the school list lock; opening also queues cleanup of earlier team channels."""
    school_list_lock()
    try:
        _lock_live_scores()
    except EventRosterLockedError as refused:
        raise ImportBlockedError(str(refused)) from refused
    event = _lock_import_target(event.pk)
    if problem := import_problem(event):
        raise ImportBlockedError(problem)
    if not constant_time_compare(reviewed_roster, school_list_revision(event)):
        raise ImportBlockedError(
            "The event, school list or team slots changed since the preview. Upload the file again."
        )
    teams = _import_teams(rows)
    opening = not event.is_active
    if opening:
        _open_for_roster(event, updated_by)
    # Recreate even unchanged school rows to discard their stored packet passwords.
    incoming = {teams[row.team_number].pk: normalize_school_name(row.school_name) for row in rows}
    try:
        _clear_school_list(event, incoming=incoming, opening=opening)
    except TeamLinkedError as linked:
        raise ImportBlockedError(str(linked)) from linked
    all_teams = list(Team.objects.all())
    unused = [team.pk for team in all_teams if team.is_active and team.pk not in incoming]
    _reset_team_names(all_teams)
    _write_school_rows(event, rows, teams, updated_by)
    activated = activate_teams(list(teams.values()))
    if unused:
        Team.objects.filter(pk__in=unused).set_active(False)
    return {"created": len(rows), "activated": activated, "deactivated": len(unused)}


def _lock_import_target(event_id: int) -> Event:
    target = Event.objects.select_related("season").select_for_update().filter(pk=event_id).first()
    if target is None:
        raise ImportBlockedError("This event changed since the preview. Upload the file again.")
    return target


def _import_teams(rows: list[SchoolListRow]) -> dict[int, Team]:
    teams = Team.objects.in_bulk([row.team_number for row in rows], field_name="team_number")
    if missing := [str(row.team_number) for row in rows if row.team_number not in teams]:
        raise ImportBlockedError(f"These teams no longer exist: {', '.join(missing)}. Upload the file again.")
    return teams


def _reset_team_names(teams: list[Team]) -> None:
    for team in teams:
        team.team_name = default_team_name(team.team_number)
    Team.objects.bulk_update(teams, ["team_name"])


def _write_school_rows(event: Event, rows: list[SchoolListRow], teams: dict[int, Team], updated_by: str) -> None:
    for row in rows:
        _save_team_school(
            teams[row.team_number],
            School.for_name(row.school_name),
            None,
            event,
            None,
            contact_email=row.contact_email,
            secondary_email=row.secondary_email,
            notes=row.notes,
            updated_by=updated_by,
        )


ADD_NEEDS_OPEN_EVENT = "Open the event from Seasons before adding schools, or use Replace to import its whole list."
ORPHANED_SCORE_ADVICE = (
    "For a scored slot without a school, first verify the original roster. Only while the roster is editable "
    "and the slot has no tickets or incident reports, activate it if needed and use School Info to assign only "
    "its original school."
)


def add_problem(event: Event) -> str:
    """Why schools can't be added to this event now, or ''. Only the open event's list can grow."""
    open_now = Event.objects.open()
    if open_now is None or open_now != event:
        return ADD_NEEDS_OPEN_EVENT
    return roster_edit_problem(open_now) if open_now.season.is_active else SEASON_CHANGED


def free_teams(event: Event) -> QuerySet[Team]:
    return Team.objects.filter(
        ~Exists(Ticket.objects.filter(team=OuterRef("pk"))),
        ~Exists(SchoolInfo.objects.filter(team=OuterRef("pk"))),
        ~Exists(event.team_assignments.filter(team=OuterRef("pk"))),
        ~Exists(DiscordLink.objects.filter(team=OuterRef("pk"), is_active=True)),
        ticket_counter=0,
    ).exclude(pk__in=teams_with_scoring_evidence().values("pk"))


def held_schools(name_keys: Iterable[str], event: Event) -> set[str]:
    """The name keys of these schools that already hold a team: on the school list, or at the event."""
    keys = list(name_keys)
    on_list = SchoolInfo.objects.filter(school__name_key__in=keys).values_list("school__name_key", flat=True)
    at_event = event.team_assignments.filter(school__name_key__in=keys).values_list("school__name_key", flat=True)
    return set(on_list) | set(at_event)


@transaction.atomic
def add_to_school_list(
    event: Event, rows: list[SchoolListRow], updated_by: str, *, reviewed_event: str | None = None
) -> dict[str, int]:
    """Add the rows' schools to the open event's school list, each holding the row's team, which must be free.

    Moves nobody: existing schools keep their teams, assignments and team names, so it is allowed after packets
    went out or teams started using their numbers, until the roster is locked. Resets the new teams' names and
    activates them. Under the school list lock; ImportBlockedError, writing nothing, when the event is no longer open,
    the roster is locked, scoring is being saved, or the teams or schools are no longer free.
    """
    school_list_lock()
    shown_revision = event_revision(event) if reviewed_event is None else reviewed_event
    event = _lock_import_target(event.pk)
    if problem := add_problem(event):
        raise ImportBlockedError(problem)
    if event_revision(event) != shown_revision:
        raise ImportBlockedError("This event changed since the preview. Upload the file again.")
    teams = _import_teams(rows)
    new_teams = list(teams.values())
    try:
        accounts, free = _lock_vacant_slots(event, new_teams)
    except EventRosterLockedError as refused:
        raise ImportBlockedError(str(refused)) from refused
    if taken := next((row.team_number for row in rows if teams[row.team_number].pk not in free), None):
        raise ImportBlockedError(f"Team {taken} is no longer free. {ORPHANED_SCORE_ADVICE} Upload the file again.")
    held = held_schools((normalize_school_name(row.school_name) for row in rows), event)
    for row in rows:
        key = normalize_school_name(row.school_name)
        if key in held:
            raise ImportBlockedError(f"{row.school_name} is already on the list. Upload the file again.")
        held.add(key)

    _reset_team_names(new_teams)
    _prepare_vacant_slots(new_teams, {user for matching in accounts.values() for user in matching})
    _write_school_rows(event, rows, teams, updated_by)
    return {"created": len(rows), "activated": activate_teams(new_teams)}


def _lock_vacant_slots(event: Event, teams: list[Team]) -> tuple[dict[int, list[User]], set[int]]:
    accounts = lock_team_accounts(teams)
    # Link confirmation takes this lock too. Evaluate vacancy after acquiring it, not in the preview or selection.
    locked = Team.objects.filter(pk__in=[team.pk for team in teams]).lock()
    _lock_live_scores()
    return accounts, set(free_teams(event).filter(pk__in=locked).values_list("pk", flat=True))


def _prepare_vacant_slots(teams: Iterable[Team], accounts: Collection[User]) -> None:
    """End the locked accounts' Portal sessions and queue resource cleanup before assigning the slots."""
    _sign_out_team_accounts(accounts)
    for team in teams:
        _clean_handover(team)


@transaction.atomic
def assign_registered_schools(
    event: Event,
    choices: list[tuple[Team, tuple[TeamRegistration, str]]],
    actor: str,
) -> tuple[int, list[str], list[str]]:
    """Assign the reviewed registrations under the caller's roster lock, skipping slots no longer free."""
    accounts, free = _lock_vacant_slots(event, [team for team, _ in choices])
    assigned = 0
    skipped: list[str] = []
    unavailable: list[str] = []
    for team, (registration, email) in choices:
        name = registration.school_name
        if team.pk not in free:
            unavailable.append(name)
            continue
        try:
            with transaction.atomic():
                _prepare_vacant_slots([team], accounts.get(team.team_number, []))
                _save_team_school(
                    team,
                    School.for_name(name),
                    None,
                    event,
                    None,
                    registration=registration,
                    contact_email=email,
                    updated_by=actor,
                )
                activate_teams([team])
        except IntegrityError:
            skipped.append(name)
        else:
            assigned += 1
    return assigned, skipped, unavailable


START_MESSAGE_SCRUBBED = "(start message removed when the event ended)"
START_BROADCAST_STOPPED = "Not sent: the event ended first"
START_BROADCAST_CUT_OFF = "Stopped when the event ended, before the next team"


class CloseOutError(Exception):
    """Close Out Event or Clear leftover data refused; the message says why."""

    def __init__(self, message: str, fixes: Iterable[TeamFix] = ()) -> None:
        super().__init__(message)
        self.fixes = fixes


def _running_refusal(stage: EventStage) -> str:
    return f"The competition is running. {stage.next_step}"


def close_out_problem(stage: EventStage) -> str:
    """Check the lifecycle before the preview loads the school roster."""
    if stage.archive_problem:
        return stage.archive_problem
    if stage.running:
        return _running_refusal(stage)
    if stage.stage == Stage.READY:
        return f"Nothing to close out for {stage.event}. {stage.alternative}"
    if not stage.played:
        return f"Nothing to close out. {stage.status} {stage.next_step}"
    if problem := correction_problem(stage.event.pk if stage.event else None):
        return problem
    if stage.event is None and not Season.objects.filter(is_active=True).exists():
        return (
            "No season is active. Make the season this competition belongs to active on the Seasons page "
            "before choosing its event for Close Out."
        )
    return ""


def recovery_events(stage: EventStage) -> list[Event]:
    """Unused events that can be offered for deliberate association with the live roster."""
    if stage.event is not None:
        return []
    return list(
        Event.objects.filter(season__is_active=True, is_finalized=False, roster_state=Event.RosterState.SETUP)
        .exclude(_event_records() | Exists(EventTeamAssignment.objects.filter(event_id=OuterRef("pk"))))
        .select_related("season")
        .order_by("date", "pk")
    )


def close_out_target_problem(target: Event, stage: EventStage) -> str:
    if stage.event is not None:
        return _stale_target(target, stage)
    return _unused_event_problem(target)


def _stale_target(target: Event, stage: EventStage) -> str:
    return f"{target} is no longer open. Reload the page." if stage.event != target else ""


@contextmanager
def _locked_transition(problem: Callable[[EventStage], str]) -> Iterator[tuple[CompetitionConfig, EventStage]]:
    """Take the school list lock, then the config row lock (always in that order), read the stage, and refuse with
    CloseOutError, writing nothing, when problem says why. Call inside a transaction."""
    school_list_lock()
    config = CompetitionConfig.locked()
    stage = event_stage()
    if why := problem(stage):
        raise CloseOutError(why)
    yield config, stage


@dataclass(frozen=True)
class CloseOutOutcome:
    """The closed event, number of archived cards, and wiped live data."""

    event: Event
    results: int
    wiped: WipedData


# A row changed since the REPEATABLE READ snapshot, and a deadlock (a defence: not every writer takes TeamQuerySet.lock)
SERIALIZATION_FAILURE = "40001"
DEADLOCK_DETECTED = "40P01"
CHANGED_WHILE_CLOSING_OUT = "Something changed while closing out; nothing was changed. Try again."
CLOSE_OUT_DURING_RUN = "A competition start or stop is running. Close out when it finishes."


@contextmanager
def _refusing_conflicts() -> Iterator[None]:
    """A serialization failure or deadlock becomes CloseOutError(CHANGED_WHILE_CLOSING_OUT): nothing was written."""
    try:
        yield
    except OperationalError as e:
        if getattr(e.__cause__, "pgcode", None) in (SERIALIZATION_FAILURE, DEADLOCK_DETECTED):
            raise CloseOutError(CHANGED_WHILE_CLOSING_OUT) from e
        raise


def close_out_event(target: Event, actor: str, *, preview: str, roster_reviewed: bool) -> CloseOutOutcome:
    """As the outermost transaction this runs at REPEATABLE READ, so the results
    it freezes, the archive and the rows it deletes are one snapshot: a score changed meanwhile makes it refuse with
    CHANGED_WHILE_CLOSING_OUT, writing nothing, and rows created after its snapshot stay as live data. It must be the
    outermost transaction: inside another, setting the isolation level fails.
    """
    # The locks first: inside the transaction they would come after the snapshot
    with _refusing_conflicts(), school_list_held(), run_lock() as no_run:
        if not no_run:
            raise CloseOutError(CLOSE_OUT_DURING_RUN)
        with (
            scorecard_snapshot(),
            _locked_transition(close_out_problem) as (config, stage),
        ):
            event = Event.objects.select_related("season").select_for_update().filter(pk=target.pk).first()
            if event is None:
                raise CloseOutError("That event no longer exists. Reload the page.")
            if problem := close_out_target_problem(event, stage):
                raise CloseOutError(problem)
            recovery = stage.event is None
            capture = close_out_capture(stage.event)
            current_preview = capture.preview(stage.event, recovery_target=event if recovery else None)
            if not constant_time_compare(preview, current_preview):
                raise CloseOutError("The Close Out preview changed. Refresh and review it before confirming.")
            if (recovery or capture.requires_roster_review) and not roster_reviewed:
                raise CloseOutError(
                    "Verify that live scores belong to each listed school and team, then use the roster confirmation."
                )
            if recovery:
                _assign_school_list(event)
                # Associate legacy packets sent without an event.
                Packet.objects.sent().filter(event=None).update(event=event)
                assignment_ids = dict(event.team_assignments.values_list("team_id", "pk"))
                for row in capture.roster:
                    row["assignment_id"] = assignment_ids[row["team_id"]]
            results = _freeze_results(event, capture)
            wiped = wipe_competition_data()
            event.close()
            _reset_for_next_event(config)
            # Committed with the close-out, so the bot never tears Discord down for a close-out that rolled back
            queue_team_reconcile(actor, None)
            AuditLog.objects.create(
                action=EVENT_CLOSED_OUT,
                admin_user=actor,
                target_entity="event",
                target_id=event.pk,
                details={
                    "event": event.name,
                    "results": results,
                    "deleted_counts": {k: v for k, v in wiped.deleted.items() if v},
                    "total_deleted": sum(wiped.deleted.values()),
                    "ticket_counters_reset": wiped.ticket_counters_reset,
                },
            )
    return CloseOutOutcome(event, results, wiped)


def _assign_school_list(event: Event) -> None:
    EventTeamAssignment.objects.bulk_create(
        EventTeamAssignment(event=event, school_id=school_id, team_id=team_id)
        for school_id, team_id in SchoolInfo.objects.values_list("school_id", "team_id")
    )


@dataclass(frozen=True)
class SchoolSnapshot:
    """A school's current standing and scorecard."""

    standing: Standing
    scorecard: dict[str, object]


def current_snapshots(event: Event | None, standings: list[Standing] | None = None) -> dict[int, SchoolSnapshot]:
    """Each school assigned at the event (with none, on the school list) whose team is active, by id, with its
    standing and scorecard from standings (by default, computed now)."""
    holders = event.team_assignments if event is not None else SchoolInfo.objects
    return _snapshots(dict(holders.values_list("team_id", "school_id")), standings)


def _snapshots(school_by_team: dict[int, int], standings: list[Standing] | None = None) -> dict[int, SchoolSnapshot]:
    if standings is None:
        standings = compute_standings()
    peer_context = build_peer_context(standings)
    return {
        school_by_team[standing.team.pk]: SchoolSnapshot(
            standing, serialize_scorecard(build_scorecard_context(standing, standings, peer_context=peer_context))
        )
        for standing in standings
        if standing.team.pk in school_by_team
    }


@dataclass(frozen=True)
class TeamFix:
    """A team whose scores Close Out can't keep yet, and what the pages offer to fix it."""

    team_number: int
    activate: bool  # Inactive: Activate Team on its Teams page first
    enter_school: bool  # No school: enter it on its School Info page
    remove_school: bool


def _check_schools(event: Event | None, school_by_team: dict[int, int], inactive: list[int]) -> None:
    """Require an original school for scored teams; no-event recovery still requires an active school list."""
    if event is None and inactive:
        protected = set(
            Team.objects.filter(
                Q(pk__in=teams_with_scoring_evidence())
                | Exists(DiscordLink.objects.filter(team=OuterRef("pk"), is_active=True)),
                team_number__in=inactive,
            ).values_list("team_number", flat=True)
        )
        one = len(inactive) == 1
        problem = (
            f"{_team_list(inactive)} {'is' if one else 'are'} inactive but {'holds' if one else 'hold'} a school on "
            f"the list: activate {'it' if one else 'them'} with Activate Team on {'its' if one else 'their'} Teams "
            "page first."
        )
        if len(protected) < len(inactive):
            problem += " Removal is an option only without scores, grading work or linked members."
        raise CloseOutError(problem, [TeamFix(n, True, False, n not in protected) for n in inactive[:SHOWN]])
    unlisted = list(scored_teams().exclude(pk__in=school_by_team).order_by("team_number"))
    if not unlisted:
        return
    one = len(unlisted) == 1
    if not school_by_team:
        where = f"{event} has no schools on its list" if event is not None else "The school list is empty"
        problem = f"{where}, so there are no results to keep."
    else:
        numbers = _team_list([team.team_number for team in unlisted])
        problem = f"{numbers} {'has' if one else 'have'} scores but no school."
    if event is not None and event.roster_is_locked:
        raise CloseOutError(
            problem + " Keep the event open and have the event records owner reconcile the unmatched scores."
        )
    if Team.objects.filter(_with_private_records(), pk__in=[team.pk for team in unlisted]).exists():
        raise CloseOutError(problem + " Have the event roster owner reconcile slots with tickets or incident reports.")
    enter = "enter its school on its School Info page" if one else "enter each team's school on its School Info page"
    inactive_scored = any(not team.is_active for team in unlisted)
    if inactive_scored and event is not None:
        raise CloseOutError(problem + " Have the event roster owner reconcile the inactive scored slots.")
    if inactive_scored:
        activate = "it" if one else "each inactive one"
        problem += f" Activate {activate} with Activate Team on its Teams page, then {enter} first."
    else:
        problem += f" {enter[0].upper()}{enter[1:]} first."
    raise CloseOutError(
        problem, [TeamFix(team.team_number, not team.is_active, True, False) for team in unlisted[:SHOWN]]
    )


class CloseOutRosterRow(TypedDict):
    assignment_id: int | None
    school_id: int
    school: str
    team_id: int
    slot: int
    team_name: str
    active: bool
    has_card: bool


@dataclass(frozen=True)
class CloseOutCapture:
    saved: bool
    roster_unlocked: bool
    roster: list[CloseOutRosterRow]
    cards: dict[int, tuple[FinalScore, dict[str, object]]]

    @property
    def requires_roster_review(self) -> bool:
        return self.roster_unlocked and not self.saved and bool(self.cards)

    def preview(
        self,
        event: Event | None,
        warnings: list[CloseOutWarning] | None = None,
        *,
        recovery_target: Event | None = None,
    ) -> str:
        if warnings is None:
            warnings = close_out_warnings(event, self)
        payload = [
            event_revision(event) if event else None,
            event_revision(recovery_target) if recovery_target else None,
            self.saved,
            self.roster_unlocked,
            self.roster,
            [(school, self.cards[school][1]) for school in sorted(self.cards)],
            [(warning.text, warning.url_name) for warning in warnings],
        ]
        normalized = json.dumps(payload, sort_keys=True)
        return salted_hmac("close-out-preview", normalized, algorithm="sha256").hexdigest()


def close_out_capture(event: Event | None) -> CloseOutCapture:
    holders = event.team_assignments if event is not None else SchoolInfo.objects
    rows = list(
        holders.order_by("team__team_number").values_list(
            "pk",
            "school_id",
            "school__name",
            "team_id",
            "team__team_number",
            "team__team_name",
            "team__is_active",
        )
    )
    school_by_team = {row[3]: row[1] for row in rows}
    _check_schools(event, school_by_team, [row[4] for row in rows if not row[6]])
    by_school = {row[1]: row for row in rows}
    saved = list(event.results.all()) if event is not None else []
    if event is not None:
        # Finalize recorded the number of EventResult rows in their writer transaction.
        details = (
            AuditLog.objects.filter(action="event_finalized", target_entity="event", target_id=event.pk)
            .order_by("-created_at", "-pk")
            .values_list("details", flat=True)
            .first()
        )
        expected = details.get("results") if isinstance(details, dict) else None
        if type(expected) is int and expected >= 0 and expected != len(saved):
            raise CloseOutError(
                f"Finalize recorded {expected} school results, but {len(saved)} remain. "
                "Have the event results owner reconcile the saved cards. Nothing was closed out."
            )
    cards = {}
    if saved:
        try:
            for result in saved:
                row = by_school.get(result.school_id)
                if row is None or row[4] != result.team_number:
                    raise CloseOutError(
                        "A saved school and team number do not match the event roster. "
                        "Have the event roster owner reconcile the original pair."
                    )
                score = frozen_final_score(
                    result.scorecard,
                    result.version,
                    result.team_number,
                    row[5],
                    result.rank,
                    result.total_score,
                )
                cards[result.school_id] = (score, result.scorecard)
            validate_frozen_ranks(score for score, _ in cards.values())
        except ValueError as exc:
            raise CloseOutError(str(exc)) from None
    else:
        cards = {
            school: (FinalScore.from_standing(card.standing), card.scorecard)
            for school, card in _snapshots(school_by_team).items()
        }
    roster: list[CloseOutRosterRow] = [
        {
            "assignment_id": pk if event is not None else None,
            "school_id": school,
            "school": name,
            "team_id": team,
            "slot": slot,
            "team_name": team_name,
            "active": active,
            "has_card": school in cards,
        }
        for pk, school, name, team, slot, team_name, active in rows
    ]
    return CloseOutCapture(bool(saved), event is None or not event.roster_is_locked, roster, cards)


def _freeze_results(event: Event, capture: CloseOutCapture) -> int:
    if not capture.saved:
        EventResult.objects.bulk_create(
            EventResult(
                event=event,
                school_id=school,
                team_number=score.team_number,
                rank=score.rank,
                total_score=score.total,
                scorecard=card,
                version=SNAPSHOT_VERSION,
            )
            for school, (score, card) in capture.cards.items()
        )
    archive = export_all_zip_bytes(CloseOutExport([score for score, _ in capture.cards.values()], capture.roster))
    if not EventArchive.objects.filter(event=event, close_out_data__isnull=True).update(close_out_data=archive):
        EventArchive.objects.create(event=event, close_out_data=archive)
    team_ids = event.team_assignments.values("team_id")
    EventScoringEvidence.objects.create(
        event=event,
        data={
            "service_scores": list(ServiceScore.objects.filter(team_id__in=team_ids).values()),
            "service_details": list(ServiceDetail.objects.filter(team_id__in=team_ids).values()),
        },
    )
    event.is_finalized = True
    event.save(update_fields=["is_finalized", "updated_at"])
    return len(capture.cards)


# How many teams a refusal names
SHOWN = 3


def _team_list(numbers: list[int]) -> str:
    named = ", ".join(f"Team {number}" for number in numbers[:SHOWN])
    return f"{named} and {len(numbers) - SHOWN} more" if len(numbers) > SHOWN else named


def clear_leftovers_problem(stage: EventStage) -> str:
    """Why Clear leftover data can't run now, or ''. It deletes live data no open event holds: data with no scores,
    or scores once some event was closed out (before that, scores are an event that ran without an import)."""
    if stage.running:
        return _running_refusal(stage)
    if stage.event is not None:
        if stage.stage == Stage.READY:
            return f"{stage.event} is open. {stage.instruction(Action.CANCEL)} Then clear the data left over."
        return f"{stage.event} is open: its data goes when it is closed out. {stage.instruction(Action.CLOSE_OUT)}"
    if stage.stage == Stage.IDLE:
        return f"There is no leftover data to clear. {stage.next_step}"
    if stage.stage == Stage.UNRECORDED and not stage.closed_out_before:
        return f"These scores are not recorded at any event yet and no event was ever closed out. {stage.steps_left}"
    return ""


def clear_leftover_data(actor: str) -> WipedData:
    """Delete live data no open event holds, unarchived. The schedule and start message stay: they may already be
    set for the next event. Under _locked_transition, and _refusing_conflicts when a write it raced made it give up."""
    with _refusing_conflicts():
        return _clear_leftover_data(actor)


@transaction.atomic
def _clear_leftover_data(actor: str) -> WipedData:
    with _locked_transition(clear_leftovers_problem) as (config, _):
        wiped = wipe_competition_data()
        AuditLog.objects.create(
            action=LEFTOVER_DATA_CLEARED,
            admin_user=actor,
            target_entity="competition_config",
            target_id=config.pk,
            details={
                "deleted_counts": {k: v for k, v in wiped.deleted.items() if v},
                "total_deleted": sum(wiped.deleted.values()),
                "ticket_counters_reset": wiped.ticket_counters_reset,
            },
        )
    return wiped


def discord_cleanup_problem(stage: EventStage) -> str:
    """Why /competition cleanup-competition can't run now, or ''."""
    if stage.running:
        return _running_refusal(stage)
    if stage.event is not None:
        return f"{stage.event} is open: its schedule, start message and team links stay. {stage.next_step}"
    return ""


def teardown_problem(stage: EventStage, open_event_id: int | None) -> str:
    """Why a queued Discord teardown can't run now, or '': not while the competition runs, nor once the open event
    is no longer the one it was queued for (open_event_id; None, none open)."""
    if stage.running:
        return _running_refusal(stage)
    if (stage.event.pk if stage.event else None) == open_event_id:
        return ""
    if open_event_id is None:
        return f"{stage.event} was opened since, and its opening tears them down."
    return "The event it was queued for is no longer open."


def _reset_for_next_event(config: CompetitionConfig) -> int:
    """Clear the schedule, start message, Quotient box list and queued announcements (again after commit), scrub the
    start broadcasts, failing any not yet sent, and queue a status refresh. Call with the config row locked; returns
    how many announcements it deleted."""
    broadcasts = QueuedTask.objects.filter(pk__in=config.start_broadcasts)
    broadcasts.filter(status="pending").update(status="failed", error_message=START_BROADCAST_STOPPED)
    broadcasts.filter(status="processing").update(status="failed", error_message=START_BROADCAST_CUT_OFF)
    for task in broadcasts:
        task.payload = {**task.payload, "message": START_MESSAGE_SCRUBBED}
        task.error_message = task.error_message.partition("\nMessage: ")[0]
        task.save(update_fields=["payload", "error_message"])
    config.start_broadcasts = []
    config.started_this_window = False
    config.competition_start_time = None
    config.competition_end_time = None
    config.start_message = ""
    config.timer_series_enable, config.timer_series_attempt = None, 0
    config.timer_series_started = config.timer_series_schedule = None
    config.save(
        update_fields=[
            "competition_start_time",
            "competition_end_time",
            "start_message",
            "start_broadcasts",
            "started_this_window",
            "timer_series_enable",
            "timer_series_attempt",
            "timer_series_started",
            "timer_series_schedule",
            "updated_at",
        ]
    )
    QueuedTask.enqueue(CompetitionStatusChanged())
    QuotientMetadataCache.objects.all().delete()
    announcements, _ = QueuedAnnouncement.objects.all().delete()
    # Again once committed: the bot may queue one the transaction's snapshot didn't see
    transaction.on_commit(lambda: QueuedAnnouncement.objects.all().delete())
    return announcements


@dataclass(frozen=True)
class DiscordCleanupReset:
    unlinked: int
    announcements: int


@transaction.atomic
def reset_for_discord_cleanup(actor: str) -> DiscordCleanupReset:
    """The database side of /competition cleanup-competition: unlink the team members, reset for the next event and
    queue the Discord teardown, recorded in the audit log. Under _locked_transition."""
    with _locked_transition(discord_cleanup_problem) as (config, _):
        reset = DiscordCleanupReset(
            len(unlink_teams(Team.objects.all(), actor, COMPETITION_CLEANUP)), _reset_for_next_event(config)
        )
        AuditLog.objects.create(
            action="competition_cleanup_reset",
            admin_user=actor,
            target_entity="competition_config",
            target_id=config.pk,
            details={"unlinked": reset.unlinked, "queued_announcements_deleted": reset.announcements},
        )
        queue_team_reconcile(actor, None)
    return reset


def cancel_event_problem(stage: EventStage) -> str:
    """Why the open event can't be cancelled now, or ''. Only an event no team has scored: scores are closed out."""
    if stage.running:
        return _running_refusal(stage)
    if stage.event is None:
        return f"No event is open, so there is nothing to cancel. {stage.next_step}"
    if stage.archive_problem:
        return stage.archive_problem
    if stage.saved_results:
        return "This event has saved results and cannot be cancelled."
    if stage.stage != Stage.READY:
        return f"{stage.event} has scores, so it can't be cancelled. {stage.next_step}"
    return ""


def cancel_event(target: Event, actor: str) -> Event:
    """Call off an unscored event, keeping its roster if locked, and reset for the next event."""

    def problem(stage: EventStage) -> str:
        return _stale_target(target, stage) or cancel_event_problem(stage)

    with run_lock() as no_run:
        if not no_run:
            raise CloseOutError("A competition start or stop is running. Cancel when it finishes.")
        with transaction.atomic(), _locked_transition(problem) as (config, _):
            event = Event.objects.select_for_update().get(pk=target.pk)
            assignments = 0
            if not event.roster_is_locked:
                assignments, _ = event.team_assignments.all().delete()
            event.close()
            _reset_for_next_event(config)
            AuditLog.objects.create(
                action="event_cancelled",
                admin_user=actor,
                target_entity="event",
                target_id=event.pk,
                details={"event": event.name, "assignments_deleted": assignments},
            )
    return event


class EventKeptError(Exception):
    """The event, or an event in the season, is part of the season's history; the message says why."""


def event_delete_problem(event: Event) -> str:
    """Why an event must be kept as season history, or '' if it can be deleted."""
    if event.is_active:
        return f"{event} is open: the live scores and school list belong to it."
    if event.is_finalized or EventResult.objects.filter(event=event).exists():
        return f"{event} has finalized results, which are kept."
    if event.team_assignments.exists():
        return f"{event} has schools assigned to teams, which are kept as the season's history."
    if Packet.objects.sent().filter(event=event).exists():
        return f"Packets were sent for {event}; they are kept with it."
    if ScorecardAttempt.objects.filter(recipient__delivery__dispatch__event_id=event.pk).exists():
        return f"{event} has scorecard delivery attempts, which are kept with it."
    if legacy_delivered_recipients().filter(delivery__dispatch__event=event).exists():
        return f"{event} has earlier scorecard delivery receipts, which are kept with it."
    return ""


def season_delete_problem(season: Season) -> str:
    """Why the season can't be deleted (the first event it must keep), or ''."""
    for event in season.events.all():
        if problem := event_delete_problem(event):
            return f"The {season} season holds an event that is kept: {problem}"
    return ""


@transaction.atomic
def delete_event(event: Event) -> None:
    """Delete an event no history depends on. Under the school list lock, so it can't be opened or assigned
    schools meanwhile; EventKeptError says why it is kept."""
    school_list_lock()
    event = Event.objects.select_for_update().get(pk=event.pk)
    if problem := event_delete_problem(event):
        raise EventKeptError(problem)
    event.delete()


@transaction.atomic
def delete_season(season: Season) -> None:
    """Delete a season and its events when none of them is kept. Under the school list lock, like delete_event."""
    school_list_lock()
    season = Season.objects.select_for_update().get(pk=season.pk)
    if problem := season_delete_problem(season):
        raise EventKeptError(problem)
    season.delete()
