"""The bot's /competition commands."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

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
