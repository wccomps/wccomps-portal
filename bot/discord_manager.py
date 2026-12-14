"""Discord channel and role management using Django ORM."""

import logging
import re
from collections.abc import Awaitable, Collection, Sequence

import discord
from asgiref.sync import sync_to_async
from discord.ext import commands
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from bot.cogs.help_panels import TicketButton, _has_button, post_ticket_panel
from bot.role_sync import sync_member_roles
from bot.utils import (
    category_chat_channel,
    find_team_category,
    find_team_role,
    org_named,
    room_judge_role_name,
    send_parts,
    team_category_name,
    team_role_name,
)
from core.models import QueuedAnnouncement, QueuedTask
from core.queued_tasks import SetupTeamInfrastructure
from core.task_queue import StepsState, TaskProgress
from core.utils import announcement as announcement_text
from team.models import Team
from ticketing.models import Ticket

logger = logging.getLogger(__name__)


async def delete_team_infrastructure(
    guild: discord.Guild, team: Team, reason: str, *, then_setup: bool = False
) -> list[str]:
    """Delete a team's category, channels and role (by ID or name); return the kinds deleted. An ID is cleared once
    its object is gone; channels_need_clearing is set while one is left (a failed channel delete is only logged).
    then_setup queues the setup in the same transaction when nothing is left and members are linked. Deleting the
    chat channel deletes its ticket threads, so their IDs are cleared too."""
    return await _teardown_team_infrastructure(guild, team, reason, then_setup=then_setup)


async def _teardown_team_infrastructure(
    guild: discord.Guild, team: Team, reason: str, *, then_setup: bool = False, gone: set[int] | None = None
) -> list[str]:
    deleted_items: list[str] = []
    category_gone = role_gone = True

    category = find_team_category(guild, team, gone if gone is not None else ())
    if category:
        chat_channel = category_chat_channel(category)
        chat_deleted = False
        for channel in category.channels:
            try:
                await channel.delete(reason=reason)
            except Exception as e:
                logger.exception(f"Failed to delete channel {channel.name}: {e}")
            else:
                chat_deleted = chat_deleted or channel == chat_channel
        if chat_deleted:
            await Ticket.objects.filter(team=team, discord_thread_id__isnull=False).aupdate(
                discord_thread_id=None, discord_ticket_message_id=None
            )

        try:
            await category.delete(reason=reason)
            deleted_items.append("category")
        except discord.NotFound:
            pass
        except Exception as e:
            category_gone = False
            logger.exception(f"Failed to delete category: {e}")
        if category_gone and gone is not None:
            gone.add(category.id)

    role = find_team_role(guild, team, gone if gone is not None else ())
    if role:
        try:
            await role.delete(reason=reason)
            deleted_items.append("role")
        except discord.NotFound:
            pass
        except Exception as e:
            role_gone = False
            logger.exception(f"Failed to delete role: {e}")
        if role_gone and gone is not None:
            gone.add(role.id)

    cleared = [
        field for field, absent in (("discord_role_id", role_gone), ("discord_category_id", category_gone)) if absent
    ]
    for field in cleared:
        setattr(team, field, None)
    team.channels_need_clearing = not (role_gone and category_gone)
    await _record_teardown(team, cleared, then_setup)

    return deleted_items


@sync_to_async
def _record_teardown(team: Team, cleared: list[str], then_setup: bool) -> None:
    with transaction.atomic():
        team.save(update_fields=[*cleared, "channels_need_clearing"])
        if then_setup and not team.channels_need_clearing and team.members.filter(is_active=True).exists():
            QueuedTask.enqueue(SetupTeamInfrastructure(team_number=team.team_number))


class TeamInfrastructureError(Exception):
    """A step of setting up a team's Discord role, category or channels failed; the message names the step."""


_TEAM_ROLE_NAME_PATTERN = re.compile(r"^Team (\d+)$")
_TEAM_CATEGORY_NAME_PATTERN = re.compile(r"^team (\d+)$", re.IGNORECASE)

_TALKS = {"read_messages": True, "send_messages": True, "connect": True, "speak": True}


