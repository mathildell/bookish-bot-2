"""What the monthly TBR does on Discord: welcome, tracking, roster, tally."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

import discord

from ..models import TbrEntry
from ..notifications import announce_level_up
from ..texts import t
from . import level as level_service
from .channels import resolve_updates_channel
from .embeds import new_embed, set_transparent_image
from .level_rewards import sync_member_roles
from .members import resolve_member_lookups
from .reference import fetch_source_message, repost_and_pin
from .reset import clock, utcnow
from .tbr import (
    PARTICIPATION_XP,
    REMINDER_LEAD,
    STATE_DONE,
    STATE_OPEN,
    STATE_REVIEW,
    Standing,
    Tally,
    TbrService,
    first_day,
    has_heading,
    join_window,
    list_month,
    months_in_play,
    tally_books,
    standing_of,
    tally_of,
    tally_time,
)
from .tbr_reader import TbrReader, TbrReadError
from .text import placement
from .theme_submissions import split_lines

logger = logging.getLogger("bh2.tbr")

MESSAGE_LIMIT = 2000
ROSTER_EMBED_LIMIT = 2750
RESULT_EMBED_LIMIT = 3500
ROSTER_MAX_EMBEDS = 2
ARCHIVED_SCAN_LIMIT = 100
# Members per review message, which keeps each well inside an embed.
REVIEW_PAGE = 15


@dataclass(frozen=True)
class Reading:
    """The outcome of reading one tracked list."""

    entry: TbrEntry
    tally: Tally | None = None
    error: str | None = None
    # The older legend handed to the model alongside the list.
    hints: tuple[dict, ...] = ()


def month_label(month: str) -> str:
    day = first_day(month)
    return t(
        "tbr.month_label",
        month=t(f"components.months.{day.month}"),
        year=day.year,
    )


def _timestamp(moment: datetime, style: str) -> str:
    return f"<t:{int(moment.replace(tzinfo=timezone.utc).timestamp())}:{style}>"


def _naive_utc(moment: datetime) -> datetime:
    return moment.astimezone(timezone.utc).replace(tzinfo=None)


def jump_url(guild_id: int, channel_id: int, message_id: int | None = None) -> str:
    url = f"https://discord.com/channels/{guild_id}/{channel_id}"
    return f"{url}/{message_id}" if message_id else url


async def fetch_thread(
    guild: discord.Guild, thread_id: int | None
) -> discord.Thread | None:
    """The thread, or ``None`` if it no longer exists.

    Other Discord failures propagate so they are not mistaken for a deletion.
    """
    if not thread_id:
        return None
    channel = guild.get_channel_or_thread(thread_id)
    if channel is None:
        try:
            channel = await guild.fetch_channel(thread_id)
        except discord.NotFound:
            return None
    return channel if isinstance(channel, discord.Thread) else None


async def _open_masterpost(
    guild: discord.Guild, service: TbrService
) -> discord.Thread | None:
    try:
        thread = await fetch_thread(guild, service.masterpost_thread_id)
        if thread is not None and thread.archived:
            await thread.edit(archived=False)
    except discord.HTTPException:
        logger.warning("Could not open the TBR masterpost", exc_info=True)
        return None
    return thread


async def _pin(message: discord.Message) -> None:
    try:
        await message.pin()
    except discord.HTTPException:
        logger.warning("Could not pin message %s", message.id, exc_info=True)


async def _open_thread(
    guild: discord.Guild, thread_id: int
) -> discord.Thread | None:
    """A member thread, unarchived so its messages can be reacted to and pinned."""
    thread = await fetch_thread(guild, thread_id)
    if thread is not None and thread.archived:
        await thread.edit(archived=False)
    return thread


def welcome_text(service: TbrService) -> str:
    """The built-in welcome, used while no message has been chosen."""
    return t("tbr.welcome", emoji=service.tracking_emoji, days=service.join_days)


async def welcome_thread(thread: discord.Thread, service: TbrService) -> None:
    """Post and pin the welcome message in a new member thread.

    The admins' chosen message is fetched fresh so edits to it are picked up;
    the built-in text covers it being unset or unusable.
    """
    source = await fetch_source_message(
        service.client,
        service.welcome_channel_id or 0,
        service.welcome_message_id or 0,
    )
    if source is not None and await repost_and_pin(source, thread):
        return
    try:
        message = await thread.send(
            welcome_text(service)
        )
    except discord.HTTPException:
        logger.warning("Could not welcome TBR thread %s", thread.id, exc_info=True)
        return
    await _pin(message)


async def find_candidate(
    thread: discord.Thread, service: TbrService, month: str, user_id: int
) -> discord.Message | None:
    """The earliest message in the thread that qualifies as the month's list."""
    start, end = join_window(month, service.join_days)
    async for message in thread.history(
        after=start.replace(tzinfo=timezone.utc),
        before=end.replace(tzinfo=timezone.utc),
        oldest_first=True,
        limit=None,
    ):
        if message.author.id != user_id:
            continue
        posted_at = _naive_utc(message.created_at)
        if list_month(message.content, posted_at, service.join_days) == month:
            return message
    return None


