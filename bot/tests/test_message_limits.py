"""Replies built from lists must fit Discord's 2,000-character message limit."""

from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from bot.utils import DISCORD_MESSAGE_CHAR_LIMIT, log_to_ops_channel, send_lines

LONG_LINES = [f"Updated the Discord category, roles and channels for Team {i:03d}" for i in range(122)]


@pytest.mark.asyncio
async def test_long_list_fits_one_message_and_attaches_everything() -> None:
    interaction = MagicMock()
    interaction.followup.send = AsyncMock()

    await send_lines(interaction, "**Header**", LONG_LINES, title="Changes", filename="changes.txt")

    kwargs = interaction.followup.send.await_args.kwargs
    text = interaction.followup.send.await_args.args[0]
    assert len(text) <= DISCORD_MESSAGE_CHAR_LIMIT
    assert "more (full list attached)" in text
    attached = kwargs["file"].fp.getvalue().decode().splitlines()
    assert attached == LONG_LINES


@pytest.mark.asyncio
async def test_short_list_is_sent_whole_without_a_file() -> None:
    interaction = MagicMock()
    interaction.followup.send = AsyncMock()

    await send_lines(interaction, "**Header**", ["a", "b"], title="Changes", filename="changes.txt")

    assert interaction.followup.send.await_args.args[0] == "**Header**\n\n**Changes:**\na\nb\n"
    assert "file" not in interaction.followup.send.await_args.kwargs


@pytest.mark.asyncio
async def test_ops_channel_messages_are_split_to_the_limit_and_lose_nothing() -> None:
    channel = MagicMock(spec=discord.TextChannel)
    channel.send = AsyncMock()
    bot = MagicMock()
    bot.get_channel.return_value = channel
    message = "\n".join(f"- **Team {n}**: web-http, ssh, dns" for n in range(1, 151))

    with patch("bot.utils.settings") as settings:
        settings.DISCORD_LOG_CHANNEL_ID = 1
        assert await log_to_ops_channel(bot, message)

    sent = [c.args[0] for c in channel.send.await_args_list]
    assert len(sent) > 1
    assert all(len(part) <= DISCORD_MESSAGE_CHAR_LIMIT for part in sent)
    assert "\n".join(sent) == message
