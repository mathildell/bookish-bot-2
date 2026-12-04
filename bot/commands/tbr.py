"""``/tbr``: admin commands for the monthly TBR, and the tally retry button."""

from __future__ import annotations

import discord
from discord import app_commands

from ..client import bot_of
from ..services.embeds import new_embed, set_transparent_image
from ..services.booster_react import parse_emoji
from ..services.reference import fetch_source_message, reference_payload
from ..services.reset import clock
from ..services.tbr import (
    MAX_CHAR_LIMIT,
    MAX_JOIN_DAYS,
    MAX_MAX_XP,
    MIN_CHAR_LIMIT,
    MIN_JOIN_DAYS,
    MIN_MAX_XP,
    STATE_DONE,
    TbrService,
    parse_month,
    standing_of,
    tally_time,
)
from ..services.tbr_events import (
    MESSAGE_LIMIT,
    change_tracking_emoji,
    jump_url,
    leaderboard_embeds,
    month_label,
    fetch_thread,
    preview,
    reminder_messages,
    roster_embeds,
    remove_tracking,
    retry_failed,
    roster_month,
    set_tracking,
    update_roster,
    welcome_text,
)
from ..services.tbr_reader import legend_text
from ..services.theme_submissions import split_lines
from ..texts import t
from .bot_say import parse_message_link
from .checks import can_use_emoji, is_admin, require_admin
from .listing import send_paginated
from .settings import CLEAR

tbr_group = app_commands.Group(name="tbr", description=t("tbr.group_description"))
channel_group = app_commands.Group(
    name="channel", description=t("tbr.channel.group_description"), parent=tbr_group
)
masterpost_group = app_commands.Group(
    name="masterpost",
    description=t("tbr.masterpost.group_description"),
    parent=tbr_group,
)
emoji_group = app_commands.Group(
    name="emoji", description=t("tbr.emoji.group_description"), parent=tbr_group
)
tracking_group = app_commands.Group(
    name="tracking",
    description=t("tbr.tracking.group_description"),
    parent=tbr_group,
)
xp_group = app_commands.Group(
    name="xp", description=t("tbr.xp.group_description"), parent=tbr_group
)
window_group = app_commands.Group(
    name="window", description=t("tbr.window.group_description"), parent=tbr_group
)
welcome_group = app_commands.Group(
    name="welcome",
    description=t("tbr.welcome_message.group_description"),
    parent=tbr_group,
)
limit_group = app_commands.Group(
    name="limit", description=t("tbr.limit.group_description"), parent=tbr_group
)
entry_group = app_commands.Group(
    name="entry", description=t("tbr.entry.group_description"), parent=tbr_group
)


def _service(interaction: discord.Interaction) -> TbrService:
    return bot_of(interaction).tbr


async def _reply(interaction: discord.Interaction, key: str, **values) -> None:
    content = t(key, **values)
    if interaction.response.is_done():
        await interaction.followup.send(content, ephemeral=True)
    else:
        await interaction.response.send_message(content, ephemeral=True)


async def _month_argument(
    interaction: discord.Interaction, raw: str | None
) -> str | None:
    month = parse_month(raw, clock.today())
    if month is None:
        await _reply(interaction, "tbr.errors.bad_month", value=raw)
    return month


async def _is_closed(interaction: discord.Interaction, month: str) -> bool:
    row = await _service(interaction).month(month)
    if row is None or row.state != STATE_DONE:
        return False
    await _reply(interaction, "tbr.errors.month_closed", month=month_label(month))
    return True


async def _linked_message(
    guild: discord.Guild, link: str
) -> discord.Message | None:
    """The message behind a jump link into a thread, archived threads included."""
    parsed = parse_message_link(link)
    if parsed is None:
        return None
    try:
        thread = await fetch_thread(guild, parsed[0])
        return None if thread is None else await thread.fetch_message(parsed[1])
    except discord.HTTPException:
        return None


