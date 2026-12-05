"""Pinned reference message for new forum threads.

When a thread (forum post) is created in the configured forum channel, the bot
reposts a fixed reference message into it and pins it. The reference message is
fetched fresh on every post so edits to it are always picked up.
"""

from __future__ import annotations

import asyncio
import logging

import discord

logger = logging.getLogger("bh2.reference")

# Seconds between looks for a new post's opening message; uploads can be slow.
FIRST_POST_DELAYS = (1, 2, 4, 8, 15, 30, 60, 120)


async def wait_for_first_post(thread: discord.Thread) -> bool:
    """Wait until a new forum thread holds its author's opening message.

    Discord announces the thread first and refuses other messages until then.
    """
    for delay in (0, *FIRST_POST_DELAYS):
        await asyncio.sleep(delay)
        try:
            # A forum post's opening message shares the thread's id.
            await thread.fetch_message(thread.id)
        except discord.HTTPException:
            continue
        return True
    logger.warning("Thread %s never received its first post", thread.id)
    return False


def reference_payload(message: discord.Message) -> dict | None:
    """Return the content/embeds to repost from the reference message.

    Returns ``None`` when the message has nothing to repost.
    """
    content = message.content or None
    embeds = list(message.embeds) or None
    if content is None and embeds is None:
        return None
    return {"content": content, "embeds": embeds}


async def _resolve_channel(
    bot: discord.Client, channel_id: int
) -> discord.abc.Messageable | None:
    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except discord.HTTPException:
            return None
    return channel


async def fetch_source_message(
    bot: discord.Client, channel_id: int, message_id: int
) -> discord.Message | None:
    """Fetch a message to be reposted, or ``None`` on failure."""
    if not channel_id or not message_id:
        return None

    channel = await _resolve_channel(bot, channel_id)
    if channel is None:
        logger.warning("Reference channel %s is not accessible", channel_id)
        return None

    try:
        return await channel.fetch_message(message_id)
    except discord.HTTPException:
        logger.warning(
            "Could not fetch reference message %s", message_id, exc_info=True
        )
        return None


async def fetch_reference(bot: discord.Client) -> discord.Message | None:
    """Fetch the configured reference message, or ``None`` on failure."""
    return await fetch_source_message(
        bot,
        getattr(bot, "reference_channel_id", 0),
        getattr(bot, "reference_message_id", 0),
    )


async def repost_and_pin(
    message: discord.Message, target: discord.abc.Messageable
) -> bool:
    """Repost ``message``'s content and embeds into ``target`` and pin the copy."""
    payload = reference_payload(message)
    if payload is None:
        logger.warning("Reference message %s has nothing to repost", message.id)
        return False

    try:
        sent = await target.send(**payload)
    except discord.HTTPException:
        logger.warning("Could not post reference in %s", target, exc_info=True)
        return False

    try:
        await sent.pin()
    except discord.HTTPException:
        logger.warning(
            "Could not pin reference message %s", sent.id, exc_info=True
        )
    return True


async def post_reference(
    bot: discord.Client, target: discord.abc.Messageable
) -> bool:
    """Repost the reference message into ``target`` and pin it."""
    message = await fetch_reference(bot)
    return message is not None and await repost_and_pin(message, target)
