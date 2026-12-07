"""Ticket lifecycle: every claim, assignment, unclaim, resolve, cancel, reopen and point adjustment goes through here.

Each function locks the ticket row, checks the move against TRANSITIONS, applies it, writes the
TicketHistory entry and queues the Discord side effects in the same transaction: a
post_ticket_update task (the thread message, which also refreshes the dashboard) and, when someone
is given the ticket, an add_user_to_thread task. Callers add no history or Discord tasks of their own.

Each returns (ticket, None) or (None, error_message) and has an 'a'-prefixed async variant for the bot.
"""

from datetime import timedelta

from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone
from registration.locks import SCHOOL_LIST_BUSY, try_school_list_read_lock
from registration.models import Event

from core.auth_utils import has_permission
from core.models import QueuedTask
from core.queued_tasks import AddUserToThread, PostTicketUpdate
from team.models import DiscordLink
from ticketing.models import Ticket, TicketCategory, TicketHistory
from ticketing.utils import _make_async, get_user_for_ticket

# How long a resolved or cancelled ticket's Discord thread stays open before the bot archives it.
THREAD_ARCHIVE_DELAY = timedelta(seconds=60)


# action -> (statuses it may be applied to, refusal formatted with the current status)
TRANSITIONS: dict[str, tuple[frozenset[str], str]] = {
    "claim": (frozenset({Ticket.STATUS_OPEN}), "This ticket is already {status}."),
    "unclaim": (frozenset({Ticket.STATUS_CLAIMED}), "Cannot unclaim ticket with status: {status}."),
    "reassign": (
        frozenset({Ticket.STATUS_CLAIMED, Ticket.STATUS_RESOLVED, Ticket.STATUS_CANCELLED}),
        "Cannot reassign ticket with status: {status}.",
    ),
    "recategorize": (
        frozenset({Ticket.STATUS_OPEN, Ticket.STATUS_CLAIMED}),
        "Cannot change category of ticket with status: {status}.",
    ),
    "resolve": (frozenset({Ticket.STATUS_OPEN, Ticket.STATUS_CLAIMED}), "Cannot resolve ticket with status: {status}."),
    "cancel": (frozenset({Ticket.STATUS_OPEN, Ticket.STATUS_CLAIMED}), "Cannot cancel ticket with status: {status}."),
    "reopen": (
        frozenset({Ticket.STATUS_RESOLVED, Ticket.STATUS_CANCELLED}),
        "Cannot reopen ticket with status: {status}.",
    ),
    "adjust_points": (
        frozenset({Ticket.STATUS_RESOLVED}),
        "Cannot adjust points of ticket with status: {status}.",
    ),
}


def refusal(ticket: Ticket, action: str) -> str | None:
    """Why `action` can't be applied to the ticket in its current status, or None if it can."""
    sources, message = TRANSITIONS[action]
    if ticket.status not in sources:
        return message.format(status=ticket.status)
    if action == "reopen" and ticket.is_approved:
        return "Cannot reopen an approved ticket."
    return None


# action -> how the assignee refusal names it
HELD_ACTIONS = {
    "resolve": "resolve",
    "unclaim": "unclaim",
    "recategorize": "change the category of",
    "reassign": "reassign",
    "reopen": "reopen",
    "adjust_points": "adjust the points of",
}


def assignee_refusal(ticket: Ticket, actor: User | None, action: str) -> str | None:
    """Why the actor may not take `action` on the ticket as its holder stands, or None if they may."""
    if actor is not None and has_permission(actor, "ticketing_admin"):
        return None
    if action == "adjust_points" and ticket.is_approved:
        return "Cannot adjust points of an approved ticket."
    holder = ticket.assigned_to
    if holder is None:
        return None if action in ("reassign", "reopen", "adjust_points") else "Claim this ticket first."
    if actor is not None and holder.pk == actor.pk:
        return None
    return f"{holder.username} holds this ticket: only they or a ticketing admin can {HELD_ACTIONS[action]} it."


def _lock(ticket_id: int) -> Ticket | None:
    return (
        Ticket.objects.select_for_update(of=("self",))
        .select_related("team", "assigned_to", "category")
        .filter(id=ticket_id)
        .first()
    )


def _record(
    ticket: Ticket,
    action: str,
    actor: User | None,
    actor_username: str,
    details: dict[str, object],
    *,
    announce_as: str | None = None,
    assignee: str = "",
    resolution_notes: str = "",
    points_charged: int = 0,
    reason: str = "",
) -> None:
    """Write the history entry and queue the thread update (posted as `announce_as` if given)."""
    TicketHistory.objects.create(ticket=ticket, action=action, actor=actor, details=details)
    QueuedTask.enqueue(
        PostTicketUpdate(
            ticket_id=ticket.id,
            action=announce_as or action,
            actor=actor_username,
            assignee=assignee,
            resolution_notes=resolution_notes,
            points_charged=points_charged,
            reason=reason,
        )
    )