async def _check_length(
    service: TbrService,
    entry: TbrEntry,
    message: discord.Message | discord.PartialMessage,
    content: str,
) -> None:
    """Flag a list while it is over the length limit.

    The reaction stays for as long as the list is too long; the owner is only
    messaged when it crosses the limit.
    """
    too_long = len(content) > service.char_limit
    emoji = t("tbr.long_list_emoji")
    try:
        if too_long:
            await message.add_reaction(emoji)
            if not entry.length_warned:
                await message.reply(
                    t("tbr.long_list", limit=service.char_limit),
                    mention_author=True,
                    view=service.warning_view() if service.warning_view else None,
                )
        elif entry.length_warned:
            await message.remove_reaction(emoji, service.client.user)
    except discord.HTTPException:
        logger.warning("Could not flag TBR list %s", message.id, exc_info=True)
        return
    if too_long != bool(entry.length_warned):
        await service.set_length_warned(entry.id, too_long)


async def _mark_tracked(
    service: TbrService, month: str, user_id: int, message: discord.Message
) -> None:
    try:
        if getattr(message.channel, "archived", False):
            await message.channel.edit(archived=False)
        await message.add_reaction(service.tracking_emoji)
    except discord.HTTPException:
        logger.warning("Could not mark TBR list %s", message.id, exc_info=True)
    await _pin(message)
    entry = await service.entry(month, user_id)
    if entry is not None:
        await _check_length(service, entry, message, message.content)


async def _unpin_list(guild: discord.Guild, entry: TbrEntry) -> None:
    try:
        thread = await _open_thread(guild, entry.thread_id)
        if thread is not None:
            await thread.get_partial_message(entry.message_id).unpin()
    except discord.NotFound:
        pass
    except discord.HTTPException:
        logger.warning("Could not unpin TBR list %s", entry.message_id, exc_info=True)


async def _unmark(
    guild: discord.Guild, service: TbrService, entry: TbrEntry
) -> None:
    """Take the pin and the bot's reactions off a list it stops tracking."""
    await _unpin_list(guild, entry)
    try:
        thread = await fetch_thread(guild, entry.thread_id)
        if thread is None:
            return
        message = thread.get_partial_message(entry.message_id)
        await message.remove_reaction(service.tracking_emoji, guild.me)
        if entry.length_warned:
            await message.remove_reaction(t("tbr.long_list_emoji"), guild.me)
    except discord.HTTPException:
        logger.debug("Could not remove the TBR reactions", exc_info=True)


def _lost_heading(entry: TbrEntry, content: str) -> bool:
    return bool(entry.heading_tracked) and not has_heading(content, entry.month)


async def _lapse(
    guild: discord.Guild,
    service: TbrService,
    thread: discord.Thread,
    entry: TbrEntry,
) -> None:
    """Stop tracking a list that lost its heading, moving on to any other one."""
    await _replacement(thread, service, entry)
    await _unmark(guild, service, entry)
    service.lapsed.add(entry.message_id)
    await refresh_roster(guild, service, entry.month)


async def _in_review(service: TbrService, month: str) -> bool:
    row = await service.month(month)
    return row is not None and row.state == STATE_REVIEW


async def check_tracked_lists(guild: discord.Guild, service: TbrService) -> None:
    """Catch up on lists of unfinished months: lost headings and missing pins."""
    async with service.lock:
        for row in await service.unfinished_months():
            for entry in await service.entries(row.month):
                try:
                    thread = await fetch_thread(guild, entry.thread_id)
                    if thread is None:
                        continue
                    message = await thread.fetch_message(entry.message_id)
                    if row.state == STATE_OPEN and _lost_heading(
                        entry, message.content
                    ):
                        await _lapse(guild, service, thread, entry)
                        continue
                    if entry.heading_tracked is None and has_heading(
                        message.content, entry.month
                    ):
                        await service.set_heading_tracked(entry.id)
                    if not message.pinned:
                        if thread.archived:
                            await thread.edit(archived=False)
                        await message.pin()
                except discord.NotFound:
                    continue
                except discord.HTTPException:
                    logger.warning(
                        "Could not check TBR list %s", entry.message_id, exc_info=True
                    )


async def _swap_mark(
    guild: discord.Guild, entry: TbrEntry, old: str, new: str
) -> bool:
    try:
        thread = await _open_thread(guild, entry.thread_id)
        if thread is None:
            return False
        message = thread.get_partial_message(entry.message_id)
        await message.add_reaction(new)
        await message.remove_reaction(old, guild.me)
    except discord.HTTPException:
        logger.warning(
            "Could not re-mark TBR list %s", entry.message_id, exc_info=True
        )
        return False
    return True


