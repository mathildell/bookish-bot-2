"""Keep scheduled jobs alive when a run fails, and tell the admins about it."""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

import discord

from .services.channels import resolve_updates_channel
from .services.embeds import new_embed
from .services.text import truncate
from .services.timezones import utcnow
from .texts import t

logger = logging.getLogger("bh2")

NOTICE_INTERVAL = timedelta(hours=24)
ERROR_LIMIT = 500

# URLs in errors can carry API keys.
_QUERY_STRING = re.compile(r"\?[^\s'\"]+")


class JobGuard:
    """Runs job steps so that an error never escapes into a ``tasks.loop``.

    An escaped error stops the loop until the next restart. Admins are told at
    most once a day for each job and error type.
    """

    def __init__(self, client: discord.Client, guild_id: int) -> None:
        self._client = client
        self._guild_id = guild_id
        self._notified: dict[tuple[str, type[Exception]], datetime] = {}

    async def run(self, job: str, step: Callable[[], Awaitable[object]]) -> None:
        try:
            await step()
        except Exception as error:
            logger.exception("Scheduled job %s failed", job)
            try:
                await self._notify(job, error)
            except Exception:
                logger.exception("Could not report the failure of %s", job)

    async def _notify(self, job: str, error: Exception) -> None:
        key = (job, type(error))
        now = utcnow()
        last = self._notified.get(key)
        if last is not None and now - last < NOTICE_INTERVAL:
            return
        guild = self._client.get_guild(self._guild_id)
        if guild is None:
            return
        channel = await resolve_updates_channel(self._client, guild)
        if channel is None:
            return
        detail = _QUERY_STRING.sub("?...", f"{type(error).__name__}: {error}")
        await channel.send(
            embed=new_embed(
                self._client,
                title=t("jobs.failed_title"),
                description=t(
                    "jobs.failed_description",
                    job=job,
                    error=truncate(detail, ERROR_LIMIT),
                ),
            )
        )
        self._notified[key] = now