def _invite(ticket: Ticket, assignee: User, discord_id: int | None) -> None:
    """Queue adding the assignee to the ticket's thread; with no thread the bot adds them when it makes one."""
    if not ticket.discord_thread_id:
        return
    if discord_id is None:
        link = DiscordLink.objects.filter(user=assignee, is_active=True).first()
        discord_id = link.discord_id if link else None
    if discord_id:
        QueuedTask.enqueue(
            AddUserToThread(ticket_id=ticket.id, discord_id=discord_id, thread_id=ticket.discord_thread_id)
        )


def _give(
    ticket: Ticket,
    action: str,
    announce_as: str | None,
    actor_username: str,
    discord_id: int | None,
    discord_username: str | None,
    user: User | None,
    actor: User | None = None,
) -> tuple[Ticket | None, str | None]:
    """Apply a claim or reassign transition to a locked ticket, for the user behind `user` or `discord_id`; a
    reassign is the actor's to make (assignee_refusal)."""
    if error := refusal(ticket, action):
        return None, error
    if action == "reassign" and (error := assignee_refusal(ticket, actor, "reassign")):
        return None, error

    assignee = get_user_for_ticket(discord_id=discord_id, user=user)
    if not assignee:
        return None, "Could not find a valid user to assign."
    if not has_permission(assignee, "ticketing_support"):
        return None, f"{assignee.username} can't be given tickets: they aren't ticketing staff."

    if action == "claim":
        ticket.status = Ticket.STATUS_CLAIMED
        history_action = "claimed"
        details: dict[str, object] = {
            "claimed_by": actor_username,
            "discord_username": discord_username,
            "authentik_username": assignee.username,
        }
    else:
        history_action = "reassigned"
        details = {
            "reassigned_by": actor_username,
            "previous_assignee": ticket.assigned_to.username if ticket.assigned_to else None,
            "new_assignee": assignee.username,
        }
    ticket.assigned_to = assignee
    ticket.assigned_at = timezone.now()
    ticket.save()

    _record(
        ticket, history_action, assignee, actor_username, details, announce_as=announce_as, assignee=assignee.username
    )
    _invite(ticket, assignee, discord_id)
    return ticket, None


def claim_ticket(
    ticket_id: int,
    actor_username: str,
    discord_id: int | None = None,
    discord_username: str | None = None,
    user: User | None = None,
) -> tuple[Ticket | None, str | None]:
    """Claim an open ticket for the actor, identified by `user` or `discord_id`."""
    with transaction.atomic():
        ticket = _lock(ticket_id)
        if not ticket:
            return None, "Ticket not found."
        return _give(ticket, "claim", None, actor_username, discord_id, discord_username, user)


aclaim_ticket = _make_async(claim_ticket)


def assign_ticket(
    ticket_id: int,
    actor_username: str,
    discord_id: int | None = None,
    discord_username: str | None = None,
    user: User | None = None,
    actor: User | None = None,
    actor_discord_id: int | None = None,
) -> tuple[Ticket | None, str | None]:
    """Give a ticket to someone else (`user` or `discord_id`): an open one is claimed on their behalf; a claimed,
    resolved or cancelled one changes only its assignee (status, points and resolution are untouched), and only its
    assignee or a ticketing admin (`actor` or `actor_discord_id`) gives it away."""
    with transaction.atomic():
        ticket = _lock(ticket_id)
        if not ticket:
            return None, "Ticket not found."
        action = "claim" if ticket.status == Ticket.STATUS_OPEN else "reassign"
        by = get_user_for_ticket(discord_id=actor_discord_id, user=actor)
        return _give(ticket, action, "assigned", actor_username, discord_id, discord_username, user, by)


aassign_ticket = _make_async(assign_ticket)


def unclaim_ticket(
    ticket_id: int,
    actor_username: str,
    user: User | None = None,
    discord_id: int | None = None,
) -> tuple[Ticket | None, str | None]:
    """Put a claimed ticket back in the open queue: its assignee or a ticketing admin (`user` or `discord_id`)."""
    with transaction.atomic():
        ticket = _lock(ticket_id)
        if not ticket:
            return None, "Ticket not found."
        if error := refusal(ticket, "unclaim"):
            return None, error
        actor = get_user_for_ticket(discord_id=discord_id, user=user)
        if error := assignee_refusal(ticket, actor, "unclaim"):
            return None, error

        ticket.status = Ticket.STATUS_OPEN
        ticket.assigned_to = None
        ticket.assigned_at = None
        ticket.save()

        _record(ticket, "unclaimed", actor, actor_username, {"unclaimed_by": actor_username})
        return ticket, None