def guest_role_permissions() -> dict[str, dict[str, bool]]:
    """Roles found by name that see every team category, and what they may do there."""
    roles = {
        org_named("Observers"): {"read_messages": True, "send_messages": False, "connect": False},
        "Orange Team Guest": _TALKS,
        "Black Team Guest": _TALKS,
        room_judge_role_name(): {"read_messages": True},
        org_named("Operations Team"): _TALKS,
    }
    if settings.DISCORD_SERVER_OWNER_ROLE:
        roles[settings.DISCORD_SERVER_OWNER_ROLE] = _TALKS
    return roles


type Overwrites = dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite]


class TeamRecreateState(StepsState, total=False):
    gone: list[int]


async def recreate_team_infrastructure(
    guild: discord.Guild,
    team: Team,
    reason: str,
    bot: discord.Client | None = None,
    progress: TaskProgress[TeamRecreateState] | None = None,
) -> tuple[list[str], discord.CategoryChannel]:
    """Return the kinds deleted and the rebuilt category. A queued setup retry skips completed teardown
    unless the team is marked for clearing again."""
    deleted: list[str] = []
    gone = set(progress.state.get("gone", ())) if progress else set()
    if not (progress and progress.state.get("done")) or team.channels_need_clearing:
        deleted = await _teardown_team_infrastructure(guild, team, reason, gone=gone)
        if progress:
            # The gateway may still cache deleted roles and categories on the next attempt.
            progress.state["gone"] = sorted(gone)
            progress.state["done"] = int(not team.channels_need_clearing)
            await progress.saved()
    category = await setup_team_infrastructure(guild, team, bot=bot, gone=gone)
    if category is None:
        raise TeamInfrastructureError(f"Could not delete team {team.team_number}'s old role or category")
    return deleted, category


async def setup_team_infrastructure(
    guild: discord.Guild, team: Team, bot: discord.Client | None = None, *, gone: Collection[int] = ()
) -> discord.CategoryChannel | None:
    """Give a team its role and its category with chat and voice channels, reusing what exists (never the IDs in
    gone) and recording each ID once created; then deliver its queued announcements and sync its members' roles.

    When a reused category had no team role entry, it and each of its channels without one get one; no other entry
    is touched. Refused while channels_need_clearing: the old ones would be reused. Raises TeamInfrastructureError
    naming the step that failed."""
    team_number = team.team_number
    if team.channels_need_clearing:
        logger.info(f"Team {team_number} is set up once its old role and category are removed")
        return None

    async def step[T](what: str, work: Awaitable[T]) -> T:
        try:
            return await work
        except discord.HTTPException as e:
            raise TeamInfrastructureError(f"Could not {what} for team {team_number}: {e}") from e

    role = find_team_role(guild, team, gone)
    if role is None:
        role = await step("create the role", _create_role(guild, team_number))
    await _record(team, discord_role_id=role.id)
    await step("position the role", _place(role, guild.roles, _TEAM_ROLE_NAME_PATTERN, team_number))

    overwrites = _category_overwrites(guild, role)
    category = find_team_category(guild, team, gone)
    if category is None:
        category = await step(
            "create the category",
            guild.create_category(
                name=team_category_name(team_number), overwrites=overwrites, reason=org_named("team category")
            ),
        )
    elif role not in category.overwrites and role != guild.default_role:
        # Channels first (Discord doesn't sync them from the category), so a retry redoes a failed one
        for channel in category.channels:
            if isinstance(channel, discord.TextChannel | discord.VoiceChannel) and role not in channel.overwrites:
                await step(
                    f"set {channel.name}'s permissions", channel.set_permissions(role, overwrite=overwrites[role])
                )
        await step("set the category's permissions", category.set_permissions(role, overwrite=overwrites[role]))
    await _record(team, discord_category_id=category.id)
    await step("position the category", _place(category, guild.categories, _TEAM_CATEGORY_NAME_PATTERN, team_number))

    chat_channel = category_chat_channel(category)
    if not chat_channel:
        chat_channel = await step(
            "create the chat channel",
            category.create_text_channel(f"team{team_number:02d}-chat", reason=org_named("team text channel")),
        )
    await step("post the ticket panel", _post_ticket_panel(bot, team_number, chat_channel))
    if not any(isinstance(c, discord.VoiceChannel) for c in category.channels):
        await step(
            "create the voice channel",
            category.create_voice_channel(f"team{team_number:02d}-voice", reason=org_named("team voice channel")),
        )
    logger.info(f"Set up infrastructure for {team.team_name}")

    await _deliver_queued_announcements(team, chat_channel)

    if team.is_active:
        async for link in team.members.filter(is_active=True):
            member = guild.get_member(link.discord_id)
            if member:
                await sync_member_roles(guild, member)

    return category


