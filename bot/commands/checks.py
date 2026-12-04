"""Shared permission checks for the ``/booster`` command groups.

Rules (same for reactions and roles):
- Members with Manage Server (admins/mods) may manage anyone.
- Members with the configured booster role may manage themselves only.
- Everyone else is denied.
"""

from __future__ import annotations

import discord

from ..client import bot_of
from ..texts import t


def is_admin(interaction: discord.Interaction) -> bool:
    permissions = getattr(interaction, "permissions", None)
    return bool(permissions and permissions.manage_guild)


def is_booster(interaction: discord.Interaction) -> bool:
    role_id = bot_of(interaction).booster_role_id
    if not role_id:
        return False
    roles = getattr(interaction.user, "roles", None) or []
    return any(role.id == role_id for role in roles)


def in_admin_test_channel(interaction: discord.Interaction) -> bool:
    """Whether the command was run in the configured admin test channel.

    Channel-locked commands skip their lock there so admins can try them out.
    """
    channel_id = bot_of(interaction).admin_test_channel_id
    return bool(channel_id) and interaction.channel_id == channel_id


async def require_admin(interaction: discord.Interaction) -> bool:
    """Reply with a denial unless the member has Manage Server.

    Returns ``True`` when the member is allowed, ``False`` after sending the
    denial (the caller should then simply return).
    """
    if is_admin(interaction):
        return True
    await interaction.response.send_message(
        t("components.permissions.no_permission"), ephemeral=True
    )
    return False


def denial_message(
    interaction: discord.Interaction, target: discord.User, *, scope: str
) -> str | None:
    """Return the denial message, or ``None`` if the member may manage target.

    ``scope`` names the feature being managed (e.g. ``react``/``role``) and is
    only used to word the "manage your own" denial.
    """
    if is_admin(interaction):
        return None
    if is_booster(interaction):
        if target.id == interaction.user.id:
            return None
        return t("booster.permissions.cannot_manage_others", kind=scope)
    return t("components.permissions.no_permission")


async def can_use_emoji(
    interaction: discord.Interaction, emoji: discord.PartialEmoji
) -> bool:
    """Whether a custom emoji is one of this server's or the bot's own."""
    if emoji.id is None:
        return False
    if interaction.guild is not None and interaction.guild.get_emoji(emoji.id):
        return True
    try:
        owned = await interaction.client.fetch_application_emojis()
    except discord.HTTPException:
        return False
    return any(entry.id == emoji.id for entry in owned)