aunclaim_ticket = _make_async(unclaim_ticket)


def resolve_ticket(
    ticket_id: int,
    actor_username: str,
    resolution_notes: str = "",
    points_override: int | None = None,
    discord_id: int | None = None,
    discord_username: str | None = None,
    user: User | None = None,
) -> tuple[Ticket | None, str | None]:
    """Resolve a ticket, charging the category's points or `points_override` (required for
    variable-point categories), and schedule its thread for archiving."""
    with transaction.atomic():
        if not try_school_list_read_lock():
            return None, SCHOOL_LIST_BUSY
        ticket = _lock(ticket_id)
        if not ticket:
            return None, "Ticket not found."
        if error := refusal(ticket, "resolve"):
            return None, error
        resolver = get_user_for_ticket(discord_id=discord_id, user=user)
        if error := assignee_refusal(ticket, resolver, "resolve"):
            return None, error

        category = ticket.category
        variable_points = bool(category and category.variable_points)
        if points_override is not None:
            if variable_points and category:
                if points_override < category.min_points:
                    return None, f"Point value must be at least {category.min_points}."
                if category.max_points and points_override > category.max_points:
                    return None, f"Point value must be at most {category.max_points}."
            point_penalty = points_override
        elif variable_points:
            return None, "This category requires an explicit point value."
        else:
            point_penalty = category.points if category else 0

        if (
            ticket.is_approved
            and point_penalty
            and point_penalty != ticket.points_charged
            and (error := unassigned_charge_problem(ticket.team_id, ticket.ticket_number))
        ):
            return None, error

        ticket.status = Ticket.STATUS_RESOLVED
        ticket.resolved_at = timezone.now()
        ticket.resolved_by = resolver
        ticket.resolution_notes = resolution_notes
        ticket.points_charged = point_penalty
        if not ticket.assigned_to and resolver:
            ticket.assigned_to = resolver
        ticket.thread_archive_scheduled_at = timezone.now() + THREAD_ARCHIVE_DELAY
        ticket.save()

        _record(
            ticket,
            "resolved",
            resolver,
            actor_username,
            {
                "resolved_by": actor_username,
                "discord_username": discord_username,
                "authentik_username": resolver.username if resolver else None,
                "notes": resolution_notes,
                "point_penalty": point_penalty,
            },
            resolution_notes=resolution_notes,
            points_charged=point_penalty,
        )
        return ticket, None


aresolve_ticket = _make_async(resolve_ticket)


def cancel_ticket(
    ticket_id: int,
    actor_username: str,
    user: User | None = None,
    reason: str = "",
    staff: bool = False,
) -> tuple[Ticket | None, str | None]:
    """Cancel a ticket with no point penalty and schedule its thread for archiving.

    Teams cancel only open tickets; staff (``staff=True``) may also cancel claimed ones.
    ``reason`` becomes the resolution notes (default "Cancelled by <actor>").
    """
    with transaction.atomic():
        ticket = _lock(ticket_id)
        if not ticket:
            return None, "Ticket not found."
        if error := refusal(ticket, "cancel"):
            return None, error
        if ticket.status == Ticket.STATUS_CLAIMED and not staff:
            return None, "Claimed tickets can only be cancelled by ticketing staff."

        ticket.status = Ticket.STATUS_CANCELLED
        ticket.resolved_at = timezone.now()
        ticket.resolution_notes = reason or f"Cancelled by {actor_username}"
        ticket.points_charged = 0
        ticket.thread_archive_scheduled_at = timezone.now() + THREAD_ARCHIVE_DELAY
        ticket.save()

        _record(ticket, "cancelled", user, actor_username, {"cancelled_by": actor_username, "reason": reason})
        return ticket, None


acancel_ticket = _make_async(cancel_ticket)


