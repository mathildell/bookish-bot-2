"""Bot-wide per-guild settings edited via ``/settings``.

These are the values that used to live in ``config.yaml`` (the updates channel,
the transparent embed background and the default embed colour). They are stored
per guild so ``/settings edit`` can change them at runtime.
"""

from __future__ import annotations

from sqlalchemy import select

from ..db import session_scope
from ..models import BotSetting
from .reset import DEFAULT_RESET_HOUR, clock


class BotSettingsService:
    """Persistence for the bot-wide settings shown by ``/settings list``."""

    def __init__(self, guild_id: int) -> None:
        self.guild_id = guild_id
        self._updates_channel_id: int | None = None
        self._transparent_embed_image: str | None = None
        self._default_embed_color: str | None = None
        self._reference_forum_channel_id: int | None = None
        self._gen_chat_channel_id: int | None = None
        self._reference_message_link: str | None = None
        self._admin_test_channel_id: int | None = None
        self._coupon_fallback_image: str | None = None
        self._chat_model: str | None = None
        self._utility_model: str | None = None
        self._chat_persona: str | None = None
        self._chat_prompt_name: str | None = None
        self._chat_prompt_info: str | None = None
        self._chat_enabled: bool | None = None
        self._goodreads_session_cookie: str | None = None
        self._daily_reset_hour = DEFAULT_RESET_HOUR

    @property
    def daily_reset_hour(self) -> int:
        return self._daily_reset_hour

    @property
    def updates_channel_id(self) -> int | None:
        return self._updates_channel_id

    @property
    def transparent_embed_image(self) -> str | None:
        return self._transparent_embed_image

    @property
    def default_embed_color(self) -> str | None:
        return self._default_embed_color

    @property
    def reference_forum_channel_id(self) -> int | None:
        return self._reference_forum_channel_id

    @property
    def gen_chat_channel_id(self) -> int | None:
        return self._gen_chat_channel_id

    @property
    def reference_message_link(self) -> str | None:
        return self._reference_message_link

    @property
    def admin_test_channel_id(self) -> int | None:
        return self._admin_test_channel_id

    @property
    def coupon_fallback_image(self) -> str | None:
        return self._coupon_fallback_image

    @property
    def chat_model(self) -> str | None:
        return self._chat_model

    @property
    def utility_model(self) -> str | None:
        return self._utility_model

    @property
    def chat_persona(self) -> str | None:
        return self._chat_persona

    @property
    def chat_prompt_name(self) -> str | None:
        return self._chat_prompt_name

    @property
    def chat_prompt_info(self) -> str | None:
        return self._chat_prompt_info

    @property
    def chat_enabled(self) -> bool:
        """Only an explicit ``/chatbot toggle off`` disables the chatbot."""
        return self._chat_enabled is not False

    @property
    def goodreads_session_cookie(self) -> str | None:
        return self._goodreads_session_cookie

    async def reload(self) -> None:
        async with session_scope() as session:
            row = await self._find(session)
        self._updates_channel_id = row.updates_channel_id if row else None
        hour = row.daily_reset_hour if row else None
        self._daily_reset_hour = DEFAULT_RESET_HOUR if hour is None else hour
        clock.hour = self._daily_reset_hour
        self._transparent_embed_image = (
            row.transparent_embed_image if row else None
        )
        self._default_embed_color = row.default_embed_color if row else None
        self._reference_forum_channel_id = (
            row.reference_forum_channel_id if row else None
        )
        self._gen_chat_channel_id = (
            row.gen_chat_channel_id if row else None
        )
        self._reference_message_link = (
            row.reference_message_link if row else None
        )
        self._admin_test_channel_id = (
            row.admin_test_channel_id if row else None
        )
        self._coupon_fallback_image = (
            row.coupon_fallback_image if row else None
        )
        self._chat_model = row.chat_model if row else None
        self._utility_model = row.utility_model if row else None
        self._chat_persona = row.chat_persona if row else None
        self._chat_prompt_name = row.chat_prompt_name if row else None
        self._chat_prompt_info = row.chat_prompt_info if row else None
        self._chat_enabled = row.chat_enabled if row else None
        self._goodreads_session_cookie = (
            row.goodreads_session_cookie if row else None
        )

    async def set_updates_channel(self, channel_id: int | None) -> None:
        await self._update(updates_channel_id=channel_id)
        self._updates_channel_id = channel_id

    async def set_daily_reset_hour(self, hour: int) -> None:
        await self._update(daily_reset_hour=hour)
        self._daily_reset_hour = hour
        clock.hour = hour

    async def set_transparent_embed_image(self, image: str | None) -> None:
        await self._update(transparent_embed_image=image)
        self._transparent_embed_image = image

    async def set_default_embed_color(self, color: str | None) -> None:
        await self._update(default_embed_color=color)
        self._default_embed_color = color

    async def set_reference_forum_channel(self, channel_id: int | None) -> None:
        await self._update(reference_forum_channel_id=channel_id)
        self._reference_forum_channel_id = channel_id

    async def set_gen_chat_channel(self, channel_id: int | None) -> None:
        await self._update(gen_chat_channel_id=channel_id)
        self._gen_chat_channel_id = channel_id

    async def set_reference_message_link(self, link: str | None) -> None:
        await self._update(reference_message_link=link)
        self._reference_message_link = link

    async def set_admin_test_channel(self, channel_id: int | None) -> None:
        await self._update(admin_test_channel_id=channel_id)
        self._admin_test_channel_id = channel_id

    async def set_coupon_fallback_image(self, image: str | None) -> None:
        await self._update(coupon_fallback_image=image)
        self._coupon_fallback_image = image

    async def set_chat_model(self, model: str | None) -> None:
        await self._update(chat_model=model)
        self._chat_model = model

    async def set_utility_model(self, model: str | None) -> None:
        await self._update(utility_model=model)
        self._utility_model = model

    async def set_chat_persona(self, prompt: str | None) -> None:
        await self._update(chat_persona=prompt)
        self._chat_persona = prompt

    async def set_chat_prompt_name(self, prompt: str | None) -> None:
        await self._update(chat_prompt_name=prompt)
        self._chat_prompt_name = prompt

    async def set_chat_prompt_info(self, prompt: str | None) -> None:
        await self._update(chat_prompt_info=prompt)
        self._chat_prompt_info = prompt

    async def set_chat_enabled(self, enabled: bool) -> None:
        await self._update(chat_enabled=enabled)
        self._chat_enabled = enabled

    async def set_goodreads_session_cookie(self, cookie: str | None) -> None:
        await self._update(goodreads_session_cookie=cookie)
        self._goodreads_session_cookie = cookie

    async def _find(self, session) -> BotSetting | None:
        return (
            await session.execute(
                select(BotSetting).where(BotSetting.guild_id == self.guild_id)
            )
        ).scalar_one_or_none()

    async def _update(self, **values) -> None:
        async with session_scope() as session:
            row = await self._find(session)
            if row is None:
                row = BotSetting(guild_id=self.guild_id, **values)
                session.add(row)
            else:
                for key, value in values.items():
                    setattr(row, key, value)
            await session.commit()
