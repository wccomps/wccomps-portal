"""Admin commands for team management."""

import asyncio
import logging
import re
from collections.abc import Iterable
from typing import cast

import discord
from asgiref.sync import sync_to_async
from discord import app_commands
from discord.ext import commands

from bot.discord_manager import delete_team_infrastructure
from bot.permissions import permission_check
from bot.role_sync import sync_member_roles
from bot.utils import (
    DISCORD_EMBED_DESCRIPTION_CHAR_LIMIT,
    DISCORD_EMBED_FIELD_CHAR_LIMIT,
    add_field,
    find_team,
    fit_lines,
    log_to_ops_channel,
    send_lines,
)
from core.authentik_utils import Changed, Refused, parse_team_range, reset_team
from core.models import AuditLog, CompetitionConfig, QueuedTask
from core.queued_tasks import SetupTeamInfrastructure
from core.services.linking import ADMIN_UNLINK, TEAM_REMOVED, unlink_discord_links, unlink_teams
from core.team_accounts import SEVERAL_ACCOUNTS
from core.utils import run_blocking, shorten
from team.models import MAX_TEAMS, DiscordLink, Team, UnassignedActivationError

logger = logging.getLogger(__name__)

_RECREATE_WAIT_SECONDS = 300


async def _recreate_results(task_ids: Iterable[int]) -> dict[int, QueuedTask]:
    """Wait for final outcomes without cancelling any queued work when the interaction stops waiting."""
    pending = set(task_ids)
    finished = {}
    try:
        async with asyncio.timeout(_RECREATE_WAIT_SECONDS):
            while pending:
                async for task in QueuedTask.objects.filter(pk__in=pending, status__in=("completed", "failed")):
                    finished[task.pk] = task
                    pending.remove(task.pk)
                if pending:
                    await asyncio.sleep(1)
    except TimeoutError:
        pass
    return finished