def reopen_ticket(
    ticket_id: int,
    actor_username: str,
    reopen_reason: str = "",
    user: User | None = None,
    discord_id: int | None = None,
) -> tuple[Ticket | None, str | None]:
    """Reopen a resolved or cancelled ticket, unassigned, refunding its points until it is resolved again."""
    with transaction.atomic():
        ticket = _lock(ticket_id)
        if not ticket:
            return None, "Ticket not found."
        if error := refusal(ticket, "reopen"):
            return None, error
        actor = get_user_for_ticket(discord_id=discord_id, user=user)
        if error := assignee_refusal(ticket, actor, "reopen"):
            return None, error

        old_assignee = ticket.assigned_to
        refunded_points = ticket.points_charged

        ticket.status = Ticket.STATUS_OPEN
        ticket.assigned_to = None
        ticket.resolved_at = None
        ticket.resolved_by = None
        ticket.resolution_notes = ""
        ticket.points_charged = 0
        ticket.thread_archive_scheduled_at = None
        ticket.save(
            update_fields=[
                "status",
                "assigned_to",
                "resolved_at",
                "resolved_by",
                "resolution_notes",
                "points_charged",
                "thread_archive_scheduled_at",
                "updated_at",
            ]
        )

        details: dict[str, object] = {"reopened_by": actor_username, "refunded_points": refunded_points}
        if old_assignee:
            details["previous_assignee"] = old_assignee.username
        if reopen_reason:
            details["reason"] = reopen_reason

        _record(ticket, "reopened", actor, actor_username, details, reason=reopen_reason)
        return ticket, None


areopen_ticket = _make_async(reopen_ticket)


def unassigned_charge_problem(team_id: int, ticket_number: str) -> str | None:
    """Call under the school-list lock before making a nonzero charge count."""
    if (
        Event.objects.filter(is_active=True)
        .exclude(roster_state=Event.RosterState.SETUP)
        .exclude(team_assignments__team_id=team_id)
        .exists()
    ):
        return f"Cannot charge ticket {ticket_number}: its team slot has no school in the locked event roster."
    return None


def adjust_ticket_points(
    ticket_id: int,
    points_charged: int,
    actor_username: str,
    reason: str = "",
    user: User | None = None,
) -> tuple[Ticket | None, str | None]:
    with transaction.atomic():
        if not try_school_list_read_lock():
            return None, SCHOOL_LIST_BUSY
        ticket = _lock(ticket_id)
        if not ticket:
            return None, "Ticket not found."
        if error := refusal(ticket, "adjust_points"):
            return None, error
        if error := assignee_refusal(ticket, user, "adjust_points"):
            return None, error
        if points_charged < 0:
            return None, "Point value cannot be negative."

        old_points = ticket.points_charged
        if old_points == points_charged:
            return None, f"Ticket {ticket.ticket_number} already has {points_charged} points charged."
        if (
            ticket.is_approved
            and points_charged
            and (error := unassigned_charge_problem(ticket.team_id, ticket.ticket_number))
        ):
            return None, error
        ticket.points_charged = points_charged
        ticket.save(update_fields=["points_charged", "updated_at"])

        details: dict[str, object] = {
            "adjusted_by": actor_username,
            "old_points": old_points,
            "points_charged": points_charged,
        }
        if reason:
            details["reason"] = reason

        _record(
            ticket,
            "points_adjusted",
            user,
            actor_username,
            details,
            points_charged=points_charged,
            reason=reason,
        )
        return ticket, None


def change_ticket_category_atomic(
    ticket_id: int,
    new_category_id: int,
    actor_username: str,
    user: User | None = None,
    discord_id: int | None = None,
) -> tuple[Ticket | None, str | None]:
    """Move a ticket to another category atomically, recording both categories' names and points. Only its assignee
    or a ticketing admin (`user` or `discord_id`) does (ticketing.lifecycle.assignee_refusal)."""
    with transaction.atomic():
        if not try_school_list_read_lock():
            return None, SCHOOL_LIST_BUSY
        ticket = _lock(ticket_id)
        if not ticket:
            return None, "Ticket not found."
        if error := refusal(ticket, "recategorize"):
            return None, error
        user = get_user_for_ticket(discord_id=discord_id, user=user)
        if error := assignee_refusal(ticket, user, "recategorize"):
            return None, error

        new_category = TicketCategory.objects.filter(pk=new_category_id).first()
        if new_category is None:
            return None, "Invalid category."

        old_category_id = ticket.category_id
        if old_category_id == new_category_id:
            return None, f"Ticket {ticket.ticket_number} is already in that category."
        old_category = ticket.category
        if (
            ticket.is_approved
            and new_category.points
            and new_category.points != ticket.points_charged
            and (error := unassigned_charge_problem(ticket.team_id, ticket.ticket_number))
        ):
            return None, error

        ticket.category = new_category
        ticket.points_charged = new_category.points
        ticket.save(update_fields=["category", "points_charged", "updated_at"])

        details: dict[str, object] = {
            "changed_by": actor_username,
            "old_category": old_category_id,
            "old_category_name": old_category.display_name if old_category else "Unknown",
            "new_category": new_category_id,
            "new_category_name": new_category.display_name,
            "old_points": old_category.points if old_category else 0,
            "new_points": new_category.points,
        }
        _record(ticket, "category_changed", user, actor_username, details)
        return ticket, None


achange_ticket_category_atomic = _make_async(change_ticket_category_atomic)
