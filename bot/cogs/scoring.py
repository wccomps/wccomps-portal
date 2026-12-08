"""Scoring commands for CCDC competitions."""

import logging

import discord
from discord import app_commands
from discord.ext import commands
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from scoring.models import INCIDENT_STAFF, IncidentReport

from bot.permissions import SUBMISSION_BINDING, TeamBinding, check_blue_team, team_submission
from bot.ticket_input import form_errors
from bot.utils import add_field
from core.auth_utils import has_permission
from core.utils import run_blocking

logger = logging.getLogger(__name__)


@transaction.atomic
def _submit_incident(
    discord_id: int,
    expected: TeamBinding | None,
    affected_box: str,
    affected_service: str,
    source_ip: str,
    attack_vector: str,
    description: str,
) -> IncidentReport | str:
    member = team_submission(discord_id, expected)
    if isinstance(member, str):
        return member

    if not source_ip.strip():
        return "Source IP address is required. Please include the IP address from your evidence."
    if len(description) < 50:
        return (
            "Description too short. Please provide a detailed explanation (at least 50 characters) including:\n"
            "• How you detected the attack\n"
            "• Evidence you collected (timestamp, IP, logs)\n"
            "• Mitigation steps you took"
        )

    incident = IncidentReport(
        team=member.team,
        affected_boxes=[affected_box] if affected_box else [],
        affected_service=affected_service,
        source_ip=source_ip.strip(),
        destination_ip=None,
        attack_description=f"{attack_vector}\n\n{description}",
        attack_detected_at=timezone.now(),
        submitted_by=member.user,
    )
    try:
        incident.full_clean()
    except ValidationError as e:
        return form_errors(e.message_dict)

    if not has_permission(member.user, INCIDENT_STAFF) and IncidentReport.over_submission_limit(incident.team_id):
        return IncidentReport.limit_reached_message()
    incident.save()
    return incident


class ScoringCog(commands.Cog):
    """Commands for scoring and incident reports."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(
        name="incident-report", description="[BLUE TEAM] Submit an incident report for detected red team activity"
    )
    @app_commands.describe(
        affected_box="Which box was affected (e.g., web-server, mail-server)",
        affected_service="Which service was attacked (e.g., HTTP, SSH, SMTP)",
        source_ip="Source IP address of the attack",
        attack_vector="Type of attack (e.g., SQL Injection, Brute Force)",
        description="Detailed description of what you detected and how you mitigated it",
    )
    @app_commands.check(check_blue_team)
    async def incident_report(
        self,
        interaction: discord.Interaction,
        affected_box: app_commands.Range[str, 1, 100],
        affected_service: app_commands.Range[str, 1, IncidentReport._meta.get_field("affected_service").max_length],
        source_ip: app_commands.Range[str, 1, 45],
        attack_vector: app_commands.Range[str, 1, 200],
        description: str,
    ) -> None:
        try:
            incident = await run_blocking(
                _submit_incident,
                interaction.user.id,
                interaction.extras.get(SUBMISSION_BINDING),
                affected_box,
                affected_service,
                source_ip,
                attack_vector,
                description,
            )
            if isinstance(incident, str):
                await interaction.response.send_message(incident, ephemeral=True)
                return
            team = incident.team

            embed = discord.Embed(
                title="Incident Report Submitted",
                description="Your incident report has been submitted for review.",
                color=discord.Color.blue(),
            )
            embed.add_field(name="Report ID", value=f"#{incident.id}", inline=True)
            embed.add_field(name="Team", value=team.team_name, inline=True)
            embed.add_field(name="Status", value="Pending Review", inline=True)
            add_field(embed, "Affected Box", affected_box, inline=True)
            add_field(embed, "Affected Service", affected_service, inline=True)
            add_field(embed, "Source IP", f"`{incident.source_ip}`", inline=True)
            add_field(embed, "Attack Vector", attack_vector)
            add_field(embed, "Description", description)

            embed.add_field(
                name="Evidence",
                value="Screenshots can only be attached on the portal's incident form, when a report is submitted. "
                "To include them, submit the report there instead.",
                inline=False,
            )

            embed.set_footer(
                text="Gold team will review and match this to red team findings. Points may be returned if validated."
            )

            await interaction.response.send_message(embed=embed, ephemeral=True)
            logger.info(f"Incident report #{incident.id} created by {interaction.user} for team {team.team_name}")

        except Exception as e:
            logger.exception(f"Failed to create incident report: {e}")
            await interaction.response.send_message(
                "Failed to submit incident report. Please try again or contact staff if the problem persists.",
                ephemeral=True,
            )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ScoringCog(bot))