async def _record(team: Team, **ids: int) -> None:
    changed = [name for name, value in ids.items() if getattr(team, name) != value]
    for name in changed:
        setattr(team, name, ids[name])
    if changed:
        await team.asave(update_fields=changed)


async def _create_role(guild: discord.Guild, team_number: int) -> discord.Role:
    template_role = discord.utils.get(guild.roles, name=team_role_name(1))
    role = await guild.create_role(
        name=team_role_name(team_number),
        color=template_role.color if template_role else discord.Color.default(),
        mentionable=True,
        reason=org_named("team role"),
    )
    logger.info(f"Created role {role.name}")
    return role


async def _place(
    item: discord.Role | discord.CategoryChannel,
    siblings: Sequence[discord.Role] | Sequence[discord.CategoryChannel],
    pattern: re.Pattern[str],
    team_number: int,
) -> None:
    """Move a team role or category after the closest lower numbered team's, else before the lowest one, unless it is
    there already."""
    numbered = sorted(
        [(int(match.group(1)), s) for s in siblings if s.id != item.id and (match := pattern.match(s.name))],
        key=lambda pair: pair[0],
    )
    lower = [s for number, s in numbered if number < team_number]
    if lower:
        if item.position != lower[-1].position + 1:
            await item.edit(position=lower[-1].position + 1)
    elif numbered and item.position != numbered[0][1].position - 1:
        await item.edit(position=numbered[0][1].position)


def _category_overwrites(guild: discord.Guild, role: discord.Role) -> Overwrites:
    overwrites: Overwrites = {
        guild.default_role: discord.PermissionOverwrite(read_messages=False, send_messages=False, connect=False),
        role: discord.PermissionOverwrite(
            read_messages=True,
            send_messages=True,
            connect=True,
            speak=True,
            embed_links=True,
            attach_files=True,
        ),
    }
    by_id = [
        (settings.WHITETEAM_ROLE_ID, {"read_messages": True, "connect": True}),
        (settings.ORANGETEAM_ROLE_ID, _TALKS),
    ]
    for role_id, permissions in by_id:
        staff_role = guild.get_role(role_id)
        if staff_role and staff_role not in (guild.default_role, role):
            overwrites[staff_role] = discord.PermissionOverwrite(**permissions)
    for name, permissions in guest_role_permissions().items():
        if guest_role := discord.utils.get(guild.roles, name=name):
            overwrites[guest_role] = discord.PermissionOverwrite(**permissions)
    return overwrites


async def _post_ticket_panel(bot: discord.Client | None, team_number: int, chat_channel: discord.TextChannel) -> None:
    """Post the team's ticket panel unless the bot's is among the chat channel's first messages."""
    if not isinstance(bot, commands.Bot):
        logger.warning(f"No ticket panel posted to team {team_number}'s channel: the setup was given no bot")
        return
    async for message in chat_channel.history(limit=50, oldest_first=True):
        if message.author == bot.user and _has_button(message, TicketButton.CUSTOM_ID):
            return
    await post_ticket_panel(bot, chat_channel)
    logger.info(f"Posted ticket panel to team {team_number} channel")


async def _deliver_queued_announcements(team: Team, channel: discord.TextChannel) -> None:
    announcements = [
        a async for a in QueuedAnnouncement.objects.filter(team=team, delivered_at__isnull=True).order_by("created_at")
    ]
    delivered = 0
    for queued in announcements:
        try:
            # No queued task runs this delivery: one that fails partway is sent whole again at the next setup
            progress = TaskProgress.in_memory(StepsState())
            await send_parts(channel, announcement_text(queued.sender_name, queued.message), progress=progress)
            queued.delivered_at = timezone.now()
            await queued.asave()
            delivered += 1
        except Exception as e:
            logger.warning(f"Failed to deliver queued announcement {queued.id}: {e}")
    if delivered:
        logger.info(f"Delivered {delivered} queued announcement(s) to team {team.team_number}")