async def change_tracking_emoji(
    guild: discord.Guild, service: TbrService, emoji: str | None
) -> int:
    """Switch the tracking reaction, moving it on every unfinished month's lists.

    Returns how many lists could not be re-marked.
    """
    async with service.lock:
        old = service.tracking_emoji
        await service.set_tracking_emoji(emoji)
        new = service.tracking_emoji
        if new == old:
            return 0
        failed = 0
        for row in await service.unfinished_months():
            for entry in await service.entries(row.month):
                if not await _swap_mark(guild, entry, old, new):
                    failed += 1
        return failed


async def _track(
    guild: discord.Guild,
    service: TbrService,
    month: str,
    user_id: int,
    message: discord.Message,
) -> None:
    await service.save_entry(
        month,
        user_id,
        thread_id=message.channel.id,
        message_id=message.id,
        heading_tracked=has_heading(message.content, month),
    )
    service.lapsed.discard(message.id)
    await _mark_tracked(service, month, user_id, message)
    await refresh_roster(guild, service, month)


async def consider_message(message: discord.Message, service: TbrService) -> None:
    """Track a new message if it is its author's first list for a month."""
    thread = message.channel
    if (
        not isinstance(thread, discord.Thread)
        or not service.is_member_thread(thread.id, thread.parent_id)
        or message.author.id != thread.owner_id
    ):
        return
    month = list_month(
        message.content, _naive_utc(message.created_at), service.join_days
    )
    if month is None:
        return
    async with service.lock:
        row = await service.month(month)
        if row is not None and row.state == STATE_DONE:
            return
        if await service.entry(month, message.author.id) is not None:
            return
        await _track(message.guild, service, month, message.author.id, message)


async def set_tracking(
    guild: discord.Guild,
    service: TbrService,
    month: str,
    user_id: int,
    message: discord.Message,
) -> None:
    """Track ``message`` for a member on an admin's say-so."""
    async with service.lock:
        previous = await service.entry(month, user_id)
        if previous is not None and previous.message_id != message.id:
            await _unmark(guild, service, previous)
        await _track(guild, service, month, user_id, message)
        await _redraw_review(guild, service, month)


async def remove_tracking(
    guild: discord.Guild, service: TbrService, entry: TbrEntry
) -> None:
    async with service.lock:
        await _unmark(guild, service, entry)
        await service.delete_entry(entry.id)
        await refresh_roster(guild, service, entry.month)
        await _redraw_review(guild, service, entry.month)


async def drop_entries(
    guild: discord.Guild, service: TbrService, entries: list[TbrEntry]
) -> None:
    """Remove unpaid entries of a member who left or a thread that is gone."""
    async with service.lock:
        months = set()
        for entry in entries:
            if not entry.paid:
                await _unmark(guild, service, entry)
                await service.delete_entry(entry.id)
                months.add(entry.month)
        for month in sorted(months):
            await refresh_roster(guild, service, month)
            await _redraw_review(guild, service, month)


async def _replacement(
    thread: discord.Thread, service: TbrService, entry: TbrEntry
) -> discord.Message | None:
    """Move an entry whose list was deleted to the next candidate, or drop it."""
    message = await find_candidate(thread, service, entry.month, entry.user_id)
    if message is None:
        await service.delete_entry(entry.id)
        return None
    await service.save_entry(
        entry.month, entry.user_id, thread_id=thread.id, message_id=message.id
    )
    await _mark_tracked(service, entry.month, entry.user_id, message)
    return message


async def handle_deleted_message(
    guild: discord.Guild, service: TbrService, message_id: int
) -> None:
    async with service.lock:
        for entry in await service.entries_for_message(message_id):
            if entry.paid or await _in_review(service, entry.month):
                continue
            thread = await fetch_thread(guild, entry.thread_id)
            if thread is None:
                await service.delete_entry(entry.id)
            else:
                await _replacement(thread, service, entry)
            await refresh_roster(guild, service, entry.month)


async def handle_edited_message(
    guild: discord.Guild, service: TbrService, message_id: int, content: str
) -> None:
    """Check that an edited list still qualifies, and its length."""
    async with service.lock:
        for entry in await service.entries_for_message(message_id):
            if entry.paid:
                continue
            try:
                thread = await fetch_thread(guild, entry.thread_id)
                if thread is None:
                    continue
                # Under review the month is over, so a new heading changes nothing.
                if _lost_heading(entry, content) and not await _in_review(
                    service, entry.month
                ):
                    await _lapse(guild, service, thread, entry)
                    continue
            except discord.HTTPException:
                logger.warning(
                    "Could not check TBR thread %s", entry.thread_id, exc_info=True
                )
                continue
            await _check_length(
                service, entry, thread.get_partial_message(message_id), content
            )


def _heading(key: str, month: str, emoji: str | None, emoji2: str | None) -> str:
    # A heading in the description, because custom emojis do not render in
    # embed titles.
    first = emoji or t("tbr.default_emoji")
    return t(key, month=month_label(month), emoji=first, emoji2=emoji2 or first)


