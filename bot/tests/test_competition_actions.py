"""The bot's /competition commands."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.models import QueuedTask
from core.services.competition import CompetitionRunResult


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("enable", [True, False], ids=["start", "stop"])
@pytest.mark.parametrize("confirmed", [False, True], ids=["cancelled", "confirmed"])
async def test_the_start_and_stop_commands_ask_for_confirmation_before_running(
    mock_interaction, enable: bool, confirmed: bool
) -> None:
    from bot.cogs.admin_competition import AdminCompetitionCog

    done = CompetitionRunResult(enable=True, controlled_apps=["scoring"], apps_ok=["scoring"], accounts_total=3)
    done.accounts_ok = 3
    cog = AdminCompetitionCog(MagicMock())
    command = cog.admin_start_competition if enable else cog.admin_stop_competition
    with (
        patch("bot.cogs.admin_competition.ConfirmView") as view,
        patch("bot.cogs.admin_competition.arun_competition", new=AsyncMock(return_value=done)) as run,
        patch("bot.cogs.admin_competition.log_to_ops_channel", new_callable=AsyncMock),
    ):
        view.return_value.wait = AsyncMock()
        view.return_value.confirmed = confirmed
        await command.callback(cog, mock_interaction)

    mock_interaction.response.send_message.assert_awaited_once()
    assert run.await_count == (1 if confirmed else 0)


@pytest.mark.asyncio
async def test_stop_with_failed_score_sync_directs_the_operator_to_scoring_setup(mock_interaction, mock_bot) -> None:
    from bot.cogs.admin_competition import AdminCompetitionCog

    reason = "Missing maximum; previous service scores and maximum retained."
    result = CompetitionRunResult(enable=False, scores_synced=False, score_sync_error=reason)
    cog = AdminCompetitionCog(mock_bot)
    with (
        patch("bot.cogs.admin_competition.ConfirmView") as view,
        patch("bot.cogs.admin_competition.arun_competition", new=AsyncMock(return_value=result)),
        patch("bot.cogs.admin_competition.notify_ops") as notify,
    ):
        view.return_value.wait = AsyncMock()
        view.return_value.confirmed = True
        await cog.admin_stop_competition.callback(cog, mock_interaction)

    for report in (notify.call_args.args[0], mock_interaction.followup.send.call_args.args[0]):
        assert "Competition Stopped (score sync failed)" in report
        assert reason in report and "Retry Sync Service Scores" in report
        assert "run stop-competition again" not in report


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("command", "time"), [("start", "2026-10-04T01:00"), ("end", "2026-10-03T15:00")])
async def test_schedule_commands_refuse_an_end_before_the_start(mock_interaction, mock_bot, command, time) -> None:
    from datetime import UTC, datetime

    from bot.cogs.admin_competition import AdminCompetitionCog
    from core.models import CompetitionConfig

    start, end = datetime(2026, 10, 3, 16, tzinfo=UTC), datetime(2026, 10, 4, tzinfo=UTC)
    await CompetitionConfig.objects.aupdate_or_create(
        pk=1, defaults={"competition_start_time": start, "competition_end_time": end}
    )
    cog = AdminCompetitionCog(mock_bot)
    callback = getattr(cog, f"admin_set_{command}_time").callback

    await callback(cog, mock_interaction, datetime_str=time, timezone_name="UTC")

    mock_interaction.followup.send.assert_called_once_with("The end time must be after the start time", ephemeral=True)
    config = await CompetitionConfig.objects.aget(pk=1)
    assert (config.competition_start_time, config.competition_end_time) == (start, end)


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_setting_a_stop_time_ends_the_timers_live_stop_series(mock_interaction, mock_bot) -> None:
    from django.utils import timezone

    from bot.cogs.admin_competition import AdminCompetitionCog
    from core.models import CompetitionConfig

    await CompetitionConfig.objects.aupdate_or_create(
        pk=1,
        defaults={"timer_series_enable": False, "timer_series_attempt": 1, "timer_series_started": timezone.now()},
    )
    cog = AdminCompetitionCog(mock_bot)

    with patch("bot.cogs.admin_competition.log_to_ops_channel"):
        await cog.admin_set_end_time.callback(
            cog, mock_interaction, datetime_str="2030-10-03T17:00", timezone_name="UTC"
        )

    config = await CompetitionConfig.objects.aget(pk=1)
    assert (config.timer_series_enable, config.timer_series_attempt) == (None, 0)


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_set_apps_keeps_a_start_the_timer_recorded_meanwhile(mock_interaction, mock_bot) -> None:
    """set-apps loads the config, then the timer records its start: saving the stale copy would mark the competition
    stopped and bring back the consumed start time, so the timer would start it again and resend the start message."""
    from datetime import timedelta

    from asgiref.sync import sync_to_async
    from django.utils import timezone

    from bot.cogs.admin_competition import AdminCompetitionCog
    from core.models import CompetitionConfig

    await CompetitionConfig.objects.aupdate_or_create(
        pk=1, defaults={"applications_enabled": False, "competition_start_time": timezone.now() - timedelta(minutes=1)}
    )
    stale = await sync_to_async(CompetitionConfig.get_config)()
    await CompetitionConfig.objects.filter(pk=1).aupdate(applications_enabled=True, competition_start_time=None)
    cog = AdminCompetitionCog(mock_bot)

    with (
        patch.object(CompetitionConfig, "get_config", return_value=stale),
        patch("bot.cogs.admin_competition.log_to_ops_channel"),
    ):
        await cog.admin_competition_set_apps.callback(cog, mock_interaction, app_slugs="scoring")

    config = await CompetitionConfig.objects.aget(pk=1)
    assert (config.applications_enabled, config.competition_start_time) == (True, None)
    assert config.controlled_applications == ["scoring"]


@pytest.mark.parametrize("command", ["admin_set_start_time", "admin_set_end_time"])
def test_the_schedule_commands_offer_the_setup_pages_time_zones(command) -> None:
    from bot.cogs.admin_competition import AdminCompetitionCog
    from core.utils import TIMEZONE_CHOICES

    parameter = next(p for p in getattr(AdminCompetitionCog, command).parameters if p.name == "timezone_name")
    assert [(choice.value, choice.name) for choice in parameter.choices] == TIMEZONE_CHOICES


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("command", "field"), [("start", "start_time"), ("end", "end_time")])
async def test_schedule_commands_record_what_the_setup_page_records(mock_interaction, mock_bot, command, field) -> None:
    from bot.cogs.admin_competition import AdminCompetitionCog
    from core.models import AuditLog

    cog = AdminCompetitionCog(mock_bot)
    with patch("bot.cogs.admin_competition.log_to_ops_channel"):
        await getattr(cog, f"admin_set_{command}_time").callback(
            cog, mock_interaction, datetime_str="2099-10-03T16:00", timezone_name="UTC"
        )

    audit = await AuditLog.objects.aget(action="competition_schedule_set")
    assert audit.details[field] == "2099-10-03T16:00:00+00:00"


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_set_max_members_marks_the_config_updated(mock_interaction, mock_bot) -> None:
    from datetime import UTC, datetime

    from bot.cogs.admin_competition import AdminCompetitionCog
    from core.models import CompetitionConfig

    long_ago = datetime(2020, 1, 1, tzinfo=UTC)
    await CompetitionConfig.objects.aupdate_or_create(pk=1, defaults={})
    await CompetitionConfig.objects.filter(pk=1).aupdate(updated_at=long_ago)
    cog = AdminCompetitionCog(mock_bot)
    with patch("bot.cogs.admin_competition.log_to_ops_channel"):
        await cog.admin_set_max_members.callback(cog, mock_interaction, max_members=7)

    config = await CompetitionConfig.objects.aget(pk=1)
    assert config.max_team_members == 7
    assert config.updated_at > long_ago


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_clear_start_time_cancels_the_scheduled_start(mock_interaction, mock_bot) -> None:
    from datetime import UTC, datetime

    from bot.cogs.admin_competition import AdminCompetitionCog
    from core.models import AuditLog, CompetitionConfig

    end = datetime(2099, 10, 4, tzinfo=UTC)
    await CompetitionConfig.objects.aupdate_or_create(
        pk=1, defaults={"competition_start_time": datetime(2099, 10, 3, tzinfo=UTC), "competition_end_time": end}
    )
    cog = AdminCompetitionCog(mock_bot)
    with patch("bot.cogs.admin_competition.log_to_ops_channel"):
        await cog.admin_clear_start_time.callback(cog, mock_interaction)

    config = await CompetitionConfig.objects.aget(pk=1)
    assert (config.competition_start_time, config.competition_end_time) == (None, end)
    assert (await AuditLog.objects.aget(action="competition_schedule_set")).details["start_time"] is None
    mock_interaction.followup.send.assert_awaited_once()
    notice = await AuditLog.objects.aget(action="ops_notice")
    assert notice.details["message"] == f"Scheduled start cleared by {mock_interaction.user.mention}"
    assert await QueuedTask.objects.filter(task_type="log_to_channel").aexists()


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_clear_start_time_works_on_a_stored_schedule_that_ends_before_it_starts(
    mock_interaction, mock_bot
) -> None:
    from datetime import UTC, datetime

    from bot.cogs.admin_competition import AdminCompetitionCog
    from core.models import CompetitionConfig

    await CompetitionConfig.objects.aupdate_or_create(
        pk=1,
        defaults={
            "competition_start_time": datetime(2099, 10, 4, tzinfo=UTC),
            "competition_end_time": datetime(2099, 10, 3, tzinfo=UTC),
        },
    )
    cog = AdminCompetitionCog(mock_bot)
    with patch("bot.cogs.admin_competition.log_to_ops_channel"):
        await cog.admin_clear_start_time.callback(cog, mock_interaction)

    assert (await CompetitionConfig.objects.aget(pk=1)).competition_start_time is None
    mock_interaction.followup.send.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_the_broadcast_command_queues_the_broadcast_as_the_portal_does(mock_interaction, mock_bot) -> None:
    from bot.cogs.admin_competition import AdminCompetitionCog
    from core.models import AuditLog

    cog = AdminCompetitionCog(mock_bot)
    await cog.admin_broadcast.callback(cog, mock_interaction, target="1,3", message="Lunch is served")

    task = await QueuedTask.objects.aget(task_type="broadcast_message")
    assert task.payload == {"target": "1,3", "message": "Lunch is served", "sender": "testuser"}
    audit = await AuditLog.objects.aget(action="broadcast_message")
    assert (audit.admin_user, audit.details) == ("testuser", {"target": "1,3", "message_preview": "Lunch is served"})
    assert "queued" in mock_interaction.followup.send.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_the_broadcast_command_refuses_a_message_the_portal_refuses(mock_interaction, mock_bot) -> None:
    """A NUL can't be stored in the queued row; the portal's form refuses it, and so does the command."""
    from bot.cogs.admin_competition import AdminCompetitionCog

    cog = AdminCompetitionCog(mock_bot)
    await cog.admin_broadcast.callback(cog, mock_interaction, target="announcements", message="\x00")

    assert not await QueuedTask.objects.filter(task_type="broadcast_message").aexists()
    assert mock_interaction.followup.send.await_args.args[0].startswith("Invalid message:")
