"""Team submissions cannot outlive their school assignment or Discord seat."""

import asyncio
from functools import partial
from threading import Event
from unittest.mock import MagicMock

import pytest
from django.contrib.auth.models import User
from django.db import OperationalError, connection, transaction
from registration.locks import SCHOOL_LIST_BUSY, school_list_lock
from registration.models import School
from registration.services import set_team_school
from scoring.models import IncidentReport

from bot.cogs.scoring import ScoringCog, _submit_incident
from bot.cogs.ticketing import TicketingCog
from bot.permissions import NOT_ON_A_TEAM, SUBMISSION_BINDING, check_blue_team
from bot.ticket_input import file_ticket
from core.models import UserGroups
from core.services.linking import ADMIN_UNLINK, unlink_discord_links
from core.utils import run_blocking
from team.models import DiscordLink, SchoolInfo, Team
from ticketing.models import Ticket, TicketCategory

pytestmark = [pytest.mark.asyncio, pytest.mark.django_db(transaction=True)]


@pytest.mark.parametrize("kind", ["ticket", "incident"])
@pytest.mark.parametrize("committed", [False, True], ids=["during-handover", "after-handover"])
async def test_checked_command_refuses_to_file_for_the_replacement_school(mock_interaction, kind, committed):
    team = await Team.objects.acreate(team_number=7, team_name="Team 07")
    await run_blocking(set_team_school, team, "Original School", contact_email="original@example.test")
    user = await User.objects.acreate(username="member07")
    await UserGroups.objects.acreate(user=user, authentik_id="member07-uid", groups=[team.authentik_group])
    await DiscordLink.objects.acreate(
        discord_id=mock_interaction.user.id, discord_username="member", user=user, team=team
    )
    assert await check_blue_team(mock_interaction)

    held = Event()
    release = Event()

    def handover() -> None:
        with transaction.atomic():
            # Reproduce a historical handover that left the original Discord seat active.
            school_list_lock()
            SchoolInfo.objects.filter(team=team).update(school=School.for_name("Replacement School"))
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


@pytest.mark.parametrize("kind", ["ticket", "incident"])
async def test_writer_cannot_submit_while_its_discord_seat_is_being_unlinked(mock_interaction, kind):
    team = await Team.objects.acreate(team_number=7, team_name="Team 07")
    user = await User.objects.acreate(username="member07")
    await UserGroups.objects.acreate(user=user, authentik_id="member07-uid", groups=[team.authentik_group])
    discord_id = mock_interaction.user.id
    link = await DiscordLink.objects.acreate(discord_id=discord_id, discord_username="member", user=user, team=team)
    assert await check_blue_team(mock_interaction)
    binding = mock_interaction.extras[SUBMISSION_BINDING]
    if kind == "ticket":
        category = await TicketCategory.objects.acreate(display_name="Consultation")
        submit = partial(
            file_ticket, discord_id, str(category.pk), actor="member", expected=binding, description="Please check this"
        )
        records = Ticket.objects
    else:
        submit = partial(
            _submit_incident,
            discord_id,
            binding,
            "web",
            "http",
            "192.0.2.5",
            "unrecognized activity",
            "A shell had opened on the web host and we blocked its address at the firewall.",
        )
        records = IncidentReport.objects

    held, release = Event(), Event()

    def unlink() -> None:
        with transaction.atomic():
            unlink_discord_links(DiscordLink.objects.filter(pk=link.pk), actor="gold", reason=ADMIN_UNLINK)
            held.set()
            assert release.wait(timeout=5)

    def attempt_while_unlinked_but_uncommitted() -> None:
        with pytest.raises(OperationalError) as blocked, transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '250ms'")
            submit()
        assert getattr(blocked.value.__cause__, "pgcode", None) == "55P03"

    unlinking = asyncio.create_task(run_blocking(unlink))
    try:
        assert await asyncio.to_thread(held.wait, 5)
        await run_blocking(attempt_while_unlinked_but_uncommitted)
    finally:
        release.set()
        await unlinking

    assert await run_blocking(submit) == NOT_ON_A_TEAM
    assert not await records.filter(team=team).aexists()