def _titled_embeds(
    client: discord.Client, heading: str, blocks: list[str], title: str | None = None
) -> list[discord.Embed]:
    embeds = [
        new_embed(
            client, title=title,
            description=f"{heading}\n{block}" if index == 0 else block
        )
        for index, block in enumerate(blocks)
    ]
    for embed in embeds:
        set_transparent_image(embed, client)
    return embeds


def _roster_line(guild_id: int, entry: TbrEntry) -> str:
    return t(
        "tbr.roster.line",
        user=f"<@{entry.user_id}>",
        link=jump_url(guild_id, entry.thread_id, entry.message_id),
    )


def roster_embeds(
    client: discord.Client,
    guild_id: int,
    month: str,
    entries: list[TbrEntry],
    emoji: str | None = None,
    emoji2: str | None = None,
) -> list[discord.Embed]:
    lines = [_roster_line(guild_id, entry) for entry in entries] or [
        t("tbr.roster.empty")
    ]
    blocks = split_lines(lines, ROSTER_EMBED_LIMIT)
    if len(blocks) > ROSTER_MAX_EMBEDS:
        blocks = blocks[:ROSTER_MAX_EMBEDS]
        blocks[-1] += "\n" + t("tbr.roster.truncated")
    return _titled_embeds(
        client, _heading("tbr.roster.title", month, emoji, emoji2), blocks
    )


async def _may_open_roster(service: TbrService, month: str) -> bool:
    """Whether a month's participant list can be posted for the first time.

    The month must have started and every earlier one must be closed, so a new
    list never appears above results that are still to come.
    """
    if utcnow() < clock.start_of(first_day(month)):
        return False
    return all(row.month >= month for row in await service.unfinished_months())


async def sync_participant_role(guild: discord.Guild, service: TbrService) -> None:
    """Give the participant role to whoever has a pending list, take it from the rest."""
    if service.participant_role_id is None:
        return
    role = guild.get_role(service.participant_role_id)
    if role is None:
        logger.warning("TBR participant role %s no longer exists", service.participant_role_id)
        return
    wanted = await service.participant_ids()
    reason = t("tbr.role.audit_reason")
    try:
        for member in list(role.members):
            if member.id not in wanted:
                await member.remove_roles(role, reason=reason)
        for user_id in wanted:
            member = guild.get_member(user_id)
            if member is not None and role not in member.roles:
                await member.add_roles(role, reason=reason)
    except discord.HTTPException:
        logger.warning("Could not update the TBR participant role", exc_info=True)


async def refresh_roster(
    guild: discord.Guild, service: TbrService, month: str
) -> None:
    """Create or update the month's pinned participant list in the masterpost."""
    await sync_participant_role(guild, service)
    thread = await _open_masterpost(guild, service)
    row = await service.month(month)
    if thread is None or row is None or row.state == STATE_DONE:
        return
    entries = await service.entries(month)
    if row.roster_message_id is None and (
        not entries or not await _may_open_roster(service, month)
    ):
        return
    embeds = roster_embeds(
        service.client, guild.id, month, entries, row.emoji, row.emoji2
    )
    try:
        if row.roster_message_id is not None:
            try:
                # Lists posted by earlier versions still carry a button.
                await thread.get_partial_message(row.roster_message_id).edit(
                    embeds=embeds, view=None
                )
                return
            except discord.NotFound:
                pass
        message = await thread.send(embeds=embeds)
    except discord.HTTPException:
        logger.warning("Could not update the TBR participant list", exc_info=True)
        return
    await service.update_month(month, roster_message_id=message.id)
    await _pin(message)


async def update_roster(
    guild: discord.Guild, service: TbrService, month: str
) -> None:
    async with service.lock:
        await refresh_roster(guild, service, month)


async def _unpin_roster(
    thread: discord.Thread, service: TbrService, month: str
) -> None:
    """Unpin a closed month's participant list; the message itself stays."""
    row = await service.month(month)
    if row is None or row.roster_message_id is None:
        return
    try:
        await thread.get_partial_message(row.roster_message_id).unpin()
    except discord.NotFound:
        pass
    except discord.HTTPException:
        logger.warning("Could not unpin the TBR participant list", exc_info=True)


def _progress(reading: Reading) -> str:
    tally = reading.tally
    if tally is None:
        return t("tbr.progress.unknown")
    return t("tbr.progress.counted", read=tally.read, books=tally.books, partial=tally.partial)


def reminder_messages(
    client: discord.Client,
    guild_id: int,
    readings: list[Reading],
    *,
    link: str,
    when: datetime,
    role_id: int | None = None,
) -> list[dict]:
    """The reminder as ``send`` arguments: pings as text, progress in embeds.

    With a participant role the role is pinged instead of each member.
    """
    intro = t(
        "tbr.reminder.content",
        link=link,
        time=_timestamp(when, "f"),
        relative=_timestamp(when, "R"),
    )
    lines = [
        f"{_roster_line(guild_id, reading.entry)} {_progress(reading)}"
        for reading in readings
    ]
    embeds = _titled_embeds(
        client, f"{intro}\n", split_lines(lines, ROSTER_EMBED_LIMIT), t("tbr.reminder.title")
    )

    pings = [""]
    mentions = (
        [f"<@&{role_id}>"]
        if role_id
        else [f"<@{reading.entry.user_id}>" for reading in readings]
    )
    for mention in mentions:
        if len(pings[-1]) + len(mention) + 1 > MESSAGE_LIMIT:
            pings.append("")
        pings[-1] = f"{pings[-1]} {mention}".strip()
    # The first embed goes with the last pings; any further ones follow it.
    messages = [{"content": content} for content in pings]
    messages[-1]["embed"] = embeds[0]
    messages.extend({"embed": embed} for embed in embeds[1:])
    return messages


