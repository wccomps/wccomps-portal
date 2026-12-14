import io
import logging
from contextlib import aclosing
from datetime import timedelta

import discord
from asgiref.sync import sync_to_async
from discord import app_commands
from discord.ext import commands
from django.conf import settings

from bot.permissions import permission_check
from bot.utils import DISCORD_MESSAGE_CHAR_LIMIT, ConfirmView, log_to_ops_channel
from core.authentik_utils import (
    BulkPasswordResetResult,
    credentials_csv,
    parse_team_range,
    reset_teams_credentials,
)
from core.services.competition import RunOutcome, arun_competition
from core.services.ops import notify_ops
from core.utils import BlockingSteps, run_blocking, split_message
from team.models import active_team_numbers, team_username

logger = logging.getLogger(__name__)

# Discord takes followups to a command for 15 minutes from the command, confirmation wait included
FOLLOWUP_WINDOW = timedelta(minutes=15)
# Room left for the messages that close the command
SEND_ALLOWANCE = timedelta(seconds=30)


class AdminCompetitionCog(commands.Cog):
    competition_group = app_commands.Group(
        name="competition",
        description="Competition management commands",
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @competition_group.command(
        name="reset-blueteam-passwords",
        description="Reset passwords for blueteam accounts (optionally specify teams)",
    )
    @app_commands.check(permission_check("gold_team"))
    async def admin_reset_blueteam_passwords(
        self, interaction: discord.Interaction, team_numbers: str | None = None
    ) -> None:
        """Reset passwords for blueteam accounts and export CSV.

        Args:
            team_numbers: Optional comma-separated team numbers or ranges (e.g., "1,3,5-10")
                         If not provided, resets every active team's account.
        """

        if not settings.AUTHENTIK_TOKEN:
            await interaction.response.send_message("Error: AUTHENTIK_TOKEN not configured in settings", ephemeral=True)
            return

        if not team_numbers:
            active = await sync_to_async(active_team_numbers)()
            view = ConfirmView(confirm_label=f"Confirm Reset All {len(active)} Active Teams")
            await interaction.response.send_message(
                f"**WARNING: You are about to reset passwords for ALL {len(active)} active team accounts.**\n\n"
                "This will:\n"
                "• Generate new random passwords for them\n"
                "• Invalidate all current passwords and end their Authentik and portal sessions\n"
                "• Unlink their Discord members, who link again with the new password\n\n"
                "Are you sure you want to continue?",
                view=view,
                ephemeral=True,
            )

            await view.wait()

            if not view.confirmed:
                return

            await interaction.followup.send(f"Resetting all {len(active)} active team passwords...", ephemeral=True)
        else:
            await interaction.response.defer(ephemeral=True)

        if team_numbers:
            try:
                teams = parse_team_range(team_numbers)
            except ValueError as e:
                await interaction.followup.send(f"Error: {e}", ephemeral=True)
                return
        else:
            teams = active

        # Each batch's passwords go out before the next batch starts, so an interruption loses at most one batch
        closes = interaction.created_at + FOLLOWUP_WINDOW
        started, longest = discord.utils.utcnow(), timedelta(0)

        def room_for_another() -> bool:
            # The slowest batch so far, sending included, estimates the next one
            return discord.utils.utcnow() + longest + SEND_ALLOWANCE <= closes

        batches = reset_teams_credentials(teams, str(interaction.user), room_for_another)
        async with aclosing(BlockingSteps(batches)) as steps:
            async for result in steps:
                await self._send_reset_result(interaction, result)
                now = discord.utils.utcnow()
                longest, started = max(longest, now - started), now
            reached = len(steps.result.team_numbers)
        await self._send_not_reset(teams[reached:], interaction)

        logger.info(f"Password reset performed by {interaction.user}: {reached} of {len(teams)} teams attempted")

    @staticmethod
    async def _send_reset_result(interaction: discord.Interaction, result: BulkPasswordResetResult) -> None:
        """One batch's outcome; only successful resets go in the CSV, a failed one leaves the old password."""
        first, last = team_username(result.team_numbers[0]), team_username(result.team_numbers[-1])
        summary = (
            f"Password reset {'complete' if result.complete else 'incomplete'}, {first} to {last}\n"
            f"• {result.headline}\n"
        )
        details = "".join(f"• {line}\n" for line in result.details())
        if result.password_list:
            # The CSV rides on the short first message, so details past Discord's limit can't lose the passwords
            csv_content = credentials_csv((username, password) for _num, username, password in result.password_list)
            file = discord.File(
                fp=io.BytesIO(csv_content.encode("utf-8")), filename=f"blueteam_passwords_{first}-{last}.csv"
            )
            await interaction.followup.send(
                summary + "\nCSV attached with the new credentials.", file=file, ephemeral=True
            )
        else:
            details = summary + details
        for chunk in split_message(details, DISCORD_MESSAGE_CHAR_LIMIT) if details else []:
            await interaction.followup.send(chunk, ephemeral=True)

    @staticmethod
    async def _send_not_reset(team_numbers: list[int], interaction: discord.Interaction) -> None:
        if not team_numbers:
            return
        names = ", ".join(team_username(n) for n in team_numbers)
        message = (
            f"Stopped: Discord closes this command's replies before another batch could finish, so these "
            f"{len(team_numbers)} teams were not reset; run the command again for them: {names}"
        )
        for chunk in split_message(message, DISCORD_MESSAGE_CHAR_LIMIT):
            await interaction.followup.send(chunk, ephemeral=True)

    @competition_group.command(
        name="start-competition",
        description="[ADMIN] Start the competition (enable applications and accounts)",
    )
    @app_commands.check(permission_check("admin"))
    async def admin_start_competition(self, interaction: discord.Interaction) -> None:
        """Start the competition by enabling applications and Authentik accounts."""
        await self._run_competition(interaction, enable=True)

    @competition_group.command(
        name="stop-competition",
        description="[ADMIN] Stop the competition (disable applications and accounts)",
    )
    @app_commands.check(permission_check("admin"))
    async def admin_stop_competition(self, interaction: discord.Interaction) -> None:
        """Stop the competition by disabling applications and Authentik accounts."""
        await self._run_competition(interaction, enable=False)

    async def _run_competition(self, interaction: discord.Interaction, enable: bool) -> None:
        action = "Start" if enable else "Stop"
        prompt = (
            "Start the competition? This opens the competition apps to the blue teams and turns on the active teams' "
            "accounts."
            if enable
            else "Stop the competition? This closes the competition apps to the blue teams and turns off every team "
            "account."
        )
        view = ConfirmView(confirm_label=f"Confirm {action}")
        await interaction.response.send_message(prompt, view=view, ephemeral=True)
        await view.wait()
        if not view.confirmed:
            await interaction.followup.send(f"{action} cancelled.", ephemeral=True)
            return

        actor = f"discord:{interaction.user}"
        result = await arun_competition(enable, actor=actor)
        match result.outcome:
            case RunOutcome.REFUSED | RunOutcome.ERRORED:
                await interaction.followup.send(f"Error: {result.error}", ephemeral=True)
                return
            case RunOutcome.INCOMPLETE:
                incomplete = " (incomplete)"
                note = f"\n\nIncomplete: run {'start' if enable else 'stop'}-competition again."
            case RunOutcome.SCORE_SYNC_FAILED:
                incomplete, note = " (score sync failed)", ""
            case RunOutcome.COMPLETE:
                incomplete = note = ""

        verb = "Started" if enable else "Stopped"
        await sync_to_async(notify_ops)(
            f"**Competition {verb}{incomplete}** by {interaction.user.mention}\n{result.summary()}", actor=actor
        )
        await interaction.followup.send(
            f"**Competition {verb}{incomplete}!**\n\n{result.summary()}{note}", ephemeral=True
        )

    @competition_group.command(
        name="cleanup-competition",
        description="[ADMIN] Clean up Discord infrastructure (requires competition stopped and no event open)",
    )
    @app_commands.check(permission_check("admin"))
    async def admin_cleanup_competition(self, interaction: discord.Interaction) -> None:
        """Clean up Discord channels, roles, and links after competition."""

        from registration.services import discord_cleanup_problem
        from registration.stage import event_stage

        if problem := await sync_to_async(lambda: discord_cleanup_problem(event_stage()))():
            await interaction.response.send_message(problem, ephemeral=True)
            return

        view = ConfirmView(confirm_label="Confirm Cleanup")
        await interaction.response.send_message(
            "**This will permanently:**\n"
            "• Delete all team Discord channels and categories\n"
            "• Remove team roles from all members\n"
            "• Deactivate all team member Discord links\n"
            "• Remove the Room Judge role\n"
            "• Clear the schedule, the start message, the Quotient box list and queued announcements\n\n"
            "Are you sure you want to continue?",
            view=view,
            ephemeral=True,
        )

        await view.wait()
        if not view.confirmed:
            await interaction.followup.send("Cleanup cancelled.", ephemeral=True)
            return

        from registration.services import CloseOutError, reset_for_discord_cleanup

        try:
            reset = await run_blocking(reset_for_discord_cleanup, str(interaction.user))
        except CloseOutError as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return
        done = (
            f"Deactivated {reset.unlinked} team member links and cleared {reset.announcements} queued announcements, "
            "the schedule and the start message."
        )
        await log_to_ops_channel(self.bot, f"Competition Cleanup by {interaction.user.mention}: {done}")
        await interaction.followup.send(
            f"{done} The Discord teardown is queued; the ops channel reports when it is done.", ephemeral=True
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(AdminCompetitionCog(bot))
