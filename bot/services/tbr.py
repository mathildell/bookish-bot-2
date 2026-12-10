"""Monthly TBR rules (join window, list detection, scoring) and persistence.

A month is identified as ``YYYY-MM``. All boundaries follow the bot-wide daily
reset (:mod:`.reset`).
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import discord
from sqlalchemy import select

from ..db import session_scope
from ..models import TbrEntry, TbrLegend, TbrMonth, TbrSetting
from ..texts import t
from . import level as level_service
from .reset import clock

# Days before the 1st that the window for the month's lists opens.
WINDOW_LEAD_DAYS = 3
DEFAULT_JOIN_DAYS = 7
MIN_JOIN_DAYS = 1
MAX_JOIN_DAYS = 27
DEFAULT_CHAR_LIMIT = 3000
MIN_CHAR_LIMIT = 500
MAX_CHAR_LIMIT = 20000
REMINDER_LEAD = timedelta(days=2)
DEFAULT_MAX_XP = 500
# Paid to everyone taking part, on top of the share earned by completion.
PARTICIPATION_XP = 1000
MIN_MAX_XP = 1
MAX_MAX_XP = 100000
PARTIAL_POINTS = 0.5

STATE_OPEN = "open"
STATE_REVIEW = "review"
STATE_DONE = "done"

STATUS_READ = "read"
STATUS_PARTIAL = "partial"
STATUS_READING = "reading"
STATUS_TBR = "tbr"
STATUSES = (STATUS_READ, STATUS_PARTIAL, STATUS_READING, STATUS_TBR)

_MONTH_NAMES = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
_MONTH_WORDS = {
    **{name: index for index, name in enumerate(_MONTH_NAMES, start=1)},
    **{name[:3]: index for index, name in enumerate(_MONTH_NAMES, start=1)},
    "sept": 9,
}

_HEADING_RE = re.compile(r"^#{1,3} +(.+)$", re.MULTILINE)
_WORD_RE = re.compile(r"[A-Za-z]+")
_MONTH_ID_RE = re.compile(r"(\d{4})-(\d{1,2})")
_EMOJI_CODE_RE = re.compile(r"<a?:(\w+):\d+>")


@dataclass(frozen=True)
class Book:
    title: str
    status: str


@dataclass(frozen=True)
class Tally:
    books: int
    read: int
    partial: int

    @property
    def points(self) -> float:
        return self.read + self.partial * PARTIAL_POINTS

    @property
    def score(self) -> float:
        """Completion between 0 and 1; a list without books scores 0."""
        return self.points / self.books if self.books else 0.0

    def xp(self, max_xp: int) -> int:
        """The share of ``max_xp`` this completion earns."""
        return round(self.score * max_xp)


def reward(tally: Tally, max_xp: int) -> int:
    """Everything a list earns: taking part, plus completion."""
    return PARTICIPATION_XP + tally.xp(max_xp)


def tally_books(books: Sequence[Book]) -> Tally:
    return Tally(
        books=len(books),
        read=sum(book.status == STATUS_READ for book in books),
        partial=sum(book.status == STATUS_PARTIAL for book in books),
    )


def tally_of(entry: TbrEntry) -> Tally:
    return Tally(
        books=entry.books or 0,
        read=entry.read_books or 0,
        partial=entry.partial_books or 0,
    )


@dataclass(frozen=True)
class Standing:
    """One member's result, with the XP position it was awarded from."""

    user_id: int
    tally: Tally
    xp: int
    total_before: int
    frozen: bool

    @property
    def change(self) -> level_service.LevelChangeResult:
        return level_service.preview_level_change(
            level_service.level_from_total_xp(self.total_before),
            self.total_before,
            0 if self.frozen else self.xp,
        )


def standing_of(entry: TbrEntry) -> Standing:
    """The result of an entry that has been paid."""
    return Standing(
        user_id=entry.user_id,
        tally=tally_of(entry),
        xp=entry.xp or 0,
        total_before=entry.total_before or 0,
        frozen=bool(entry.xp_frozen),
    )