async def reminder_readings(
    guild: discord.Guild, service: TbrService, reader: TbrReader, month: str
) -> list[Reading]:
    """Where every participant stands, without storing or paying anything.

    Reading takes minutes, so the lock is left free for tracking meanwhile.
    Lists that appear or move during it are shown as not counted.
    """
    before = {entry.id for entry in await service.entries(month)}
    read = {item.entry.id: item for item in await preview(guild, service, reader, month)}
    readings = []
    for entry in await service.entries(month):
        found = read.get(entry.id)
        if found is not None and found.entry.message_id == entry.message_id:
            readings.append(Reading(entry, tally=found.tally, error=found.error))
        elif found is not None or entry.id not in before:
            readings.append(Reading(entry))
        # The rest were left out of the preview: their owner or list is gone.
    return readings


async def send_reminder(
    guild: discord.Guild, service: TbrService, reader: TbrReader, month: str
) -> None:
    readings = await reminder_readings(guild, service, reader, month)
    async with service.lock:
        row = await service.month(month)
        if row is None or row.state != STATE_OPEN or row.reminder_sent:
            return
        if readings:
            thread = await _open_masterpost(guild, service)
            if thread is None:
                return
            messages = reminder_messages(
                service.client,
                guild.id,
                readings,
                link=jump_url(guild.id, thread.id, row.roster_message_id),
                when=tally_time(month),
                role_id=service.participant_role_id,
            )
            try:
                for message in messages:
                    await thread.send(
                        **message,
                        allowed_mentions=discord.AllowedMentions(
                            users=True, roles=True, everyone=False
                        ),
                    )
            except discord.HTTPException:
                logger.warning("Could not post the TBR reminder", exc_info=True)
                return
        await service.update_month(month, reminder_sent=True)


async def _legend_hints(
    thread: discord.Thread,
    service: TbrService,
    reader: TbrReader,
    user_id: int,
) -> tuple[dict, ...]:
    """The member's saved legend, reading the first post only when needed."""
    saved = await service.legend(user_id)
    if saved is not None and not saved.stale and saved.thread_id == thread.id:
        return tuple(saved.pairs)
    previous = tuple(saved.pairs) if saved is not None else ()
    try:
        first = await thread.fetch_message(thread.id)
        legend = reader.read_legend(first.content)
    except discord.NotFound:
        await service.keep_legend(user_id)
        return previous
    except discord.HTTPException:
        logger.warning("Could not open TBR first post %s", thread.id, exc_info=True)
        return previous
    await service.save_legend(
        user_id,
        thread_id=thread.id,
        pairs=legend.pairs,
        lines=legend.lines,
        content=first.content,
    )
    return tuple(legend.pairs) or previous


async def note_first_post(service: TbrService, thread_id: int, content: str) -> None:
    async with service.lock:
        await service.note_first_post(thread_id, content)


async def check_first_posts(guild: discord.Guild, service: TbrService) -> None:
    """Notice first posts edited while the bot was offline."""
    for row in await service.legends():
        try:
            thread = await fetch_thread(guild, row.thread_id)
            if thread is None:
                continue
            first = await thread.fetch_message(row.thread_id)
        except discord.NotFound:
            continue
        except discord.HTTPException:
            logger.warning(
                "Could not check TBR first post %s", row.thread_id, exc_info=True
            )
            continue
        await note_first_post(service, row.thread_id, first.content)


async def _read_entry(
    guild: discord.Guild,
    service: TbrService,
    reader: TbrReader,
    entry: TbrEntry,
    *,
    persist: bool,
) -> Reading | None:
    """Read one list; ``None`` when the entry no longer has a list."""
    try:
        thread = await fetch_thread(guild, entry.thread_id)
        if thread is None:
            if persist:
                await service.delete_entry(entry.id)
            return None
        try:
            message = await thread.fetch_message(entry.message_id)
        except discord.NotFound:
            if persist:
                message = await _replacement(thread, service, entry)
            else:
                message = await find_candidate(
                    thread, service, entry.month, entry.user_id
                )
            if message is None:
                return None
        hints = await _legend_hints(thread, service, reader, entry.user_id)
        tally = tally_books(await reader.read(message.content, hints))
    except TbrReadError as exc:
        return Reading(entry, error=t(exc.key))
    except discord.HTTPException as exc:
        return Reading(entry, error=str(exc))
    if persist:
        await service.record_tally(entry.id, tally)
    return Reading(entry, tally=tally, hints=hints)


