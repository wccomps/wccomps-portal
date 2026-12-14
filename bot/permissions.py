"""Permission checks for Discord bot commands.

A Discord user holds the permissions of the portal account their active DiscordLink points at, decided by
core.auth_utils.groups_grant as on the web. Team commands need more: an enabled seat on the team (DiscordLink.seat).
"""

from typing import NamedTuple

import discord
from asgiref.sync import sync_to_async
from discord.app_commands.commands import Check
from django.db import transaction
from django.db.models import QuerySet
from registration.locks import SCHOOL_LIST_BUSY, try_school_list_read_lock
from registration.models import Event, EventTeamAssignment

from core.auth_utils import groups_grant, permission_groups_of
from core.permission_constants import PERMISSION_MAP
from team.models import DiscordLink, SchoolInfo, Seat, Team
from ticketing.access import TICKET_STAFF, ticket_open_to
from ticketing.models import Ticket


def _active_links(discord_id: int) -> QuerySet[DiscordLink]:
    return DiscordLink.objects.select_related("user__usergroups", "team").filter(discord_id=discord_id, is_active=True)


def _enabled_seat(link: DiscordLink | None) -> Seat | None:
    seat = link.seat() if link else None
    return seat if seat and seat.enabled else None


@sync_to_async
def has_permission(discord_id: int, permission: str) -> bool:
    link = _active_links(discord_id).first()
    return link is not None and groups_grant(permission_groups_of(link.user), permission)


def permission_check(permission: str) -> Check:
    """An app_commands.check passing users whose groups grant `permission`; everyone else is told which groups do."""
    title = permission.replace("_", " ").capitalize()
    groups = ", ".join(f"`{group}`" for group in PERMISSION_MAP[permission])

    async def check(interaction: discord.Interaction) -> bool:
        if await has_permission(interaction.user.id, permission):
            return True
        await interaction.response.send_message(
            f"{title} permissions required.\n\n"
            f"You need one of these Authentik groups: {groups}.\n"
            "If you have one, link your account with `/link`.",
            ephemeral=True,
        )
        return False

    return check


NOT_ON_A_TEAM = (
    "Blue Team membership required.\n\n"
    "You must be linked to a competition team to use this command.\n"
    "Use `/link` to connect your Discord account to your team."
)
ACCOUNT_DISABLED = "Your team's account is disabled right now, so team commands are closed until it is enabled again."


class TeamBinding(NamedTuple):
    link_id: int
    team_id: int
    event_id: int | None
    school_id: int | None


SUBMISSION_BINDING = "team_submission_binding"


def _school_assignment(team: Team) -> tuple[int | None, int | None]:
    event_id = Event.objects.filter(is_active=True).values_list("pk", flat=True).first()
    if event_id is None:
        school_id = SchoolInfo.objects.filter(team=team).values_list("school_id", flat=True).first()
    else:
        school_id = (
            EventTeamAssignment.objects.filter(event_id=event_id, team=team).values_list("school_id", flat=True).first()
        )
    return event_id, school_id


def _team_seat(link: DiscordLink | None) -> tuple[DiscordLink, Seat] | str:
    if link is None or (seat := link.seat()) is None:
        return NOT_ON_A_TEAM
    if not seat.enabled:
        return ACCOUNT_DISABLED
    return link, seat


def team_submission(discord_id: int, expected: TeamBinding | None = None) -> Seat | str:
    """Authorize in the writer's transaction. If a command checked earlier, require that same school and seat."""
    if not try_school_list_read_lock():
        return SCHOOL_LIST_BUSY
    links = _active_links(discord_id)
    candidate = links.values_list("pk", "team_id").first()
    if candidate is None or candidate[1] is None:
        return NOT_ON_A_TEAM
    link_id, team_id = candidate
    # Order with team resets and relinks; a direct unlink can still win before the link lock.
    Team.objects.filter(pk=team_id).lock()
    link = links.select_for_update(of=("self",)).filter(pk=link_id, team_id=team_id).first()
    current = _team_seat(link)
    if isinstance(current, str):
        return current
    link, seat = current
    if expected is not None and (
        link.pk != expected.link_id
        or seat.team.pk != expected.team_id
        or _school_assignment(seat.team) != (expected.event_id, expected.school_id)
    ):
        return "Your team assignment changed while submitting. Check your team before trying again."
    return seat


@sync_to_async
@transaction.atomic
def _checked_team_binding(discord_id: int) -> TeamBinding | str:
    if not try_school_list_read_lock():
        return SCHOOL_LIST_BUSY
    current = _team_seat(_active_links(discord_id).first())
    if isinstance(current, str):
        return current
    link, seat = current
    return TeamBinding(link.pk, seat.team.pk, *_school_assignment(seat.team))


async def check_team_member(interaction: discord.Interaction) -> bool:
    """Read-only team commands need a current seat but no binding for a later write."""
    current = _team_seat(await _active_links(interaction.user.id).afirst())
    if isinstance(current, str):
        await interaction.response.send_message(current, ephemeral=True)
        return False
    return True


async def check_blue_team(interaction: discord.Interaction) -> bool:
    binding = await _checked_team_binding(interaction.user.id)
    if isinstance(binding, str):
        await interaction.response.send_message(binding, ephemeral=True)
        return False
    interaction.extras[SUBMISSION_BINDING] = binding
    return True


@sync_to_async
def ticket_access(discord_id: int) -> tuple[bool, Team | None]:
    """Whether the linked account is ticket staff, and the team of its enabled seat, from one read of the link."""
    link = _active_links(discord_id).first()
    if link is None:
        return False, None
    seat = _enabled_seat(link)
    return groups_grant(permission_groups_of(link.user), TICKET_STAFF), seat.team if seat else None


async def may_write_to_ticket(ticket: Ticket, discord_id: int) -> bool:
    """ticketing.access.ticket_open_to for a Discord user, whose team is their link's enabled seat."""
    staff, team = await ticket_access(discord_id)
    return ticket_open_to(ticket, staff=staff, team=team)
