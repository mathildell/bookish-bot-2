"""Level reward roles: level -> role mapping, persisted per guild.

The mapping starts empty and is fully admin-editable. An in-memory registry
mirrors the database so the message listener can resolve a member's reward role
without a query.

Each reward role's icon is mirrored as an application emoji so reward lists can
show it. ``sync_emojis`` reconciles those emojis with the rewards: it uploads
missing ones, replaces those whose icon changed and deletes the ones no reward
uses any more.
"""

from __future__ import annotations

import asyncio
import logging

import discord
from sqlalchemy import delete, select

from ..db import session_scope
from ..models import LevelReward
from ..texts import t

logger = logging.getLogger("bh2.level_rewards")

# Application emojis owned by this feature; anything else is left alone.
EMOJI_PREFIX = "level_reward_"


def emoji_name(level: int) -> str:
    return f"{EMOJI_PREFIX}{level}"


def icon_key(role: discord.Role | None) -> str | None:
    """Hash of the role's uploaded icon, or ``None`` when it has none."""
    icon = role.icon if role is not None else None
    return icon.key if icon is not None else None


def _emoji_id(emoji: str | None) -> int | None:
    if not emoji:
        return None
    try:
        return discord.PartialEmoji.from_str(emoji).id
    except ValueError:
        return None


class LevelRewardService:
    """CRUD for level rewards plus the in-memory registry."""

    def __init__(self, guild_id: int) -> None:
        self.guild_id = guild_id
        self._rewards: dict[int, int] = {}
        self._emojis: dict[int, str] = {}
        self._emoji_lock = asyncio.Lock()

    @property
    def rewards(self) -> dict[int, int]:
        return dict(self._rewards)

    @property
    def role_ids(self) -> set[int]:
        return set(self._rewards.values())

    def role_for_level(self, level: int) -> int | None:
        """The reward role id for the highest reward level <= ``level``."""
        target: int | None = None
        for reward_level in sorted(self._rewards):
            if level >= reward_level:
                target = reward_level
            else:
                break
        return self._rewards.get(target) if target is not None else None

    def badge(self, level: int, role: discord.Role | None) -> str:
        """The emoji shown next to a reward: its icon emoji, else the role's
        unicode icon, else nothing."""
        return self._emojis.get(level) or (role.unicode_emoji if role else None) or ""

    async def reload(self) -> None:
        async with session_scope() as session:
            rows = list(
                (
                    await session.execute(
                        select(LevelReward).where(
                            LevelReward.guild_id == self.guild_id
                        )
                    )
                )
                .scalars()
                .all()
            )
        self._rewards = {row.level: row.role_id for row in rows}
        self._emojis = {row.level: row.emoji for row in rows if row.emoji}
        logger.info("Loaded %d level reward(s)", len(self._rewards))

    async def set(self, level: int, role_id: int) -> None:
        async with session_scope() as session:
            row = (
                await session.execute(
                    select(LevelReward).where(
                        LevelReward.guild_id == self.guild_id,
                        LevelReward.level == level,
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                session.add(
                    LevelReward(
                        guild_id=self.guild_id, level=level, role_id=role_id
                    )
                )
            else:
                row.role_id = role_id
            await session.commit()
        self._rewards[level] = role_id

    async def remove(self, level: int) -> bool:
        async with session_scope() as session:
            result = await session.execute(
                delete(LevelReward).where(
                    LevelReward.guild_id == self.guild_id,
                    LevelReward.level == level,
                )
            )
            await session.commit()
        existed = self._rewards.pop(level, None) is not None
        self._emojis.pop(level, None)
        return existed or bool(result.rowcount)

    async def sync_emojis(
        self, client: discord.Client, guild: discord.Guild
    ) -> None:
        """Make the application emojis match the reward roles' icons."""
        async with self._emoji_lock:
            try:
                owned = {
                    emoji.id: emoji
                    for emoji in await client.fetch_application_emojis()
                }
            except discord.HTTPException:
                logger.warning("Could not fetch application emojis", exc_info=True)
                return
            async with session_scope() as session:
                rows = list(
                    (
                        await session.execute(
                            select(LevelReward).where(
                                LevelReward.guild_id == self.guild_id
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                keep: set[int] = set()
                stale: list[tuple[LevelReward, discord.Role | None]] = []
                for row in rows:
                    role = guild.get_role(row.role_id)
                    key = icon_key(role)
                    current = _emoji_id(row.emoji)
                    if row.icon_key == key and (key is None or current in owned):
                        if current is not None:
                            keep.add(current)
                    else:
                        stale.append((row, role))
                # Delete before uploading: application emoji names are unique.
                for emoji in owned.values():
                    if emoji.name.startswith(EMOJI_PREFIX) and emoji.id not in keep:
                        await _delete_emoji(emoji)
                for row, role in stale:
                    row.emoji = await _upload_icon(client, row.level, role)
                    row.icon_key = icon_key(role) if row.emoji else None
                await session.commit()
            self._emojis = {row.level: row.emoji for row in rows if row.emoji}


async def _delete_emoji(emoji: discord.Emoji) -> None:
    try:
        await emoji.delete()
    except discord.HTTPException:
        logger.warning("Could not delete emoji %s", emoji.id, exc_info=True)


async def _upload_icon(
    client: discord.Client, level: int, role: discord.Role | None
) -> str | None:
    """Upload the role icon as an application emoji; ``None`` without one."""
    if role is None or role.icon is None:
        return None
    try:
        image = await role.icon.read()
        uploaded = await client.create_application_emoji(
            name=emoji_name(level), image=image
        )
    except discord.DiscordException:
        logger.warning(
            "Could not upload the icon of role %s", role.id, exc_info=True
        )
        return None
    return str(uploaded)


async def sync_member_roles(
    guild: discord.Guild,
    member: discord.Member,
    level: int,
    service: LevelRewardService,
) -> bool:
    """Give ``member`` the reward role for ``level``, removing any other reward.

    Returns ``False`` when Discord rejects the update, ``True`` otherwise.
    """
    target_id = service.role_for_level(level)
    add_role = guild.get_role(target_id) if target_id is not None else None
    reason = t("level.rewards.reason")
    try:
        # The member object may be a stale cache snapshot, so read the roles
        # Discord currently holds before deciding what to remove.
        current = await guild.fetch_member(member.id)
        held = {role.id for role in current.roles}
        remove_roles = [
            role
            for role_id in service.role_ids
            if role_id != target_id
            and role_id in held
            and (role := guild.get_role(role_id)) is not None
        ]
        if remove_roles:
            await member.remove_roles(*remove_roles, atomic=False, reason=reason)
        if add_role is not None and add_role.id not in held:
            await member.add_roles(add_role, atomic=False, reason=reason)
    except discord.HTTPException:
        logger.warning("Could not sync level roles for %s", member.id, exc_info=True)
        return False
    return True