async def preview(
    guild: discord.Guild,
    service: TbrService,
    reader: TbrReader,
    month: str,
    user_id: int | None = None,
) -> list[Reading]:
    """Read every list of a month (or one member's) without storing results, paying or posting.

    Legends read on the way are saved, so the tally need not repeat them.
    """
    entries = [
        entry
        for entry in await service.entries(month)
        if user_id is None or entry.user_id == user_id
    ]
    lookups = await resolve_member_lookups(
        guild, [entry.user_id for entry in entries]
    )
    readings = []
    for entry, lookup in zip(entries, lookups):
        if lookup.absent and not entry.paid:
            continue
        reading = await _read_entry(guild, service, reader, entry, persist=False)
        if reading is not None:
            readings.append(reading)
    return readings


def _xp_line(standing: Standing) -> str:
    """The level progress a result bought, worded like the XP leaderboard."""
    change = standing.change
    start = change.old_total_xp - level_service.total_xp_for_level(change.old_level)
    end = change.new_total_xp - level_service.total_xp_for_level(change.new_level)
    needed = level_service.xp_increment_to_reach_level(change.new_level)
    if standing.frozen:
        return t(
            "tbr.leaderboard.frozen",
            frozen=t("level.frozen"),
            xp=standing.xp,
            l=change.old_level,
            n=start,
            needed=needed,
        )
    if change.old_level == change.new_level:
        return t(
            "level.xp.leaderboard.weekly_details_progress",
            l=change.old_level,
            xp=standing.xp,
            n1=start,
            n2=end,
            needed=needed,
        )
    return t(
        "level.xp.leaderboard.weekly_details_levels",
        xp=standing.xp,
        l1=change.old_level,
        l2=change.new_level,
        n1=start,
        n2=end,
        needed=needed,
    )


def ranked_entries(standings: list[Standing]) -> list[str]:
    """Leaderboard blocks, best completion first; ties share a place."""
    ordered = sorted(
        standings,
        key=lambda item: (-item.tally.score, -item.tally.points, item.user_id),
    )
    blocks: list[str] = []
    place = 0
    previous: tuple[float, float] | None = None
    for index, standing in enumerate(ordered):
        tally = standing.tally
        key = (tally.score, tally.points)
        if key != previous:
            place, previous = index, key
        blocks.append(
            "\n".join(
                (
                    t(
                        "tbr.leaderboard.entry" if place < 3 else "tbr.leaderboard.entry_unplaced",
                        place=placement(place),
                        mention=f"<@{standing.user_id}>",
                    ),
                    t(
                        "tbr.leaderboard.completion",
                        percent=round(tally.score * 100),
                        read=tally.read,
                        partial=tally.partial,
                        books=tally.books,
                    ),
                    _xp_line(standing),
                )
            )
        )
    return blocks


def leaderboard_embeds(
    client: discord.Client,
    month: str,
    standings: list[Standing],
    *,
    max_xp: int,
    emoji: str | None = None,
    emoji2: str | None = None,
) -> list[discord.Embed]:
    blocks = split_lines(ranked_entries(standings), RESULT_EMBED_LIMIT)
    if blocks:
        intro = t("tbr.leaderboard.intro", participation=PARTICIPATION_XP, xp=max_xp)
        blocks[0] = intro + "\n\n" + blocks[0]
    return _titled_embeds(
        client, _heading("tbr.leaderboard.title", month, emoji, emoji2), blocks
    )


async def review_rows(
    service: TbrService, readings: list[Reading]
) -> list[tuple[Reading, Standing | None]]:
    """Each list with what it earns, or ``None`` while it has no counts."""
    rows = []
    for reading in readings:
        standing = None
        if reading.entry.paid:
            standing = standing_of(reading.entry)
        elif reading.tally is not None:
            standing = await service.projected_standing(
                reading.entry.user_id, reading.tally
            )
        rows.append((reading, standing))
    return rows


def _review_line(guild_id: int, entry: TbrEntry, standing: Standing | None) -> str:
    line = _roster_line(guild_id, entry)
    if standing is None:
        return f"{line} {t('tbr.review.uncounted')}"
    key = "tbr.review.frozen" if standing.frozen else "tbr.review.xp"
    progress = _progress(Reading(entry, tally=standing.tally))
    return f"{line} {progress} {t(key, xp=standing.xp)}"