class TbrRetryView(discord.ui.View):
    """The Retry button on a failed tally alert."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label=t("tbr.failure.retry"),
        style=discord.ButtonStyle.primary,
        custom_id="tbr:retry",
    )
    async def retry(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if not is_admin(interaction):
            await _reply(interaction, "components.permissions.no_permission")
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        bot = bot_of(interaction)
        outcomes = await retry_failed(
            bot, interaction.guild, bot.tbr, bot.tbr_reader, TbrRetryView
        )
        if not outcomes:
            await _reply(interaction, "tbr.failure.nothing")
        for month, done in outcomes:
            key = "tbr.failure.retried" if done else "tbr.failure.retry_failed"
            await _reply(interaction, key, month=month_label(month))


class TbrDismissView(discord.ui.View):
    """Lets a thread's owner delete the long-list warning."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label=t("tbr.dismiss.label"),
        emoji=t("tbr.dismiss.emoji"),
        style=discord.ButtonStyle.secondary,
        custom_id="tbr:dismiss_warning",
    )
    async def dismiss(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        owner_id = getattr(interaction.channel, "owner_id", None)
        if interaction.user.id != owner_id:
            await _reply(interaction, "tbr.dismiss.not_owner")
            return
        await interaction.response.defer()
        try:
            await interaction.message.delete()
        except discord.NotFound:
            pass


class TbrRosterView(discord.ui.View):
    """The refresh button under a month's participant list."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        emoji=t("tbr.roster.refresh_emoji"),
        style=discord.ButtonStyle.secondary,
        custom_id="tbr:refresh_roster",
    )
    async def refresh(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        service = _service(interaction)
        month = await roster_month(service, interaction.message.id)
        if month is None:
            await _reply(interaction, "tbr.roster.closed")
            return
        await interaction.response.defer()
        await update_roster(interaction.guild, service, month)


@channel_group.command(name="set", description=t("tbr.channel.set.description"))
@app_commands.describe(forum=t("tbr.channel.set.param_forum"))
async def set_channel(
    interaction: discord.Interaction, forum: discord.ForumChannel
) -> None:
    if not await require_admin(interaction):
        return
    await _service(interaction).set_forum_channel(forum.id)
    await _reply(interaction, "tbr.channel.set.success", channel=forum.mention)


@masterpost_group.command(
    name="set", description=t("tbr.masterpost.set.description")
)
@app_commands.describe(thread=t("tbr.masterpost.set.param_thread"))
async def set_masterpost(
    interaction: discord.Interaction, thread: discord.Thread
) -> None:
    if not await require_admin(interaction):
        return
    service = _service(interaction)
    if thread.parent_id != service.forum_channel_id:
        await _reply(interaction, "tbr.errors.not_in_forum")
        return
    await service.set_masterpost(thread.id)
    await _reply(interaction, "tbr.masterpost.set.success", thread=thread.mention)


@welcome_group.command(
    name="set", description=t("tbr.welcome_message.set.description")
)
@app_commands.describe(message=t("tbr.welcome_message.set.param_message"))
async def set_welcome(interaction: discord.Interaction, message: str) -> None:
    if not await require_admin(interaction):
        return
    service = _service(interaction)
    if message.strip().lower() == CLEAR:
        await service.set_welcome_message(None, None)
        await _reply(interaction, "tbr.welcome_message.set.cleared")
        return
    parsed = parse_message_link(message)
    if parsed is None:
        await _reply(interaction, "tbr.errors.bad_welcome_link")
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    source = await fetch_source_message(interaction.client, *parsed)
    if source is None or reference_payload(source) is None:
        await _reply(interaction, "tbr.errors.bad_welcome_link")
        return
    await service.set_welcome_message(*parsed)
    await _reply(
        interaction, "tbr.welcome_message.set.success", link=source.jump_url
    )


@emoji_group.command(name="set", description=t("tbr.emoji.set.description"))
@app_commands.describe(
    emoji=t("tbr.emoji.set.param_emoji"),
    emoji2=t("tbr.emoji.set.param_emoji2"),
    month=t("tbr.entry.param_month"),
)
async def set_emoji(
    interaction: discord.Interaction,
    emoji: str,
    emoji2: str | None = None,
    month: str | None = None,
) -> None:
    if not await require_admin(interaction):
        return
    raw: str | None = emoji.strip()
    raw2 = (emoji2 or "").strip() or None
    if raw.lower() == CLEAR:
        raw = raw2 = None
    else:
        try:
            parse_emoji(raw)
            if raw2 is not None:
                parse_emoji(raw2)
        except ValueError:
            await _reply(interaction, "tbr.emoji.set.invalid")
            return
    target_month = await _month_argument(interaction, month)
    if target_month is None or await _is_closed(interaction, target_month):
        return
    service = _service(interaction)
    await interaction.response.defer(ephemeral=True, thinking=True)
    await service.update_month(target_month, emoji=raw, emoji2=raw2)
    await update_roster(interaction.guild, service, target_month)
    await _reply(
        interaction,
        "tbr.emoji.set.success",
        month=month_label(target_month),
        emoji=raw or t("tbr.default_emoji"),
        emoji2=raw2 or raw or t("tbr.default_emoji"),
    )


@tracking_group.command(
    name="set", description=t("tbr.tracking.set.description")
)
@app_commands.describe(emoji=t("tbr.tracking.set.param_emoji"))
async def set_tracking_emoji(interaction: discord.Interaction, emoji: str) -> None:
    if not await require_admin(interaction):
        return
    raw: str | None = emoji.strip()
    await interaction.response.defer(ephemeral=True, thinking=True)
    if raw.lower() == CLEAR:
        raw = None
    else:
        try:
            parsed = parse_emoji(raw)
        except ValueError:
            await _reply(interaction, "tbr.tracking.set.invalid")
            return
        if isinstance(parsed, discord.PartialEmoji) and not await can_use_emoji(
            interaction, parsed
        ):
            await _reply(interaction, "tbr.tracking.set.invalid")
            return
    service = _service(interaction)
    failed = await change_tracking_emoji(interaction.guild, service, raw)
    await _reply(
        interaction, "tbr.tracking.set.success", emoji=service.tracking_emoji
    )
    if failed:
        await _reply(interaction, "tbr.tracking.set.partial", count=failed)


@xp_group.command(name="set", description=t("tbr.xp.set.description"))
@app_commands.describe(amount=t("tbr.xp.set.param_amount"))
async def set_xp(
    interaction: discord.Interaction,
    amount: app_commands.Range[int, MIN_MAX_XP, MAX_MAX_XP],
) -> None:
    if not await require_admin(interaction):
        return
    await _service(interaction).set_max_xp(amount)
    await _reply(interaction, "tbr.xp.set.success", xp=amount)


@window_group.command(name="set", description=t("tbr.window.set.description"))
@app_commands.describe(days=t("tbr.window.set.param_days"))
async def set_window(
    interaction: discord.Interaction,
    days: app_commands.Range[int, MIN_JOIN_DAYS, MAX_JOIN_DAYS],
) -> None:
    if not await require_admin(interaction):
        return
    await _service(interaction).set_join_days(days)
    await _reply(interaction, "tbr.window.set.success", days=days)


@limit_group.command(name="set", description=t("tbr.limit.set.description"))
@app_commands.describe(characters=t("tbr.limit.set.param_characters"))
async def set_limit(
    interaction: discord.Interaction,
    characters: app_commands.Range[int, MIN_CHAR_LIMIT, MAX_CHAR_LIMIT],
) -> None:
    if not await require_admin(interaction):
        return
    await _service(interaction).set_char_limit(characters)
    await _reply(interaction, "tbr.limit.set.success", limit=characters)


@tbr_group.command(name="view", description=t("tbr.view.description"))
async def view(interaction: discord.Interaction) -> None:
    if not await require_admin(interaction):
        return
    service = _service(interaction)
    unset = t("tbr.view.unset")
    await _reply(
        interaction,
        "tbr.view.body",
        forum=f"<#{service.forum_channel_id}>" if service.forum_channel_id else unset,
        masterpost=f"<#{service.masterpost_thread_id}>"
        if service.masterpost_thread_id
        else unset,
        days=service.join_days,
        limit=service.char_limit,
        xp=service.max_xp,
        tracking=service.tracking_emoji,
        welcome=jump_url(
            interaction.guild_id,
            service.welcome_channel_id,
            service.welcome_message_id,
        )
        if service.welcome_message_id
        else t("tbr.view.welcome_default"),
    )


@entry_group.command(name="set", description=t("tbr.entry.set.description"))
@app_commands.describe(
    member=t("tbr.entry.param_member"),
    message=t("tbr.entry.set.param_message"),
    month=t("tbr.entry.param_month"),
)
async def set_entry(
    interaction: discord.Interaction,
    member: discord.Member,
    message: str,
    month: str | None = None,
) -> None:
    if not await require_admin(interaction):
        return
    service = _service(interaction)
    if not service.forum_channel_id or not service.masterpost_thread_id:
        await _reply(interaction, "tbr.errors.not_configured")
        return
    target_month = await _month_argument(interaction, month)
    if target_month is None or await _is_closed(interaction, target_month):
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    found = await _linked_message(interaction.guild, message)
    if (
        found is None
        or found.author.id != member.id
        or not service.is_member_thread(found.channel.id, found.channel.parent_id)
    ):
        await _reply(interaction, "tbr.errors.bad_message", user=member.mention)
        return
    await set_tracking(interaction.guild, service, target_month, member.id, found)
    await _reply(
        interaction,
        "tbr.entry.set.success",
        user=member.mention,
        month=month_label(target_month),
    )


@entry_group.command(name="remove", description=t("tbr.entry.remove.description"))
@app_commands.describe(
    member=t("tbr.entry.param_member"), month=t("tbr.entry.param_month")
)
async def remove_entry(
    interaction: discord.Interaction,
    member: discord.Member,
    month: str | None = None,
) -> None:
    if not await require_admin(interaction):
        return
    target_month = await _month_argument(interaction, month)
    if target_month is None or await _is_closed(interaction, target_month):
        return
    service = _service(interaction)
    entry = await service.entry(target_month, member.id)
    values = {"user": member.mention, "month": month_label(target_month)}
    if entry is None:
        await _reply(interaction, "tbr.errors.no_entry", **values)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    await remove_tracking(interaction.guild, service, entry)
    await _reply(interaction, "tbr.entry.remove.success", **values)


async def _send_lines(
    interaction: discord.Interaction, title: str, lines: list[str]
) -> None:
    pages = []
    for block in split_lines(lines, 2000):
        embed = new_embed(interaction.client, title=title, description=block)
        set_transparent_image(embed, interaction.client)
        pages.append([embed])
    await send_paginated(interaction, pages, len(lines))


@entry_group.command(name="list", description=t("tbr.entry.list.description"))
@app_commands.describe(month=t("tbr.entry.param_month"))
async def list_entries(
    interaction: discord.Interaction, month: str | None = None
) -> None:
    if not await require_admin(interaction):
        return
    target_month = await _month_argument(interaction, month)
    if target_month is None:
        return
    entries = await _service(interaction).entries(target_month)
    if not entries:
        await _reply(
            interaction, "tbr.entry.list.empty", month=month_label(target_month)
        )
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    lines = [
        t(
            "tbr.entry.list.line",
            user=f"<@{entry.user_id}>",
            link=jump_url(interaction.guild_id, entry.thread_id, entry.message_id),
        )
        for entry in entries
    ]
    await _send_lines(
        interaction,
        t("tbr.entry.list.title", month=month_label(target_month)),
        lines,
    )


def _inert(view: discord.ui.View) -> discord.ui.View:
    """The buttons as members will see them, unclickable in a preview."""
    for child in view.children:
        child.disabled = True
    return view


async def _preview_participants(interaction: discord.Interaction, month: str) -> None:
    bot = bot_of(interaction)
    row = await bot.tbr.month(month)
    embeds = roster_embeds(
        bot,
        interaction.guild_id,
        month,
        await bot.tbr.entries(month),
        row.emoji if row else None,
        row.emoji2 if row else None,
    )
    await interaction.followup.send(
        embeds=embeds, view=_inert(TbrRosterView()), ephemeral=True
    )


async def _preview_reminder(interaction: discord.Interaction, month: str) -> None:
    service = _service(interaction)
    entries = await service.entries(month)
    if not service.masterpost_thread_id:
        await _reply(interaction, "tbr.errors.not_configured")
        return
    if not entries:
        await _reply(interaction, "tbr.entry.list.empty", month=month_label(month))
        return
    row = await service.month(month)
    link = jump_url(
        interaction.guild_id,
        service.masterpost_thread_id,
        row.roster_message_id if row else None,
    )
    for content in reminder_messages(
        [entry.user_id for entry in entries], link=link, when=tally_time(month)
    ):
        await interaction.followup.send(
            content,
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=True,
        )


async def _preview_welcome(interaction: discord.Interaction, month: str) -> None:
    service = _service(interaction)
    source = await fetch_source_message(
        interaction.client,
        service.welcome_channel_id or 0,
        service.welcome_message_id or 0,
    )
    payload = reference_payload(source) if source is not None else None
    if payload is None:
        payload = {"content": welcome_text(service)}
    await interaction.followup.send(
        **{key: value for key, value in payload.items() if value is not None},
        allowed_mentions=discord.AllowedMentions.none(),
        ephemeral=True,
    )


async def _preview_long_list(interaction: discord.Interaction, month: str) -> None:
    await interaction.followup.send(
        t("tbr.long_list", limit=_service(interaction).char_limit),
        view=_inert(TbrDismissView()),
        ephemeral=True,
    )


async def _preview_results(interaction: discord.Interaction, month: str) -> None:
    bot = bot_of(interaction)
    readings = await preview(interaction.guild, bot.tbr, bot.tbr_reader, month)
    if not readings:
        await _reply(interaction, "tbr.entry.list.empty", month=month_label(month))
        return
    standings = [
        standing_of(r.entry)
        if r.entry.paid
        else await bot.tbr.projected_standing(r.entry.user_id, r.tally)
        for r in readings
        if r.tally is not None
    ]
    row = await bot.tbr.month(month)
    # Each embed is sent on its own, exactly as the tally posts them.
    if standings:
        for embed in leaderboard_embeds(
            bot,
            month,
            standings,
            max_xp=bot.tbr.max_xp,
            emoji=row.emoji if row else None,
            emoji2=row.emoji2 if row else None,
        ):
            await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await _reply(interaction, "tbr.dryrun.empty")
    legends = [
        t(
            "tbr.dryrun.legend",
            user=f"<@{r.entry.user_id}>",
            legend=legend_text(r.hints),
        )
        for r in readings
        if r.hints
    ]
    for block in split_lines(legends, MESSAGE_LIMIT):
        await interaction.followup.send(
            block,
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=True,
        )
    failures = [
        t("tbr.dryrun.failed", user=f"<@{r.entry.user_id}>", error=r.error)
        for r in readings
        if r.error is not None
    ]
    for block in split_lines(failures, MESSAGE_LIMIT):
        await interaction.followup.send(block, ephemeral=True)


PREVIEWS = {
    "results": _preview_results,
    "participants": _preview_participants,
    "reminder": _preview_reminder,
    "welcome": _preview_welcome,
    "long_list": _preview_long_list,
}


@tbr_group.command(name="dryrun", description=t("tbr.dryrun.description"))
@app_commands.describe(
    message=t("tbr.dryrun.param_message"), month=t("tbr.entry.param_month")
)
@app_commands.choices(
    message=[
        app_commands.Choice(name=t(f"tbr.dryrun.choices.{key}"), value=key)
        for key in PREVIEWS
    ]
)
async def dryrun(
    interaction: discord.Interaction,
    message: str = "results",
    month: str | None = None,
) -> None:
    if not await require_admin(interaction):
        return
    target_month = await _month_argument(interaction, month)
    if target_month is None:
        return
    # Ephemeral followups only: a dry run must not show anything to members.
    await interaction.response.defer(ephemeral=True, thinking=True)
    await PREVIEWS[message](interaction, target_month)
