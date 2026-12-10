"""``/tbr``: admin commands for the monthly TBR, and the month-end review."""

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
    PARTICIPATION_XP,
    STATE_DONE,
    Tally,
    TbrService,
    parse_month,
    tally_of,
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
    publish,
    reread,
    reminder_messages,
    reminder_readings,
    roster_embeds,
    remove_tracking,
    review_embeds,
    review_month,
    review_rows,
    set_counts,
    set_tracking,
    sync_participant_role,
    update_roster,
    welcome_text,
)
from ..services.tbr_reader import legend_text
from ..services.theme_submissions import split_lines
from ..texts import t
from .bot_say import parse_message_link
from .checks import can_use_emoji, require_admin
from .listing import send_paginated
from .settings import CLEAR
from .views import ExpiringView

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
role_group = app_commands.Group(
    name="role", description=t("tbr.role.group_description"), parent=tbr_group
)
limit_group = app_commands.Group(
    name="limit", description=t("tbr.limit.group_description"), parent=tbr_group
)
planning_group = app_commands.Group(
    name="planning",
    description=t("tbr.planning.group_description"),
    parent=tbr_group,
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


PICKER_TIMEOUT_SECONDS = 600
MAX_BOOKS = 999


def parse_counts(read: str, partial: str, books: str) -> Tally | None:
    """An admin's counts, or ``None`` if they cannot describe a list."""
    values = [value.strip() for value in (read, partial, books)]
    if not all(value.isascii() and value.isdigit() for value in values):
        return None
    read_count, partial_count, book_count = (int(value) for value in values)
    if read_count + partial_count > book_count or book_count > MAX_BOOKS:
        return None
    return Tally(books=book_count, read=read_count, partial=partial_count)


class TbrCountsModal(discord.ui.Modal):
    def __init__(self, month: str, user_id: int, current: Tally | None) -> None:
        super().__init__(title=t("tbr.review.counts.title"))
        self.month = month
        self.user_id = user_id
        self.inputs = []
        for name in ("read", "partial", "books"):
            field = discord.ui.TextInput(
                default=None if current is None else str(getattr(current, name)),
                max_length=3,
            )
            self.inputs.append(field)
            self.add_item(
                discord.ui.Label(text=t(f"tbr.review.counts.{name}"), component=field)
            )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        tally = parse_counts(*(field.value for field in self.inputs))
        if tally is None:
            await _reply(interaction, "tbr.review.counts.invalid")
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        saved = await set_counts(
            interaction.guild,
            _service(interaction),
            self.month,
            self.user_id,
            tally,
        )
        key = "tbr.review.counts.saved" if saved else "tbr.review.not_listed"
        await _reply(interaction, key, user=f"<@{self.user_id}>")


class TbrMemberPicker(ExpiringView):
    """Asks which member's list to correct or read again."""

    def __init__(self, month: str, action: str) -> None:
        super().__init__(timeout=PICKER_TIMEOUT_SECONDS)
        self.month = month
        self.action = action
        select = discord.ui.UserSelect(placeholder=t("tbr.review.pick"))
        select.callback = self._picked
        self.select = select
        self.add_item(select)

    async def _picked(self, interaction: discord.Interaction) -> None:
        if not await require_admin(interaction):
            return
        member = self.select.values[0]
        entry = await _service(interaction).entry(self.month, member.id)
        if entry is None or entry.paid:
            await _reply(interaction, "tbr.review.not_listed", user=member.mention)
            return
        if self.action == "adjust":
            current = None if entry.books is None else tally_of(entry)
            await interaction.response.send_modal(
                TbrCountsModal(self.month, member.id, current)
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        bot = bot_of(interaction)
        reading = await reread(
            interaction.guild, bot.tbr, bot.tbr_reader, self.month, member.id
        )
        if reading is None:
            await _reply(interaction, "tbr.review.not_listed", user=member.mention)
        elif reading.error is not None:
            await _reply(
                interaction,
                "tbr.review.reread_failed",
                user=member.mention,
                error=reading.error,
            )
        else:
            await _reply(interaction, "tbr.review.reread_done", user=member.mention)


class TbrReviewView(discord.ui.View):
    """The buttons under the month-end review."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def _month(self, interaction: discord.Interaction) -> str | None:
        if not await require_admin(interaction):
            return None
        month = await review_month(_service(interaction), interaction.message.id)
        if month is None:
            await _reply(interaction, "tbr.review.closed")
        return month

    async def _pick(self, interaction: discord.Interaction, action: str) -> None:
        month = await self._month(interaction)
        if month is None:
            return
        picker = TbrMemberPicker(month, action)
        await interaction.response.send_message(view=picker, ephemeral=True)
        picker.message = await interaction.original_response()

    @discord.ui.button(
        label=t("tbr.review.adjust"),
        style=discord.ButtonStyle.secondary,
        custom_id="tbr:review:adjust",
    )
    async def adjust(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._pick(interaction, "adjust")

    @discord.ui.button(
        label=t("tbr.review.reread"),
        style=discord.ButtonStyle.secondary,
        custom_id="tbr:review:reread",
    )
    async def read_again(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._pick(interaction, "reread")

    @discord.ui.button(
        label=t("tbr.review.publish"),
        style=discord.ButtonStyle.success,
        custom_id="tbr:review:publish",
    )
    async def publish_results(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        month = await self._month(interaction)
        if month is None:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        bot = bot_of(interaction)
        outcome = await publish(
            bot, interaction.guild, bot.tbr, month, interaction.user.mention
        )
        await _reply(
            interaction, f"tbr.review.outcome.{outcome}", month=month_label(month)
        )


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


@role_group.command(name="set", description=t("tbr.role.set.description"))
@app_commands.describe(role=t("tbr.role.set.param_role"))
async def set_role(interaction: discord.Interaction, role: discord.Role) -> None:
    if not await require_admin(interaction):
        return
    service = _service(interaction)
    previous = service.participant_role_id
    await interaction.response.defer(ephemeral=True, thinking=True)
    await service.set_participant_role(role.id)
    if previous not in (None, role.id):
        old = interaction.guild.get_role(previous)
        if old is not None:
            for member in list(old.members):
                await member.remove_roles(old, reason=t("tbr.role.audit_reason"))
    await sync_participant_role(interaction.guild, service)
    await _reply(interaction, "tbr.role.set.success", role=role.mention)


EMOJI_TRACKING = "tracking"
EMOJI_PARTICIPANTS = "participants"


async def _usable_emoji(interaction: discord.Interaction, raw: str) -> bool:
    """Whether ``raw`` is an emoji the bot can react with."""
    try:
        parsed = parse_emoji(raw)
    except ValueError:
        return False
    return not isinstance(parsed, discord.PartialEmoji) or await can_use_emoji(
        interaction, parsed
    )


async def _set_tracking_mark(
    interaction: discord.Interaction, raw: str | None
) -> None:
    if raw is not None and not await _usable_emoji(interaction, raw):
        await _reply(interaction, "tbr.emoji.set.invalid")
        return
    service = _service(interaction)
    failed = await change_tracking_emoji(interaction.guild, service, raw)
    await _reply(
        interaction, "tbr.emoji.set.tracking_success", emoji=service.tracking_emoji
    )
    if failed:
        await _reply(interaction, "tbr.emoji.set.partial", count=failed)


async def _set_participants_emoji(
    interaction: discord.Interaction,
    raw: str | None,
    raw2: str | None,
    month: str | None,
) -> None:
    if raw is None:
        raw2 = None
    else:
        for value in filter(None, (raw, raw2)):
            if not await _usable_emoji(interaction, value):
                await _reply(interaction, "tbr.emoji.set.invalid")
                return
    target_month = await _month_argument(interaction, month)
    if target_month is None or await _is_closed(interaction, target_month):
        return
    service = _service(interaction)
    await service.update_month(target_month, emoji=raw, emoji2=raw2)
    await update_roster(interaction.guild, service, target_month)
    await _reply(
        interaction,
        "tbr.emoji.set.participants_success",
        month=month_label(target_month),
        emoji=raw or t("tbr.default_emoji"),
        emoji2=raw2 or raw or t("tbr.default_emoji"),
    )


@emoji_group.command(name="set", description=t("tbr.emoji.set.description"))
@app_commands.describe(
    kind=t("tbr.emoji.set.param_kind"),
    emoji=t("tbr.emoji.set.param_emoji"),
    emoji2=t("tbr.emoji.set.param_emoji2"),
    month=t("tbr.emoji.set.param_month"),
)
@app_commands.choices(
    kind=[
        app_commands.Choice(name=t(f"tbr.emoji.set.kinds.{key}"), value=key)
        for key in (EMOJI_TRACKING, EMOJI_PARTICIPANTS)
    ]
)
async def set_emoji(
    interaction: discord.Interaction,
    kind: str,
    emoji: str,
    emoji2: str | None = None,
    month: str | None = None,
) -> None:
    if not await require_admin(interaction):
        return
    raw: str | None = emoji.strip()
    if raw.lower() == CLEAR:
        raw = None
    await interaction.response.defer(ephemeral=True, thinking=True)
    if kind == EMOJI_TRACKING:
        # One mark for every month, and a single reaction: the rest is ignored.
        await _set_tracking_mark(interaction, raw)
    else:
        await _set_participants_emoji(
            interaction, raw, (emoji2 or "").strip() or None, month
        )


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
        participation=PARTICIPATION_XP,
        tracking=service.tracking_emoji,
        role=f"<@&{service.participant_role_id}>"
        if service.participant_role_id
        else unset,
        welcome=jump_url(
            interaction.guild_id,
            service.welcome_channel_id,
            service.welcome_message_id,
        )
        if service.welcome_message_id
        else t("tbr.view.welcome_default"),
    )


@planning_group.command(name="set", description=t("tbr.planning.set.description"))
@app_commands.describe(
    member=t("tbr.planning.param_member"),
    message=t("tbr.planning.set.param_message"),
    month=t("tbr.planning.param_month"),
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
        "tbr.planning.set.success",
        user=member.mention,
        month=month_label(target_month),
    )


@planning_group.command(name="remove", description=t("tbr.planning.remove.description"))
@app_commands.describe(
    member=t("tbr.planning.param_member"), month=t("tbr.planning.param_month")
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
    await _reply(interaction, "tbr.planning.remove.success", **values)


async def _send_lines(
    interaction: discord.Interaction, title: str, lines: list[str]
) -> None:
    pages = []
    for block in split_lines(lines, 2000):
        embed = new_embed(interaction.client, title=title, description=block)
        set_transparent_image(embed, interaction.client)
        pages.append([embed])
    await send_paginated(interaction, pages, len(lines))


@planning_group.command(name="list", description=t("tbr.planning.list.description"))
@app_commands.describe(month=t("tbr.planning.param_month"))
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
            interaction, "tbr.planning.list.empty", month=month_label(target_month)
        )
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    lines = [
        t(
            "tbr.planning.list.line",
            user=f"<@{entry.user_id}>",
            link=jump_url(interaction.guild_id, entry.thread_id, entry.message_id),
        )
        for entry in entries
    ]
    await _send_lines(
        interaction,
        t("tbr.planning.list.title", month=month_label(target_month)),
        lines,
    )


def _inert(view: discord.ui.View) -> discord.ui.View:
    """The buttons as members will see them, unclickable in a preview."""
    for child in view.children:
        child.disabled = True
    return view


async def _preview_participants(interaction: discord.Interaction, month: str, member: discord.Member | None = None) -> None:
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
    await interaction.followup.send(embeds=embeds, ephemeral=True)


async def _preview_reminder(interaction: discord.Interaction, month: str, member: discord.Member | None = None) -> None:
    bot = bot_of(interaction)
    if not bot.tbr.masterpost_thread_id:
        await _reply(interaction, "tbr.errors.not_configured")
        return
    readings = await reminder_readings(
        interaction.guild, bot.tbr, bot.tbr_reader, month
    )
    if not readings:
        await _reply(interaction, "tbr.planning.list.empty", month=month_label(month))
        return
    row = await bot.tbr.month(month)
    link = jump_url(
        interaction.guild_id,
        bot.tbr.masterpost_thread_id,
        row.roster_message_id if row else None,
    )
    for message in reminder_messages(
        bot, interaction.guild_id, readings, link=link, when=tally_time(month)
    ):
        await interaction.followup.send(
            **message,
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=True,
        )


async def _preview_welcome(interaction: discord.Interaction, month: str, member: discord.Member | None = None) -> None:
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


async def _preview_long_list(interaction: discord.Interaction, month: str, member: discord.Member | None = None) -> None:
    await interaction.followup.send(
        t("tbr.long_list", limit=_service(interaction).char_limit),
        view=_inert(TbrDismissView()),
        ephemeral=True,
    )


async def _preview_results(interaction: discord.Interaction, month: str, member: discord.Member | None = None) -> None:
    bot = bot_of(interaction)
    readings = await preview(
        interaction.guild,
        bot.tbr,
        bot.tbr_reader,
        month,
        user_id=member.id if member else None,
    )
    if not readings:
        if member is not None:
            await _reply(
                interaction,
                "tbr.dryrun.no_member_list",
                user=member.mention,
                month=month_label(month),
            )
        else:
            await _reply(
                interaction, "tbr.planning.list.empty", month=month_label(month)
            )
        return
    rows = await review_rows(bot.tbr, readings)
    # First the admins' review as the tally would post it, then the results.
    embeds = review_embeds(bot, interaction.guild_id, month, rows)
    for index, embed in enumerate(embeds):
        extra = {}
        if index == len(embeds) - 1:
            extra["view"] = _inert(TbrReviewView())
        await interaction.followup.send(embed=embed, ephemeral=True, **extra)
    standings = [standing for _, standing in rows if standing is not None]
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
    message=t("tbr.dryrun.param_message"),
    month=t("tbr.planning.param_month"),
    user=t("tbr.dryrun.param_user"),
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
    user: discord.Member | None = None,
) -> None:
    if not await require_admin(interaction):
        return
    if user is not None and message != "results":
        await _reply(interaction, "tbr.dryrun.member_results_only")
        return
    target_month = await _month_argument(interaction, month)
    if target_month is None:
        return
    # Ephemeral followups only: a dry run must not show anything to members.
    await interaction.response.defer(ephemeral=True, thinking=True)
    await PREVIEWS[message](interaction, target_month, user)