def review_embeds(
    client: discord.Client,
    guild_id: int,
    month: str,
    rows: list[tuple[Reading, Standing | None]],
    *,
    publisher: str | None = None,
) -> list[discord.Embed]:
    """The month-end review, one embed per message."""
    if publisher is not None:
        intro = t("tbr.review.published", user=publisher)
    else:
        intro = t("tbr.review.description")
        missing = sum(standing is None for _, standing in rows)
        if missing:
            intro += "\n" + t("tbr.review.missing", count=missing)
    lines = [
        _review_line(guild_id, reading.entry, standing) for reading, standing in rows
    ] or [t("tbr.roster.empty")]
    pages = [
        "\n".join(lines[start : start + REVIEW_PAGE])
        for start in range(0, len(lines), REVIEW_PAGE)
    ]
    pages[0] = f"{intro}\n\n{pages[0]}"
    title = t("tbr.review.title", month=month_label(month))
    embeds = [
        new_embed(client, title=title if index == 0 else None, description=page)
        for index, page in enumerate(pages)
    ]
    for embed in embeds:
        set_transparent_image(embed, client)
    return embeds


async def _stored_rows(
    service: TbrService, month: str
) -> list[tuple[Reading, Standing | None]]:
    return await review_rows(
        service,
        [
            Reading(entry, tally=None if entry.books is None else tally_of(entry))
            for entry in await service.entries(month)
        ],
    )


async def post_review(
    guild: discord.Guild,
    service: TbrService,
    month: str,
    *,
    publisher: str | None = None,
) -> bool:
    """Create or update the month's review in the admins' updates channel.

    The buttons sit on the last message and go away once it is published.
    """
    channel = await resolve_updates_channel(service.client, guild)
    if channel is None:
        logger.error("The TBR review is ready but there is no updates channel")
        return False
    row = await service.month(month)
    previous = list(row.review_message_ids or [])
    embeds = review_embeds(
        service.client,
        guild.id,
        month,
        await _stored_rows(service, month),
        publisher=publisher,
    )
    posted: list[int] = []
    try:
        for index, embed in enumerate(embeds):
            last = index == len(embeds) - 1
            view = service.review_view() if last and publisher is None else None
            if index < len(previous):
                try:
                    await channel.get_partial_message(previous[index]).edit(
                        embed=embed, view=view
                    )
                    posted.append(previous[index])
                    continue
                except discord.NotFound:
                    pass
            extra = {} if view is None else {"view": view}
            message = await channel.send(embed=embed, **extra)
            posted.append(message.id)
        for message_id in previous[len(embeds) :]:
            try:
                await channel.get_partial_message(message_id).delete()
            except discord.NotFound:
                pass
    except discord.HTTPException:
        logger.warning("Could not post the TBR review", exc_info=True)
        # Remember what did go out, so the next attempt edits it.
        posted.extend(previous[len(posted) :])
        await service.update_month(month, review_message_ids=posted or None)
        return False
    await service.update_month(month, review_message_ids=posted)
    return True


async def _redraw_review(
    guild: discord.Guild, service: TbrService, month: str
) -> None:
    if await _in_review(service, month):
        await post_review(guild, service, month)


async def review_month(service: TbrService, message_id: int) -> str | None:
    """The month under review that a message belongs to."""
    for row in await service.unfinished_months():
        if row.state == STATE_REVIEW and message_id in (row.review_message_ids or []):
            return row.month
    return None


async def open_review(
    guild: discord.Guild, service: TbrService, reader: TbrReader, month: str
) -> None:
    """Count every list and hand the month to the admins. Nothing is paid.

    Safe to repeat after an interruption: counted lists are not read again.
    """
    async with service.lock:
        row = await service.month(month)
        if row is None or row.state != STATE_OPEN:
            return
        entries = await service.entries(month)
        lookups = await resolve_member_lookups(
            guild, [entry.user_id for entry in entries]
        )
        for entry, lookup in zip(entries, lookups):
            if lookup.absent and not entry.paid:
                await _unmark(guild, service, entry)
                await service.delete_entry(entry.id)
            elif entry.books is None:
                # A list that cannot be read is left for the admins to count.
                await _read_entry(guild, service, reader, entry, persist=True)
        await service.update_month(month, state=STATE_REVIEW)
        await refresh_roster(guild, service, month)
        await post_review(guild, service, month)


async def _reviewed_entry(
    service: TbrService, month: str, user_id: int
) -> TbrEntry | None:
    """The member's list, if it can still be corrected."""
    if not await _in_review(service, month):
        return None
    entry = await service.entry(month, user_id)
    return None if entry is None or entry.paid else entry


async def set_counts(
    guild: discord.Guild,
    service: TbrService,
    month: str,
    user_id: int,
    tally: Tally,
) -> bool:
    """Replace a list's counts with an admin's."""
    async with service.lock:
        entry = await _reviewed_entry(service, month, user_id)
        if entry is None:
            return False
        await service.record_tally(entry.id, tally)
        await post_review(guild, service, month)
        return True


async def reread(
    guild: discord.Guild,
    service: TbrService,
    reader: TbrReader,
    month: str,
    user_id: int,
) -> Reading | None:
    """Read one list again; its counts stay as they were if that fails.

    ``None`` when there is no list left to read.
    """
    async with service.lock:
        entry = await _reviewed_entry(service, month, user_id)
        if entry is None:
            return None
        reading = await _read_entry(guild, service, reader, entry, persist=True)
        await post_review(guild, service, month)
        return reading