class AdminTeamsCog(commands.Cog):
    """Admin commands for team management."""

    teams_group = app_commands.Group(name="teams", description="Team management commands")

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @teams_group.command(name="list", description="[ADMIN] List all teams with status")
    @app_commands.check(permission_check("admin"))
    async def admin_teams(self, interaction: discord.Interaction) -> None:
        """List all teams with member counts."""
        teams = [team async for team in Team.objects.with_active_member_count()]
        max_members = (await sync_to_async(CompetitionConfig.get_config)()).max_team_members
        team_statuses = [
            f"#{team.team_number:02d} {team.team_name}: {team.get_member_count()}/{max_members} members"
            for team in teams
        ]

        embed = discord.Embed(
            title=f"Team Status ({len(team_statuses)} teams)",
            description=fit_lines(team_statuses, DISCORD_EMBED_DESCRIPTION_CHAR_LIMIT) or "No teams",
            color=discord.Color.blue(),
        )

        await interaction.response.send_message(embed=embed, ephemeral=True)

    @teams_group.command(name="info", description="[ADMIN] Get detailed info about a specific team")
    @app_commands.describe(team_number=f"Team number (1-{MAX_TEAMS})")
    @app_commands.check(permission_check("admin"))
    async def admin_team_info(self, interaction: discord.Interaction, team_number: int) -> None:
        """Get detailed information about a team."""
        team = await find_team(team_number)
        if isinstance(team, str):
            await interaction.response.send_message(team, ephemeral=True)
            return

        member_count = await team.members.filter(is_active=True).acount()
        max_members = (await sync_to_async(CompetitionConfig.get_config)()).max_team_members
        members = [m async for m in team.members.filter(is_active=True).select_related("user").order_by("linked_at")]

        embed = discord.Embed(title=f"{team.team_name} Details", color=discord.Color.blue())
        embed.add_field(name="Team Number", value=f"#{team.team_number}", inline=True)
        embed.add_field(name="Members", value=f"{member_count}/{max_members}", inline=True)
        add_field(embed, "Authentik Group", team.authentik_group or "(none)")

        if members:
            member_lines = [
                f"• {shorten(m.discord_username, 40)} (ID: {m.discord_id}), via `{shorten(m.user.username, 40)}`"
                for m in members
            ]
            add_field(embed, "Team Members", fit_lines(member_lines, DISCORD_EMBED_FIELD_CHAR_LIMIT))

        await interaction.response.send_message(embed=embed, ephemeral=True)

    @teams_group.command(
        name="unlink",
        description="[ADMIN] Unlink one or more Discord users from their teams",
    )
    @app_commands.describe(users="User mention(s), ID(s), or space-separated list of multiple users")
    @app_commands.check(permission_check("admin"))
    async def admin_unlink(self, interaction: discord.Interaction, users: str) -> None:
        """Unlink one or more Discord users from their teams."""
        await interaction.response.defer(ephemeral=True)

        if not interaction.guild:
            await interaction.followup.send("This command must be used in a guild", ephemeral=True)
            return

        user_ids = []
        # Match Discord user mentions <@123456789> or <@!123456789> or raw IDs
        mention_pattern = r"<@!?(\d+)>|\b(\d{17,20})\b"
        matches = re.findall(mention_pattern, users)
        for match in matches:
            # match is a tuple of groups, get the non-empty one
            user_id = int(match[0] if match[0] else match[1])
            user_ids.append(user_id)

        if not user_ids:
            await interaction.followup.send(
                "No valid user mentions or IDs found. Please provide user mention(s) or ID(s).",
                ephemeral=True,
            )
            return

        user_ids = list(set(user_ids))

        results = []
        success_count = 0
        error_count = 0

        for user_id in user_ids:
            try:
                member = interaction.guild.get_member(user_id)
                user_display = member.mention if member else f"User ID {user_id}"

                links = DiscordLink.objects.filter(discord_id=user_id, is_active=True)
                ended = await sync_to_async(unlink_discord_links)(
                    links.filter(team__isnull=False), str(interaction.user), ADMIN_UNLINK
                )
                if not ended:
                    why = "the link has no team" if await links.aexists() else "not linked to any team"
                    results.append(f"{user_display}: {why}")
                    error_count += 1
                    continue

                results.append(f"{user_display}: unlinked from **{cast(Team, ended[0].team).team_name}**")
                success_count += 1

            except Exception as e:
                logger.exception(f"Error unlinking user {user_id}: {e}")
                results.append(f"User ID {user_id}: failed (see the bot's log)")
                error_count += 1

        if len(user_ids) == 1:
            await interaction.followup.send(results[0], ephemeral=True)
            if success_count > 0:
                await log_to_ops_channel(
                    self.bot,
                    f"User Unlinked: {results[0].split(':')[0]} by {interaction.user.mention}",
                )
        else:
            summary = "**Unlink Results**\n\n"
            summary += f"Unlinked: {success_count}\n"
            if error_count > 0:
                summary += f"Failed: {error_count}\n"
            summary += f"Total processed: {len(user_ids)}\n\n"

            await send_lines(interaction, summary.rstrip(), results, title="Details", filename="results.txt")
            await log_to_ops_channel(
                self.bot,
                f"Bulk Unlink: {interaction.user.mention} unlinked {success_count} user(s) "
                f"(Processed: {len(user_ids)}, Failed: {error_count})",
            )

    @teams_group.command(
        name="remove",
        description="[ADMIN] Remove team infrastructure and unlink all members",
    )
    @app_commands.describe(team_number=f"Team number (1-{MAX_TEAMS})")
    @app_commands.check(permission_check("admin"))
    async def admin_remove_team(self, interaction: discord.Interaction, team_number: int) -> None:
        """Remove a team's Discord infrastructure and unlink all members."""
        team = await find_team(team_number)
        if isinstance(team, str):
            await interaction.response.send_message(team, ephemeral=True)
            return

        guild = interaction.guild
        if not guild:
            await interaction.response.send_message("This command must be used in a guild", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        unlinked_count = len(
            await sync_to_async(unlink_teams)(Team.objects.filter(pk=team.pk), str(interaction.user), TEAM_REMOVED)
        )

        removed_items = await delete_team_infrastructure(
            guild, team, reason=f"Team {team_number} removed by {interaction.user}"
        )

        await AuditLog.objects.acreate(
            action="team_removed",
            admin_user=str(interaction.user),
            target_entity="team",
            target_id=team_number,
            details={
                "team_name": team.team_name,
                "unlinked_members": unlinked_count,
                "removed_items": removed_items,
            },
        )

        await log_to_ops_channel(
            self.bot,
            f"Team Removed: **{team.team_name}** by {interaction.user.mention}\n"
            f"• Unlinked {unlinked_count} members\n"
            f"• Removed {', '.join(removed_items) if removed_items else 'nothing'}",
        )

        await interaction.followup.send(
            f"Removed **{team.team_name}**\n"
            f"• Unlinked {unlinked_count} members\n"
            f"• Removed {', '.join(removed_items) if removed_items else 'nothing'}",
            ephemeral=True,
        )

    @teams_group.command(
        name="reset",
        description=(
            "[ADMIN] Team reset: unlink users, new password, end Authentik and portal sessions, recreate channels"
        ),
    )
    @app_commands.describe(
        team_number=f"Team number (1-{MAX_TEAMS})",
        recreate_channels="Whether to recreate Discord channels and role (default: True)",
    )
    @app_commands.check(permission_check("admin"))
    async def admin_reset_team(
        self,
        interaction: discord.Interaction,
        team_number: int,
        recreate_channels: bool = True,
    ) -> None:
        team = await find_team(team_number)
        if isinstance(team, str):
            await interaction.response.send_message(team, ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)

        if not interaction.guild:
            await interaction.followup.send("This command must be used in a guild", ephemeral=True)
            return

        credentials, recreation_queued = await run_blocking(
            reset_team, team_number, actor=str(interaction.user), recreate_channels=recreate_channels
        )
        if credentials == Refused(SEVERAL_ACCOUNTS):
            await interaction.followup.send(f"Error: {SEVERAL_ACCOUNTS}", ephemeral=True)
            return
        if not recreate_channels:
            channels = "the channels were kept"
        elif recreation_queued:
            channels = "the role and channels are being recreated"
        else:
            channels = "recreating the role and channels could not be queued; run /teams recreate"
        response = f"**Team {team_number} Reset**\n\n{credentials.describe()}; {channels}"
        match credentials:
            case Changed(password=password):
                response += f"\n\n**New Team Password:** `{password}`"
                response += "\n\nMake sure to securely share this password with the team."
            case Refused():
                pass
        await interaction.followup.send(response, ephemeral=True)

    async def _set_teams_active(self, interaction: discord.Interaction, teams: str, *, active: bool) -> None:
        await interaction.response.defer(ephemeral=True)

        try:
            team_numbers = parse_team_range(teams)
        except ValueError as e:
            await interaction.followup.send(f"Error: {e}", ephemeral=True)
            return

        already_state = "active" if active else "inactive"
        verb = "activated" if active else "deactivated"
        title_verb = "Activated" if active else "Deactivated"
        noun = "Activation" if active else "Deactivation"

        results = []
        success_count = 0
        for team_number in team_numbers:
            team = await Team.objects.filter(team_number=team_number).afirst()
            if not team:
                results.append(f"Team {team_number:02d}: not found")
                continue

            try:
                changed = await sync_to_async(Team.objects.filter(pk=team.pk, is_active=not active).set_active)(active)
            except UnassignedActivationError as e:
                results.append(str(e))
                continue
            if not changed:
                results.append(f"Team {team_number:02d}: already {already_state}")
                continue
            if interaction.guild:
                async for link in DiscordLink.objects.filter(team=team, is_active=True):
                    member = interaction.guild.get_member(link.discord_id)
                    if member:
                        await sync_member_roles(interaction.guild, member)
            results.append(f"Team {team_number:02d}: {verb}")
            success_count += 1

        await AuditLog.objects.acreate(
            action=f"teams_{verb}",
            admin_user=str(interaction.user),
            target_entity="teams",
            target_id=0,
            details={
                "team_numbers": team_numbers,
                "success_count": success_count,
                "total_count": len(team_numbers),
            },
        )

        await log_to_ops_channel(
            self.bot,
            f"Team {noun} by {interaction.user.mention}\n"
            f"• Teams: {teams}\n"
            f"• {title_verb}: {success_count}/{len(team_numbers)}",
        )

        summary = f"**Team {noun} Results**\n\n{title_verb}: {success_count}/{len(team_numbers)}\n"
        if not active:
            summary += "Their members lose their team roles; reactivating restores them.\n"

        await send_lines(interaction, summary.rstrip(), results, title="Details", filename="results.txt")

    @teams_group.command(
        name="activate",
        description="[ADMIN] Activate multiple teams in database",
    )
    @app_commands.describe(teams="Team numbers (e.g., '1,3,5-10,15')")
    @app_commands.check(permission_check("admin"))
    async def admin_activate_teams(self, interaction: discord.Interaction, teams: str) -> None:
        """Activate multiple teams in database (sets is_active=True)."""
        await self._set_teams_active(interaction, teams, active=True)

    @teams_group.command(
        name="deactivate",
        description="[ADMIN] Deactivate multiple teams in database",
    )
    @app_commands.describe(teams="Team numbers (e.g., '1,3,5-10,15')")
    @app_commands.check(permission_check("admin"))
    async def admin_deactivate_teams(self, interaction: discord.Interaction, teams: str) -> None:
        """Deactivate multiple teams in database (sets is_active=False)."""
        await self._set_teams_active(interaction, teams, active=False)

    @teams_group.command(
        name="recreate",
        description="[ADMIN] Recreate Discord infrastructure for multiple teams",
    )
    @app_commands.describe(teams="Team numbers (e.g., '1,3,5-10,15')")
    @app_commands.check(permission_check("admin"))
    async def admin_recreate_teams(self, interaction: discord.Interaction, teams: str) -> None:
        """Recreate Discord infrastructure (roles, channels) for multiple teams."""
        await interaction.response.defer(ephemeral=True)

        if not interaction.guild:
            await interaction.followup.send("This command must be used in a guild", ephemeral=True)
            return

        try:
            team_numbers = parse_team_range(teams)
        except ValueError as e:
            await interaction.followup.send(f"Error: {e}", ephemeral=True)
            return

        actor = str(interaction.user)
        existing = {
            n async for n in Team.objects.filter(team_number__in=team_numbers).values_list("team_number", flat=True)
        }
        tasks = {}
        for number in team_numbers:
            if number in existing:
                queued = await sync_to_async(QueuedTask.enqueue)(
                    SetupTeamInfrastructure(team_number=number, recreate=True, requested_by=actor)
                )
                if queued:
                    tasks[number] = queued[0].pk

        finished = await _recreate_results(tasks.values())
        results = []
        success_count = failed_count = pending_count = 0
        for number in team_numbers:
            task_id = tasks.get(number)
            if number not in existing:
                outcome = "not found"
                failed_count += 1
            elif task_id is None:
                outcome = "could not queue recreation"
                failed_count += 1
            elif (task := finished.get(task_id)) is None:
                outcome = f"still queued or running (task #{task_id})"
                pending_count += 1
            elif task.status == "completed":
                outcome = "recreated"
                if task.result is not None:
                    outcome += f" (role and {task.result['channel_count']} channels)"
                success_count += 1
            else:
                outcome = f"failed to recreate: {task.error_message}"
                failed_count += 1
            results.append(f"Team {number:02d}: {outcome}")

        await AuditLog.objects.acreate(
            action="teams_recreated",
            admin_user=actor,
            target_entity="teams",
            target_id=0,
            details={
                "team_numbers": team_numbers,
                "success_count": success_count,
                "failed_count": failed_count,
                "pending_count": pending_count,
                "total_count": len(team_numbers),
            },
        )

        summary = f"**Team Recreation Results**\n\nRecreated: {success_count}/{len(team_numbers)}"
        if failed_count:
            summary += f"\nFailed: {failed_count}/{len(team_numbers)}"
        if pending_count:
            summary += f"\nStill queued or running: {pending_count}/{len(team_numbers)}"
        await send_lines(interaction, summary, results, title="Details", filename="results.txt")

        await log_to_ops_channel(
            self.bot,
            f"Team Infrastructure Recreate by {interaction.user.mention}\n"
            f"• Teams: {teams}\n"
            f"• Success: {success_count}\n"
            f"• Failed: {failed_count}\n"
            f"• Still queued or running: {pending_count}",
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AdminTeamsCog(bot))
