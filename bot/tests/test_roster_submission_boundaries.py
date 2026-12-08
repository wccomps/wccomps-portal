"""A command checked before a school handover must not file for the successor."""

import asyncio
from threading import Event
from unittest.mock import MagicMock

import pytest
from django.contrib.auth.models import User
from django.db import transaction
from registration.locks import SCHOOL_LIST_BUSY
from registration.services import set_team_school
from scoring.models import IncidentReport

from bot.cogs.scoring import ScoringCog
from bot.cogs.ticketing import TicketingCog
from bot.permissions import check_blue_team
from core.models import UserGroups
from core.utils import run_blocking
from team.models import DiscordLink, Team
from ticketing.models import Ticket

pytestmark = [pytest.mark.asyncio, pytest.mark.django_db(transaction=True)]


@pytest.mark.parametrize("kind", ["ticket", "incident"])
@pytest.mark.parametrize("committed", [False, True], ids=["during-handover", "after-handover"])
async def test_checked_command_refuses_to_file_for_the_replacement_school(mock_interaction, kind, committed):
    team = await Team.objects.acreate(team_number=7, team_name="Team 07")
    user = await User.objects.acreate(username="member07")
    await UserGroups.objects.acreate(user=user, authentik_id="member07-uid", groups=[team.authentik_group])
    await DiscordLink.objects.acreate(
        discord_id=mock_interaction.user.id, discord_username="member", user=user, team=team
    )
    await run_blocking(set_team_school, team, "Original School", contact_email="original@example.test")
    assert await check_blue_team(mock_interaction)

    held = Event()
    release = Event()

    def handover() -> None:
        with transaction.atomic():
            # Keep the seat enabled so a seat-only recheck would still authorize this request.
            set_team_school(team, "Replacement School", contact_email="replacement@example.test")
            held.set()
            assert release.wait(timeout=5)

    writer = asyncio.create_task(run_blocking(handover))
    try:
        assert await asyncio.to_thread(held.wait, 5)
        if committed:
            release.set()
            await writer
        if kind == "ticket":
            await TicketingCog.create_ticket.callback(
                TicketingCog(MagicMock()), mock_interaction, category="6", description="Please check this service"
            )
            reply = mock_interaction.followup.send
            records = Ticket.objects
        else:
            await ScoringCog.incident_report.callback(
                ScoringCog(MagicMock()),
                mock_interaction,
                "web",
                "http",
                "192.0.2.5",
                "unrecognized activity",
                "A shell had opened on the web host and we blocked its address at the firewall.",
            )
            reply = mock_interaction.response.send_message
            records = IncidentReport.objects
    finally:
        release.set()
        await writer

    reply.assert_awaited_once()
    message = reply.await_args.args[0]
    if committed:
        assert "team assignment changed" in message
    else:
        assert message == SCHOOL_LIST_BUSY
    assert not await records.filter(team=team).aexists()