async def publish(
    client: discord.Client,
    guild: discord.Guild,
    service: TbrService,
    month: str,
    publisher: str,
) -> str:
    """Pay and post a reviewed month. Safe to repeat after any interruption.

    Returns ``done``, ``closed`` (not under review), ``uncounted`` (some list
    still has no counts) or ``failed`` (the masterpost could not be posted to).
    """
    async with service.lock:
        row = await service.month(month)
        if row is None or row.state != STATE_REVIEW:
            return "closed"
        masterpost = await _open_masterpost(guild, service)
        if masterpost is None:
            return "failed"

        entries = await service.entries(month)
        lookups = await resolve_member_lookups(
            guild, [entry.user_id for entry in entries]
        )
        members = {}
        for entry, lookup in zip(entries, lookups):
            if lookup.absent and not entry.paid:
                await _unmark(guild, service, entry)
                await service.delete_entry(entry.id)
            else:
                members[entry.user_id] = lookup.member
        entries = await service.entries(month)
        if any(entry.books is None and not entry.paid for entry in entries):
            await post_review(guild, service, month)
            return "uncounted"

        level_ups = []
        for entry in entries:
            change = await service.pay(entry.id)
            member = members.get(entry.user_id)
            if member is None or change is None:
                continue
            if change.new_level != change.old_level:
                await sync_member_roles(
                    guild, member, change.new_level, client.level_rewards
                )
                level_ups.append((member, change.new_level))

        results = [standing_of(entry) for entry in await service.entries(month)]
        if results:
            try:
                ping = (
                    f"<@&{service.participant_role_id}>"
                    if service.participant_role_id
                    else None
                )
                for embed in leaderboard_embeds(
                    client,
                    month,
                    results,
                    max_xp=service.max_xp,
                    emoji=row.emoji,
                    emoji2=row.emoji2,
                ):
                    await masterpost.send(
                        content=ping,
                        embed=embed,
                        allowed_mentions=discord.AllowedMentions(
                            roles=True, users=False, everyone=False
                        ),
                    )
                    ping = None
            except discord.HTTPException:
                logger.warning("Could not post the TBR leaderboard", exc_info=True)
                return "failed"
        await _unpin_roster(masterpost, service, month)
        for entry in await service.entries(month):
            await _unpin_list(guild, entry)
        await post_review(guild, service, month, publisher=publisher)
        await service.update_month(month, state=STATE_DONE)
        await sync_participant_role(guild, service)
        for member, level in level_ups:
            await announce_level_up(masterpost, member, level)
        # Lists held back until this month was closed can go up now.
        for later in await service.unfinished_months():
            await refresh_roster(guild, service, later.month)
        return "done"


async def run_due(
    guild: discord.Guild,
    service: TbrService,
    reader: TbrReader,
    *,
    now: datetime | None = None,
) -> None:
    """Send reminders and open reviews that have come due."""
    now = now or utcnow()
    await sync_participant_role(guild, service)
    # Repairs participant lists that an earlier update failed to reach.
    for row in await service.unfinished_months():
        await update_roster(guild, service, row.month)
    for row in await service.unfinished_months():
        if row.state == STATE_REVIEW:
            if not row.review_message_ids:
                async with service.lock:
                    await _redraw_review(guild, service, row.month)
            continue
        due = tally_time(row.month)
        if now >= due:
            await open_review(guild, service, reader, row.month)
        elif now >= due - REMINDER_LEAD and not row.reminder_sent:
            await send_reminder(guild, service, reader, row.month)


async def _member_threads(
    guild: discord.Guild, service: TbrService
) -> list[discord.Thread]:
    forum = guild.get_channel(service.forum_channel_id or 0)
    if not isinstance(forum, discord.ForumChannel):
        return []
    threads = {thread.id: thread for thread in forum.threads}
    async for thread in forum.archived_threads(limit=ARCHIVED_SCAN_LIMIT):
        threads.setdefault(thread.id, thread)
    return [
        thread
        for thread in threads.values()
        if service.is_member_thread(thread.id, thread.parent_id)
    ]


async def catch_up(
    guild: discord.Guild, service: TbrService, *, now: datetime | None = None
) -> None:
    """Track lists and notice legend edits made while the bot was offline."""
    now = now or utcnow()
    await check_first_posts(guild, service)
    months = months_in_play(now)
    for thread in await _member_threads(guild, service):
        for month in months:
            if join_window(month, service.join_days)[0] > now:
                continue
            try:
                async with service.lock:
                    row = await service.month(month)
                    if row is not None and row.state == STATE_DONE:
                        continue
                    if await service.entry(month, thread.owner_id) is not None:
                        continue
                    message = await find_candidate(
                        thread, service, month, thread.owner_id
                    )
                    if message is not None:
                        await _track(guild, service, month, thread.owner_id, message)
            except discord.HTTPException:
                logger.warning(
                    "Could not scan TBR thread %s", thread.id, exc_info=True
                )
    await check_tracked_lists(guild, service)
