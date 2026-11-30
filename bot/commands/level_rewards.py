"""Level reward admin commands (``/xp rewards ...``)."""

from __future__ import annotations

import discord
from discord import app_commands

from ..db import session_scope
from ..services import level as level_service
from ..services.level_rewards import LevelRewardService, sync_member_roles
from ..services.members import resolve_members
from ..services.embeds import new_embed, set_transparent_image
from ..client import bot_of
from ..texts import t
from .checks import require_admin
from .listing import chunked

# Lines per embed; all embeds share one message (6000 characters in total).
REWARDS_PER_EMBED = 50
# As wide as one digit, so padded level numbers line the separators up.
FIGURE_SPACE = "\u2007"


def _rewards(interaction: discord.Interaction) -> LevelRewardService:
    return bot_of(interaction).level_rewards


def reward_list_embeds(
    client: discord.Client,
    guild: discord.Guild | None,
    service: LevelRewardService,
) -> list[discord.Embed]:
    """The reward list, one line per level; empty when there are no rewards."""
    rewards = service.rewards
    if not rewards:
        return []
    lines = []
    width = len(str(max(rewards)))
    for lvl in sorted(rewards):
        role_id = rewards[lvl]
        role = guild.get_role(role_id) if guild else None
        value = role.mention if role else str(role_id)
        badge = service.badge(lvl, role)
        if badge:
            value = f"{badge} {value}"
        pad = FIGURE_SPACE * (width - len(str(lvl)))
        lines.append(f"**`{pad}{lvl}`** \u30fb {value}")
    embeds = []
    for chunk in chunked(lines, REWARDS_PER_EMBED):
        embed = new_embed(client, description="\n".join(chunk))
        set_transparent_image(embed, client)
        embeds.append(embed)
    embeds[0].title = t("level.rewards.list.title")
    embeds[-1].set_footer(text=t("level.rewards.list.footer"))
    return embeds


class RewardListRefreshView(discord.ui.View):
    """Persistent refresh button on posted reward lists (one shared custom id)."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        emoji=t("level.rewards.list.refresh_emoji"),
        style=discord.ButtonStyle.secondary,
        custom_id="level_rewards:refresh",
    )
    async def refresh(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        embeds = reward_list_embeds(
            interaction.client, interaction.guild, _rewards(interaction)
        )
        if embeds:
            await interaction.response.edit_message(
                content=None, embeds=embeds, view=self
            )
        else:
            await interaction.response.edit_message(
                content=t("level.rewards.list.empty"), embeds=[], view=self
            )


def register_rewards_group(xp_group: app_commands.Group) -> None:
    rewards_group = app_commands.Group(
        name="rewards",
        description=t("level.rewards.group_description"),
        parent=xp_group,
    )

    @rewards_group.command(
        name="set", description=t("level.rewards.set.description")
    )
    @app_commands.describe(
        level=t("level.rewards.set.param_level"),
        role=t("level.rewards.set.param_role"),
    )
    async def set_reward(
        interaction: discord.Interaction, level: int, role: discord.Role
    ) -> None:
        if not await require_admin(interaction):
            return
        if level < 0:
            level = 0
        service = _rewards(interaction)
        await service.set(level, role.id)
        await interaction.response.send_message(
            t("level.rewards.set.success", level=level, role=role.mention)
        )
        await service.sync_emojis(interaction.client, interaction.guild)

    @rewards_group.command(
        name="remove", description=t("level.rewards.remove.description")
    )
    @app_commands.describe(level=t("level.rewards.remove.param_level"))
    async def remove_reward(
        interaction: discord.Interaction, level: int
    ) -> None:
        if not await require_admin(interaction):
            return
        service = _rewards(interaction)
        if await service.remove(level):
            await interaction.response.send_message(
                t("level.rewards.remove.success", level=level), ephemeral=True
            )
            await service.sync_emojis(interaction.client, interaction.guild)
        else:
            await interaction.response.send_message(
                t("level.rewards.remove.fail", level=level), ephemeral=True
            )

    @rewards_group.command(
        name="list", description=t("level.rewards.list.description")
    )
    async def list_rewards(interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        embeds = reward_list_embeds(
            interaction.client, interaction.guild, _rewards(interaction)
        )
        if not embeds:
            await interaction.response.send_message(t("level.rewards.list.empty"))
            return
        await interaction.response.send_message(
            embeds=embeds, view=RewardListRefreshView()
        )

    @rewards_group.command(
        name="resync", description=t("level.rewards.resync.description")
    )
    async def resync(interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                t("level.rewards.resync.done", count=0), ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)
        service = _rewards(interaction)
        async with session_scope() as session:
            rows = await level_service.all_user_xp(session, guild_id=guild.id)

        members = await resolve_members(guild, [row.user_id for row in rows])
        count = 0
        for user_xp, member in zip(rows, members):
            if member is None:
                continue
            if await sync_member_roles(guild, member, user_xp.level, service):
                count += 1
        await interaction.followup.send(
            t("level.rewards.resync.done", count=count), ephemeral=True
        )

    return rewards_group