def month_id(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def first_day(month: str) -> date:
    year, number = month.split("-")
    return date(int(year), int(number), 1)


def next_month(month: str) -> str:
    following = first_day(month) + timedelta(days=32)
    return month_id(following.year, following.month)


def join_window(month: str, join_days: int) -> tuple[datetime, datetime]:
    """When lists for ``month`` may be posted, as ``[start, end)`` naive UTC."""
    first = first_day(month)
    return (
        clock.start_of(first - timedelta(days=WINDOW_LEAD_DAYS)),
        clock.start_of(first + timedelta(days=join_days + 1)),
    )


def tally_time(month: str) -> datetime:
    """The reset on the 1st of the following month."""
    return clock.start_of(first_day(next_month(month)))


def heading_months(content: str) -> list[int]:
    """Month numbers named in the markdown headings of a message."""
    months: list[int] = []
    for heading in _HEADING_RE.findall(content or ""):
        for word in _WORD_RE.findall(heading):
            number = _MONTH_WORDS.get(word.lower())
            if number is not None and number not in months:
                months.append(number)
    return months


def has_heading(content: str, month: str) -> bool:
    return int(month[5:]) in heading_months(content)


def list_month(content: str, posted_at: datetime, join_days: int) -> str | None:
    """The month a message is a TBR list for, if it was posted in its window."""
    for number in heading_months(content):
        for year in (posted_at.year, posted_at.year + 1, posted_at.year - 1):
            month = month_id(year, number)
            start, end = join_window(month, join_days)
            if start <= posted_at < end:
                return month
    return None


def months_in_play(now: datetime) -> list[str]:
    """The current month, plus the next one once its window has opened."""
    today = clock.day_of(now)
    current = month_id(today.year, today.month)
    following = next_month(current)
    opens, _ = join_window(following, MIN_JOIN_DAYS)
    return [current, following] if now >= opens else [current]


def parse_month(raw: str | None, today: date) -> str | None:
    """Read ``YYYY-MM`` or a month name (the occurrence nearest ``today``)."""
    text = (raw or "").strip().lower()
    if not text:
        return month_id(today.year, today.month)
    match = _MONTH_ID_RE.fullmatch(text)
    if match:
        year, number = int(match.group(1)), int(match.group(2))
        return month_id(year, number) if 1 <= number <= 12 else None
    number = _MONTH_WORDS.get(text)
    if number is None:
        return None
    year = min(
        (today.year - 1, today.year, today.year + 1),
        key=lambda year: abs((date(year, number, 15) - today).days),
    )
    return month_id(year, number)


def shorten_emojis(text: str) -> str:
    """Custom emoji codes as ``:name:``; their long ids confuse small models."""
    return _EMOJI_CODE_RE.sub(r":\1:", text or "")


def content_hash(content: str) -> str:
    return hashlib.sha256((content or "").encode()).hexdigest()


def legend_intact(lines: Sequence[str], content: str) -> bool:
    """Whether every line a legend was read from is still in the post.

    A post without known legend lines never counts as intact, so any change
    to it gets read again.
    """
    # Lines were quoted from the post as the model saw it.
    seen = shorten_emojis(content)
    return bool(lines) and all(line in seen for line in lines)


class TbrService:
    """Settings, months and entries of the monthly TBR."""

    def __init__(self, guild_id: int, client: discord.Client | None = None) -> None:
        self.guild_id = guild_id
        # Used to style the embeds the bot posts on its own.
        self.client = client
        # Builds the button on the long-list warning; set at startup.
        self.warning_view: Callable[[], discord.ui.View] | None = None
        # Builds the buttons on the month-end review; set at startup.
        self.review_view: Callable[[], discord.ui.View] | None = None
        self.forum_channel_id: int | None = None
        self.masterpost_thread_id: int | None = None
        self.join_days = DEFAULT_JOIN_DAYS
        self.char_limit = DEFAULT_CHAR_LIMIT
        self.max_xp = DEFAULT_MAX_XP
        self.welcome_channel_id: int | None = None
        self.welcome_message_id: int | None = None
        self.custom_tracking_emoji: str | None = None
        self.participant_role_id: int | None = None
        # Lists dropped for losing their heading, taken back if an edit restores it.
        self.lapsed: set[int] = set()
        # Serialises tracking changes and the tally against each other.
        self.lock = asyncio.Lock()

    @property
    def tracking_emoji(self) -> str:
        return self.custom_tracking_emoji or t("tbr.tracking_emoji")

    def is_member_thread(self, thread_id: int, parent_id: int | None) -> bool:
        return (
            bool(self.forum_channel_id)
            and parent_id == self.forum_channel_id
            and thread_id != self.masterpost_thread_id
        )

    async def reload(self) -> None:
        async with session_scope() as session:
            row = await self._settings(session)
        self.forum_channel_id = row.forum_channel_id if row else None
        self.masterpost_thread_id = row.masterpost_thread_id if row else None
        self.join_days = (row.join_days if row else None) or DEFAULT_JOIN_DAYS
        self.char_limit = (row.char_limit if row else None) or DEFAULT_CHAR_LIMIT
        self.max_xp = (row.max_xp if row else None) or DEFAULT_MAX_XP
        self.welcome_channel_id = row.welcome_channel_id if row else None
        self.welcome_message_id = row.welcome_message_id if row else None
        self.custom_tracking_emoji = row.tracking_emoji if row else None
        self.participant_role_id = row.participant_role_id if row else None

    async def set_forum_channel(self, channel_id: int) -> None:
        await self._update_settings(forum_channel_id=channel_id)
        self.forum_channel_id = channel_id

    async def set_masterpost(self, thread_id: int) -> None:
        await self._update_settings(masterpost_thread_id=thread_id)
        self.masterpost_thread_id = thread_id

    async def set_join_days(self, days: int) -> None:
        await self._update_settings(join_days=days)
        self.join_days = days

    async def set_char_limit(self, limit: int) -> None:
        await self._update_settings(char_limit=limit)
        self.char_limit = limit

    async def set_max_xp(self, amount: int) -> None:
        await self._update_settings(max_xp=amount)
        self.max_xp = amount

    async def set_tracking_emoji(self, emoji: str | None) -> None:
        await self._update_settings(tracking_emoji=emoji)
        self.custom_tracking_emoji = emoji

    async def set_participant_role(self, role_id: int | None) -> None:
        await self._update_settings(participant_role_id=role_id)
        self.participant_role_id = role_id

    async def participant_ids(self) -> set[int]:
        """Members with a list in a month that has not been published yet."""
        async with session_scope() as session:
            rows = await session.execute(
                select(TbrEntry.user_id)
                .join(TbrMonth, TbrMonth.month == TbrEntry.month)
                .where(TbrMonth.state != STATE_DONE)
            )
            return set(rows.scalars())

    async def set_welcome_message(
        self, channel_id: int | None, message_id: int | None
    ) -> None:
        await self._update_settings(
            welcome_channel_id=channel_id, welcome_message_id=message_id
        )
        self.welcome_channel_id = channel_id
        self.welcome_message_id = message_id

    async def month(self, month: str) -> TbrMonth | None:
        async with session_scope() as session:
            return await session.get(TbrMonth, month)

    async def unfinished_months(self) -> list[TbrMonth]:
        async with session_scope() as session:
            rows = await session.execute(
                select(TbrMonth)
                .where(TbrMonth.state != STATE_DONE)
                .order_by(TbrMonth.month)
            )
            return list(rows.scalars())

    async def update_month(self, month: str, **values) -> None:
        async with session_scope() as session:
            row = await session.get(TbrMonth, month)
            if row is None:
                row = TbrMonth(month=month)
                session.add(row)
            for key, value in values.items():
                setattr(row, key, value)
            await session.commit()

    async def entries(self, month: str) -> list[TbrEntry]:
        return await self._select_entries(TbrEntry.month == month)

    async def entry(self, month: str, user_id: int) -> TbrEntry | None:
        rows = await self._select_entries(
            TbrEntry.month == month, TbrEntry.user_id == user_id
        )
        return rows[0] if rows else None

    async def entries_for_message(self, message_id: int) -> list[TbrEntry]:
        return await self._select_entries(TbrEntry.message_id == message_id)

    async def entries_for_thread(self, thread_id: int) -> list[TbrEntry]:
        return await self._select_entries(TbrEntry.thread_id == thread_id)

    async def entries_for_user(self, user_id: int) -> list[TbrEntry]:
        return await self._select_entries(TbrEntry.user_id == user_id)

    async def save_entry(
        self,
        month: str,
        user_id: int,
        *,
        thread_id: int,
        message_id: int,
        heading_tracked: bool = True,
    ) -> None:
        """Track a list, replacing the member's previous one for the month."""
        async with session_scope() as session:
            if await session.get(TbrMonth, month) is None:
                session.add(TbrMonth(month=month))
            row = (
                await session.execute(
                    select(TbrEntry).where(
                        TbrEntry.month == month, TbrEntry.user_id == user_id
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                row = TbrEntry(month=month, user_id=user_id)
                session.add(row)
            if row.message_id != message_id:
                row.length_warned = False
            row.thread_id = thread_id
            row.message_id = message_id
            row.heading_tracked = heading_tracked
            if not row.paid:
                row.books = row.read_books = row.partial_books = None
            await session.commit()

    async def set_heading_tracked(self, entry_id: int) -> None:
        async with session_scope() as session:
            row = await session.get(TbrEntry, entry_id)
            if row is not None:
                row.heading_tracked = True
                await session.commit()

    async def set_length_warned(self, entry_id: int, warned: bool) -> None:
        async with session_scope() as session:
            row = await session.get(TbrEntry, entry_id)
            if row is None:
                return
            row.length_warned = warned
            await session.commit()

    async def record_tally(self, entry_id: int, tally: Tally) -> None:
        async with session_scope() as session:
            row = await session.get(TbrEntry, entry_id)
            if row is None:
                return
            row.books = tally.books
            row.read_books = tally.read
            row.partial_books = tally.partial
            await session.commit()

    async def delete_entry(self, entry_id: int) -> None:
        async with session_scope() as session:
            row = await session.get(TbrEntry, entry_id)
            if row is not None:
                await session.delete(row)
                await session.commit()

    async def pay(self, entry_id: int) -> level_service.LevelChangeResult | None:
        """Award an entry's XP once; ``None`` when it was already settled.

        A member whose XP is frozen is settled without receiving anything.
        """
        async with session_scope() as session:
            row = await session.get(TbrEntry, entry_id, with_for_update=True)
            if row is None or row.paid:
                return None
            user_xp = await level_service.get_user_xp(
                session, guild_id=self.guild_id, user_id=row.user_id
            )
            row.xp = reward(tally_of(row), self.max_xp)
            row.total_before = user_xp.total_xp if user_xp else 0
            row.xp_frozen = bool(user_xp and user_xp.xp_frozen)
            row.paid = True
            if row.xp_frozen:
                change = standing_of(row).change
            else:
                change = await level_service.add_xp(
                    session,
                    guild_id=self.guild_id,
                    user_id=row.user_id,
                    amount=row.xp,
                )
            await session.commit()
            return change

    async def legend(self, user_id: int) -> TbrLegend | None:
        async with session_scope() as session:
            return await session.get(TbrLegend, user_id)

    async def legends(self) -> list[TbrLegend]:
        async with session_scope() as session:
            rows = await session.execute(select(TbrLegend))
            return list(rows.scalars())

    async def save_legend(
        self,
        user_id: int,
        *,
        thread_id: int,
        pairs: list[dict],
        lines: list[str],
        content: str,
    ) -> None:
        """Store what the first post says, keeping old pairs if it says nothing."""
        async with session_scope() as session:
            row = await session.get(TbrLegend, user_id)
            if row is None:
                row = TbrLegend(user_id=user_id, pairs=[])
                session.add(row)
            row.thread_id = thread_id
            row.pairs = pairs or row.pairs
            row.lines = lines
            row.content_hash = content_hash(content)
            row.stale = False
            await session.commit()

    async def keep_legend(self, user_id: int) -> None:
        """Settle a stale legend whose post can no longer be read."""
        async with session_scope() as session:
            row = await session.get(TbrLegend, user_id)
            if row is not None:
                row.lines = []
                row.stale = False
                await session.commit()

    async def note_first_post(self, thread_id: int, content: str) -> None:
        """Record an edit of a first post, marking its legend stale if needed."""
        digest = content_hash(content)
        async with session_scope() as session:
            rows = await session.execute(
                select(TbrLegend).where(TbrLegend.thread_id == thread_id)
            )
            for row in rows.scalars():
                if row.content_hash == digest:
                    continue
                row.content_hash = digest
                if not legend_intact(row.lines, content):
                    row.stale = True
            await session.commit()

    async def delete_legend(self, user_id: int) -> None:
        async with session_scope() as session:
            row = await session.get(TbrLegend, user_id)
            if row is not None:
                await session.delete(row)
                await session.commit()

    async def projected_standing(self, user_id: int, tally: Tally) -> Standing:
        """What a list would earn its owner if it were paid now."""
        async with session_scope() as session:
            user_xp = await level_service.get_user_xp(
                session, guild_id=self.guild_id, user_id=user_id
            )
        return Standing(
            user_id=user_id,
            tally=tally,
            xp=reward(tally, self.max_xp),
            total_before=user_xp.total_xp if user_xp else 0,
            frozen=bool(user_xp and user_xp.xp_frozen),
        )

    async def _select_entries(self, *conditions) -> list[TbrEntry]:
        async with session_scope() as session:
            rows = await session.execute(
                select(TbrEntry).where(*conditions).order_by(TbrEntry.id)
            )
            return list(rows.scalars())

    async def _settings(self, session) -> TbrSetting | None:
        return (
            await session.execute(select(TbrSetting).limit(1))
        ).scalar_one_or_none()

    async def _update_settings(self, **values) -> None:
        async with session_scope() as session:
            row = await self._settings(session)
            if row is None:
                row = TbrSetting()
                session.add(row)
            for key, value in values.items():
                setattr(row, key, value)
            await session.commit()
