"""Unit tests for the pure logic behind the booster commands.

Run from the repository root::

    python -m unittest discover -s tests -v

No network, database or Discord connection is required: the tests build small
stand-in objects and assert on the resulting embeds/values.
"""

from __future__ import annotations

import datetime
import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from bot import main as bot_main
from bot import db as db_module
from bot import notifications
from bot.commands import booster_react as react_cmds
from bot.commands import booster_role as role_cmds
from bot.commands import level as level_cmds
from bot.commands import bot_say as say_cmds
from bot.commands.bot import bot_group
from bot.commands import settings as settings_cmds
from bot.commands import intro as intro_cmds
from bot.commands.listing import (
    Paginator,
    boost_value,
    chunked,
    parse_hex_colour,
)
from bot.services import level as level_service
from bot.services.booster_react import (
    BoosterReactService,
    build_identifiers,
    clean_identifier,
    merge_identifiers,
    parse_emoji,
)
from bot.services import reviews as reviews_service
from bot.services import reference as reference_service
from bot.services import intro as intro_service
from bot.commands import releases as release_cmds
from bot.services import release_sources
from bot.services import releases as release_service
from bot.services.release_sources import BookData
from bot.services.level_rewards import LevelRewardService, sync_member_roles
from bot.services.members import resolve_member_lookups, resolve_members
from bot.services.reviews import FeedData, FeedEntry
from bot.services.text import ordinal
from bot.services.streaks import ClosedStreak
from bot.texts import t

ROOT = Path(__file__).resolve().parent.parent

_spec = importlib.util.spec_from_file_location(
    "import_old_xp", ROOT / "scripts" / "import_old_xp.py"
)
import_old_xp = importlib.util.module_from_spec(_spec)
sys.modules["import_old_xp"] = import_old_xp
_spec.loader.exec_module(import_old_xp)

_spec = importlib.util.spec_from_file_location(
    "import_old_intros", ROOT / "scripts" / "import_old_intros.py"
)
import_old_intros = importlib.util.module_from_spec(_spec)
sys.modules["import_old_intros"] = import_old_intros
_spec.loader.exec_module(import_old_intros)


class FakeClient:
    transparent_embed_image = "https://example.com/bg.png"
    default_embed_color = discord.Colour(0x97A97C)


class FakeMember:
    display_name = "Alice"
    premium_since: datetime.datetime | None = None
    display_avatar = None


class FakeColour:
    def __init__(self, value: int) -> None:
        self.value = value


class FakeRole:
    mention = "<@&5>"
    colour = FakeColour(0xFF00FF)
    secondary_colour: FakeColour | None = None
    display_icon: str | None = "😀"


class FakeRow:
    def __init__(self, **kwargs) -> None:
        self.discord_user_id = 7
        self.role_id = 5
        self.emoji = "😀"
        self.identifiers: list[str] = []
        self.__dict__.update(kwargs)


class ParseEmojiTests(unittest.TestCase):
    def test_custom_emoji(self) -> None:
        parsed = parse_emoji("<:blob:12345>")
        self.assertIsInstance(parsed, discord.PartialEmoji)
        self.assertEqual(parsed.name, "blob")
        self.assertEqual(parsed.id, 12345)

    def test_animated_emoji(self) -> None:
        parsed = parse_emoji("<a:dance:999>")
        self.assertTrue(parsed.animated)
        self.assertEqual(parsed.id, 999)

    def test_unicode_emoji_is_returned_as_is(self) -> None:
        self.assertEqual(parse_emoji("😀"), "😀")

    def test_zwj_sequence_is_accepted(self) -> None:
        family = "\U0001f469\u200d\U0001f469\u200d\U0001f467"
        self.assertEqual(parse_emoji(family), family)

    def test_skin_tone_modifier_is_accepted(self) -> None:
        wave = "\U0001f44b\U0001f3fd"
        self.assertEqual(parse_emoji(wave), wave)

    def test_keycap_and_variation_selector_are_accepted(self) -> None:
        for value in ("1\ufe0f\u20e3", "\u2764\ufe0f", "\U0001f1fa\U0001f1f8"):
            with self.subTest(value=value):
                self.assertEqual(parse_emoji(value), value)

    def test_plain_text_is_rejected(self) -> None:
        for value in ("hello", "cat", ":cat:", "aa"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_emoji(value)

    def test_empty_emoji_raises(self) -> None:
        with self.assertRaises(ValueError):
            parse_emoji("")


class CleanIdentifierTests(unittest.TestCase):
    def test_strips_disallowed_characters(self) -> None:
        self.assertEqual(clean_identifier("  Foo_Bar!!  "), "foo_bar")

    def test_collapses_whitespace(self) -> None:
        self.assertEqual(clean_identifier("a  b\t c"), "a b c")

    def test_drops_non_ascii(self) -> None:
        self.assertEqual(clean_identifier("Joé"), "jo")


class BuildIdentifiersTests(unittest.TestCase):
    def test_order_and_deduplication(self) -> None:
        identifiers = build_identifiers(
            42, "global", "ServerNick", "Bookish, global , Extra"
        )
        self.assertEqual(identifiers[0], "42")
        self.assertIn("ServerNick", identifiers)
        self.assertIn("Extra", identifiers)
        self.assertEqual(identifiers.count("global"), 1)
        self.assertEqual(identifiers.count("Extra"), 1)

    def test_skips_nickname_equal_to_username(self) -> None:
        identifiers = build_identifiers(1, "alice", "Alice", "alice")
        self.assertEqual(
            [value.lower() for value in identifiers].count("alice"), 1
        )


class MergeIdentifiersTests(unittest.TestCase):
    def test_keeps_existing_identifiers_when_no_nicknames_are_given(self) -> None:
        existing = ["7", "Old Name", "old_username"]
        self.assertEqual(
            merge_identifiers(
                existing,
                discord_user_id=7,
                username="new_username",
                display_name="New Name",
                nicknames=None,
            ),
            existing,
        )

    def test_rebuilds_identifiers_when_nicknames_are_given(self) -> None:
        identifiers = merge_identifiers(
            ["7", "Old Name"],
            discord_user_id=7,
            username="new_username",
            display_name="New Name",
            nicknames="Alias",
        )
        self.assertEqual(identifiers[0], "7")
        self.assertIn("New Name", identifiers)
        self.assertIn("Alias", identifiers)
        self.assertNotIn("Old Name", identifiers)

    def test_new_registration_always_builds_identifiers(self) -> None:
        identifiers = merge_identifiers(
            None,
            discord_user_id=7,
            username="alice",
            display_name="Alice",
            nicknames=None,
        )
        self.assertIn("7", identifiers)
        self.assertIn("Alice", identifiers)


class FindMatchesTests(unittest.TestCase):
    def _service(self) -> BoosterReactService:
        service = BoosterReactService()
        leah = FakeRow(
            discord_user_id=7,
            identifiers=build_identifiers(7, "leah", "Leah", None),
        )
        bella = FakeRow(
            discord_user_id=8,
            identifiers=build_identifiers(8, "bella", "Bella", None),
        )
        service._records = {
            7: service._build_entry(leah),
            8: service._build_entry(bella),
        }
        return service

    def test_matches_identifier(self) -> None:
        service = self._service()
        matches = service.find_matches("hey Leah how are you")
        self.assertEqual([m["discord_user_id"] for m in matches], [7])

    def test_matches_everyone_mentioned(self) -> None:
        service = self._service()
        matches = service.find_matches("@Leah @Bella check this out")
        self.assertEqual([m["discord_user_id"] for m in matches], [7, 8])

    def test_no_match(self) -> None:
        service = self._service()
        self.assertEqual(service.find_matches("hello world"), [])

    def test_respects_word_boundaries(self) -> None:
        service = self._service()
        self.assertEqual(service.find_matches("Salivate"), [])


class EmojiOwnerTests(unittest.TestCase):
    def _service(self, entries) -> BoosterReactService:
        service = BoosterReactService()
        service._records = {
            user_id: service._build_entry(
                FakeRow(discord_user_id=user_id, emoji=emoji)
            )
            for user_id, emoji in entries
        }
        return service

    def test_unused_emoji(self) -> None:
        service = self._service([(7, "😀")])
        self.assertIsNone(service.emoji_owner("🐱", exclude_user_id=8))

    def test_detects_duplicate_unicode(self) -> None:
        service = self._service([(7, "😀")])
        self.assertEqual(service.emoji_owner("😀", exclude_user_id=8), 7)

    def test_custom_emoji_matched_by_id(self) -> None:
        service = self._service([(7, "<:cat:123>")])
        self.assertEqual(
            service.emoji_owner("<:other:123>", exclude_user_id=8), 7
        )

    def test_ignores_the_requesting_user(self) -> None:
        service = self._service([(7, "😀")])
        self.assertIsNone(service.emoji_owner("😀", exclude_user_id=7))


class _FakeLinkedChannel:
    def __init__(self, message) -> None:
        self.message = message
        self.fetched: list[int] = []

    async def fetch_message(self, message_id: int):
        self.fetched.append(message_id)
        if isinstance(self.message, Exception):
            raise self.message
        return self.message


class _FakeGuild:
    def __init__(self, channel=None) -> None:
        self.channel = channel

    def get_channel_or_thread(self, channel_id: int):
        return self.channel


class _FetchFailure(discord.HTTPException):
    def __init__(self) -> None:
        pass


class FetchLinkedMessageTests(unittest.IsolatedAsyncioTestCase):
    LINK = "https://discord.com/channels/1/222/333"

    async def test_returns_the_linked_message(self) -> None:
        message = object()
        channel = _FakeLinkedChannel(message)
        self.assertIs(
            await say_cmds.fetch_linked_message(_FakeGuild(channel), self.LINK),
            message,
        )
        self.assertEqual(channel.fetched, [333])

    async def test_rejects_a_non_link(self) -> None:
        channel = _FakeLinkedChannel(object())
        self.assertIsNone(
            await say_cmds.fetch_linked_message(_FakeGuild(channel), "nonsense")
        )
        self.assertEqual(channel.fetched, [])

    async def test_unreachable_message_returns_none(self) -> None:
        channel = _FakeLinkedChannel(_FetchFailure())
        self.assertIsNone(
            await say_cmds.fetch_linked_message(_FakeGuild(channel), self.LINK)
        )

    async def test_missing_channel_returns_none(self) -> None:
        self.assertIsNone(
            await say_cmds.fetch_linked_message(_FakeGuild(None), self.LINK)
        )

    async def test_without_a_guild_returns_none(self) -> None:
        self.assertIsNone(await say_cmds.fetch_linked_message(None, self.LINK))


class ChunkedTests(unittest.TestCase):
    def test_chunks_evenly(self) -> None:
        self.assertEqual(list(chunked([1, 2, 3, 4, 5], 2)), [[1, 2], [3, 4], [5]])

    def test_empty(self) -> None:
        self.assertEqual(list(chunked([], 3)), [])


class BoostValueTests(unittest.TestCase):
    def test_not_boosting(self) -> None:
        self.assertEqual(boost_value(None), "Not boosting")
        self.assertEqual(boost_value(FakeMember()), "Not boosting")

    def test_boosting(self) -> None:
        member = FakeMember()
        member.premium_since = datetime.datetime(2024, 1, 2, 3, 4, 5)
        self.assertEqual(
            boost_value(member),
            f"<t:{int(member.premium_since.timestamp())}:f>",
        )


class ParseHexColourTests(unittest.TestCase):
    def test_accepts_hash_and_bare_hex(self) -> None:
        self.assertEqual(parse_hex_colour("#97A97C").value, 0x97A97C)
        self.assertEqual(parse_hex_colour("97a97c").value, 0x97A97C)

    def test_invalid_raises(self) -> None:
        with self.assertRaises(ValueError):
            parse_hex_colour("not-a-colour")


class ReactEmbedTests(unittest.TestCase):
    def test_custom_emoji_uses_thumbnail_and_names_field(self) -> None:
        row = FakeRow(emoji="<:blob:1>", identifiers=["7", "Alice", "alice"])
        embed = react_cmds._react_embed(row, None, FakeClient)
        self.assertEqual(embed.fields[0].name, "Names")
        self.assertEqual(embed.fields[1].name, "Boost date")
        self.assertEqual(embed.image.url, FakeClient.transparent_embed_image)
        self.assertEqual(embed.colour.value, 0x97A97C)

    def test_unicode_emoji_becomes_description(self) -> None:
        row = FakeRow(emoji="😀", identifiers=["7", "Alice", "alice"])
        embed = react_cmds._react_embed(row, None, FakeClient)
        self.assertEqual(embed.description, "# 😀")

    def test_no_aliases_placeholder(self) -> None:
        row = FakeRow(emoji="😀", identifiers=["7"])
        embed = react_cmds._react_embed(row, None, FakeClient)
        self.assertEqual(embed.fields[0].value, "(no extra aliases)")


class RoleEmbedTests(unittest.TestCase):
    def test_fields_and_values(self) -> None:
        embed = role_cmds._role_embed(None, FakeRole(), FakeClient)
        self.assertEqual(
            [field.name for field in embed.fields],
            ["Color", "Gradient", "Emoji/Icon", "Boost date"],
        )
        self.assertEqual(embed.fields[0].value, "#FF00FF")
        self.assertEqual(embed.fields[1].value, "None")
        self.assertEqual(embed.fields[2].value, "😀")
        self.assertEqual(embed.colour.value, 0x97A97C)

    def test_missing_role_has_no_fields(self) -> None:
        embed = role_cmds._role_embed(None, None, FakeClient)
        self.assertEqual(embed.fields, [])


class PaginatorTests(unittest.TestCase):
    def _pages(self, count: int) -> list[list[discord.Embed]]:
        return [[discord.Embed()] for _ in range(count)]

    def test_first_page_state(self) -> None:
        view = Paginator(self._pages(3), author_id=1, total_results=3)
        self.assertTrue(view.prev_button.disabled)
        self.assertFalse(view.next_button.disabled)
        self.assertEqual(view.page_label.label, "Page 1 of 3 • 3 results")

    def test_last_page_state(self) -> None:
        view = Paginator(self._pages(3), author_id=1, total_results=3)
        view.index = 2
        view._refresh()
        self.assertTrue(view.next_button.disabled)
        self.assertEqual(view.page_label.label, "Page 3 of 3 • 3 results")

    def test_single_page_disables_navigation(self) -> None:
        view = Paginator(self._pages(1), author_id=1)
        self.assertTrue(view.prev_button.disabled)
        self.assertTrue(view.next_button.disabled)


class _FakeSource:
    def __init__(self, pages: list[list[discord.Embed]]) -> None:
        self.pages = pages
        self.page_count = len(pages)
        self.total_results = sum(len(page) for page in pages)
        self.fetched: list[int] = []

    async def get_page(self, index: int) -> list[discord.Embed]:
        self.fetched.append(index)
        return self.pages[index]


class _FakeResponse:
    def __init__(self) -> None:
        self.deferred = False
        self.edited: dict | None = None

    async def defer(self) -> None:
        self.deferred = True

    async def edit_message(self, **kwargs) -> None:
        self.edited = kwargs


class _FakeMessage:
    def __init__(self) -> None:
        self.edits: list[dict] = []

    async def edit(self, **kwargs) -> None:
        self.edits.append(kwargs)


class _FakeInteraction:
    def __init__(self) -> None:
        self.response = _FakeResponse()


class LazyPaginatorTests(unittest.IsolatedAsyncioTestCase):
    async def test_pages_load_on_demand_and_cache(self) -> None:
        source = _FakeSource([[discord.Embed()] for _ in range(3)])
        view = Paginator(source=source, author_id=1)

        self.assertEqual(source.fetched, [])
        self.assertEqual(view.page_count, 3)
        self.assertEqual(view.total_results, 3)

        await view.load_page(0)
        self.assertEqual(source.fetched, [0])
        await view.load_page(0)
        self.assertEqual(source.fetched, [0])

        await view.load_page(2)
        self.assertEqual(source.fetched, [0, 2])

    def test_source_navigation_state(self) -> None:
        source = _FakeSource([[discord.Embed()] for _ in range(2)])
        view = Paginator(source=source, author_id=1)
        self.assertTrue(view.prev_button.disabled)
        self.assertFalse(view.next_button.disabled)
        view.index = 1
        view._refresh()
        self.assertFalse(view.prev_button.disabled)
        self.assertTrue(view.next_button.disabled)

    async def test_next_button_loads_next_page(self) -> None:
        source = _FakeSource([[discord.Embed()], [discord.Embed()]])
        view = Paginator(source=source, author_id=1)
        view.message = _FakeMessage()
        interaction = _FakeInteraction()

        await view.next_button.callback(interaction)

        self.assertEqual(view.index, 1)
        self.assertEqual(source.fetched, [1])
        self.assertTrue(interaction.response.deferred)
        self.assertEqual(len(view.message.edits), 1)
        self.assertTrue(view.next_button.disabled)
        self.assertFalse(view.prev_button.disabled)

    async def test_next_button_eager_edits_in_place(self) -> None:
        view = Paginator([[discord.Embed()], [discord.Embed()]], author_id=1)
        interaction = _FakeInteraction()

        await view.next_button.callback(interaction)

        self.assertEqual(view.index, 1)
        self.assertIsNotNone(interaction.response.edited)
        self.assertFalse(interaction.response.deferred)


class LevelLeaderboardEmbedTests(unittest.TestCase):
    class Row:
        def __init__(
            self,
            user_id: int,
            total_xp: int,
            level: int,
            *,
            xp_frozen: bool = False,
        ) -> None:
            self.user_id = user_id
            self.total_xp = total_xp
            self.level = level
            self.xp_frozen = xp_frozen

    class Member:
        def __init__(self, user_id: int) -> None:
            self.mention = f"<@{user_id}>"

    def _embed(self, *rows: Row) -> discord.Embed:
        ranked = [(row, index + 1) for index, row in enumerate(rows)]
        members = [self.Member(row.user_id) for row in rows]
        return level_cmds._leaderboard_embed(FakeClient(), ranked, members)

    def test_formats_entries_like_the_streak_leaderboard(self) -> None:
        rows = [
            self.Row(
                index + 1,
                level_service.total_xp_for_level(index) + index,
                index,
            )
            for index in range(10)
        ]

        embed = self._embed(*rows)

        self.assertEqual(embed.title, t("level.xp.leaderboard.title"))
        self.assertIn(
            f"{t('components.leaderboard.placement_1')} <@1>",
            embed.description,
        )
        self.assertIn(
            t(
                "level.xp.leaderboard.xp_details",
                level=0,
                current=0,
                needed=75,
                frozen="",
            ),
            embed.description,
        )
        self.assertIn("> ### 10. <@10>", embed.description)

    def test_never_shows_total_xp(self) -> None:
        embed = self._embed(self.Row(1, 500, 2))

        self.assertNotIn("500", embed.description)
        self.assertNotIn("Total XP", embed.description)

    def test_shows_the_frozen_marker_with_the_level_progress(self) -> None:
        embed = self._embed(self.Row(1, 75, 1, xp_frozen=True))

        self.assertIn(
            t(
                "level.xp.leaderboard.xp_details",
                level=1,
                current=0,
                needed=175,
                frozen=t("level.frozen"),
            ),
            embed.description,
        )


class WeeklyLeaderboardDueTests(unittest.TestCase):
    # The daily reset is 06:00 UTC, so a week's first reset day is Monday
    # from 06:00 UTC to Tuesday 06:00 UTC.
    def _due(self, moment: datetime.datetime, last=None) -> bool:
        return level_service.is_weekly_post_due(moment, last_posted_on=last)

    def test_due_from_the_weekly_reset(self) -> None:
        self.assertTrue(self._due(datetime.datetime(2026, 10, 19, 6)))
        self.assertTrue(self._due(datetime.datetime(2026, 10, 20, 5, 59)))

    def test_not_due_before_the_reset_or_on_other_days(self) -> None:
        self.assertFalse(self._due(datetime.datetime(2026, 10, 19, 5, 59)))
        self.assertFalse(self._due(datetime.datetime(2026, 10, 20, 6)))

    def test_already_posted_today_is_not_due(self) -> None:
        self.assertFalse(
            self._due(
                datetime.datetime(2026, 10, 19, 7),
                last=datetime.date(2026, 10, 19),
            )
        )

    def test_previous_week_post_does_not_block_this_week(self) -> None:
        self.assertTrue(
            self._due(
                datetime.datetime(2026, 10, 26, 6),
                last=datetime.date(2026, 10, 19),
            )
        )


class WeekStartTests(unittest.TestCase):
    def test_returns_the_monday_of_the_week(self) -> None:
        self.assertEqual(
            level_service.week_start_for(datetime.date(2026, 10, 19)),
            datetime.date(2026, 10, 19),
        )
        self.assertEqual(
            level_service.week_start_for(datetime.date(2026, 10, 25)),
            datetime.date(2026, 10, 19),
        )
        self.assertEqual(
            level_service.week_start_for(datetime.date(2026, 10, 21)),
            datetime.date(2026, 10, 19),
        )


class WeeklyLeaderboardEmbedTests(unittest.TestCase):
    class Member:
        def __init__(self, user_id: int) -> None:
            self.mention = f"<@{user_id}>"

    def _row(
        self,
        user_id: int,
        xp: int,
        *,
        level_start: int = 0,
        progress_start: int = 0,
        level_end: int = 1,
        progress_end: int = 0,
        needed: int = 175,
    ) -> level_service.WeeklyStanding:
        return level_service.WeeklyStanding(
            user_id=user_id,
            xp=xp,
            level_start=level_start,
            progress_start=progress_start,
            level_end=level_end,
            progress_end=progress_end,
            needed=needed,
        )

    def _embed(self, rows) -> discord.Embed:
        ranked = [(row, index + 1) for index, row in enumerate(rows)]
        members = [self.Member(row.user_id) for row in rows]
        return level_cmds.weekly_leaderboard_embed(
            FakeClient(),
            ranked,
            members,
            week_start=datetime.date(2026, 10, 19),
        )

    def test_uses_the_leaderboard_layout_and_weekly_xp(self) -> None:
        embed = self._embed([self._row(1, 500), self._row(2, 250)])

        self.assertEqual(
            embed.title, t("level.xp.leaderboard.weekly_title")
        )
        self.assertIn(
            f"{t('components.leaderboard.placement_1')} <@1>",
            embed.description,
        )
        self.assertIn(
            f"{t('components.leaderboard.placement_2')} <@2>",
            embed.description,
        )
        self.assertIn(
            t(
                "level.xp.leaderboard.weekly_details_levels",
                xp=500,
                l1=0,
                l2=1,
                n1=0,
                n2=0,
                needed=175,
            ),
            embed.description,
        )
        self.assertEqual(embed.image.url, FakeClient.transparent_embed_image)
        self.assertEqual(embed.colour.value, 0x97A97C)

    def test_details_report_the_level_change(self) -> None:
        embed = self._embed(
            [
                self._row(
                    1,
                    500,
                    level_start=0,
                    progress_start=0,
                    level_end=2,
                    progress_end=150,
                    needed=275,
                )
            ]
        )

        self.assertIn(
            t(
                "level.xp.leaderboard.weekly_details_levels",
                xp=500,
                l1=0,
                l2=2,
                n1=0,
                n2=150,
                needed=275,
            ),
            embed.description,
        )

    def test_details_without_a_level_change_omit_the_levels(self) -> None:
        embed = self._embed(
            [
                self._row(
                    1,
                    100,
                    level_start=1,
                    progress_start=50,
                    level_end=1,
                    progress_end=150,
                    needed=175,
                )
            ]
        )

        self.assertIn(
            t(
                "level.xp.leaderboard.weekly_details_progress",
                l=1,
                xp=100,
                n1=50,
                n2=150,
                needed=175,
            ),
            embed.description,
        )

    def test_reports_the_week_and_the_reset_timestamp(self) -> None:
        embed = self._embed([self._row(1, 500)])

        reset_at = datetime.datetime(
            2026, 10, 26, tzinfo=datetime.timezone.utc
        )
        self.assertIn(
            t(
                "level.xp.leaderboard.weekly_week_of",
                start="Oct 19, 2026",
                reset=discord.utils.format_dt(reset_at, "R"),
            ),
            embed.description,
        )

    def test_empty_week_is_explained(self) -> None:
        embed = self._embed([])

        self.assertIn(
            t("level.xp.leaderboard.weekly_empty"), embed.description
        )


class LeaderboardViewTests(unittest.IsolatedAsyncioTestCase):
    def _view(self) -> level_cmds.LeaderboardView:
        return level_cmds.LeaderboardView(
            discord.Embed(title="all time"),
            discord.Embed(title="weekly"),
        )

    def test_buttons_are_secondary_with_the_expected_emoji(self) -> None:
        view = self._view()

        for button in (view.all_time_button, view.weekly_button):
            self.assertEqual(
                button.style, discord.ButtonStyle.secondary
            )
        self.assertEqual(
            view.all_time_button.emoji.name,
            t("level.xp.leaderboard.button_all_time_emoji"),
        )
        self.assertEqual(
            view.weekly_button.emoji.name,
            t("level.xp.leaderboard.button_weekly_emoji"),
        )

    def test_active_button_is_disabled(self) -> None:
        view = self._view()

        self.assertTrue(view.all_time_button.disabled)
        self.assertFalse(view.weekly_button.disabled)

        view.showing = "weekly"
        view._sync_styles()

        self.assertFalse(view.all_time_button.disabled)
        self.assertTrue(view.weekly_button.disabled)

    async def test_buttons_swap_the_embed(self) -> None:
        view = self._view()
        interaction = _FakeInteraction()

        await view.weekly_button.callback(interaction)
        self.assertEqual(
            interaction.response.edited["embed"].title, "weekly"
        )
        self.assertEqual(view.showing, "weekly")
        self.assertTrue(view.weekly_button.disabled)

        await view.all_time_button.callback(interaction)
        self.assertEqual(
            interaction.response.edited["embed"].title, "all time"
        )
        self.assertEqual(view.showing, "all")
        self.assertTrue(view.all_time_button.disabled)

    async def test_timeout_disables_the_buttons(self) -> None:
        view = self._view()
        message = _FakeMessage()
        view.message = message

        await view.on_timeout()

        self.assertTrue(view.all_time_button.disabled)
        self.assertTrue(view.weekly_button.disabled)
        self.assertEqual(message.edits, [{"view": view}])


class _OrderRecordingInteraction:
    """Interaction stub that logs the order of its acknowledgements."""

    def __init__(self, order: list[str]) -> None:
        self.order = order
        self.response = SimpleNamespace(defer=self._defer)

    async def _defer(self) -> None:
        self.order.append("defer")

    async def edit_original_response(self, **kwargs):
        self.order.append("edit")
        return _FakeMessage()


class XpLeaderboardFallbackViewTests(unittest.IsolatedAsyncioTestCase):
    async def test_answers_the_interaction_before_rebuilding_the_embeds(
        self,
    ) -> None:
        order: list[str] = []

        async def fake_embeds(interaction):
            order.append("render")
            return discord.Embed(title="all time"), discord.Embed(title="weekly")

        interaction = _OrderRecordingInteraction(order)

        with patch.object(level_cmds, "_leaderboard_embeds", fake_embeds):
            await level_cmds.XpLeaderboardFallbackView().all_time_button.callback(
                interaction
            )

        self.assertEqual(order, ["defer", "render", "edit"])

    async def test_empty_leaderboard_is_reported_ephemerally(self) -> None:
        sent: list[dict] = []

        async def fake_embeds(interaction):
            return None

        async def fake_send(content=None, **kwargs) -> None:
            sent.append({"content": content, **kwargs})

        interaction = _OrderRecordingInteraction([])
        interaction.followup = SimpleNamespace(send=fake_send)

        with patch.object(level_cmds, "_leaderboard_embeds", fake_embeds):
            await level_cmds.XpLeaderboardFallbackView().weekly_button.callback(
                interaction
            )

        self.assertEqual(
            sent,
            [
                {
                    "content": t("level.xp.leaderboard.empty"),
                    "ephemeral": True,
                }
            ],
        )


class LevelFormulaTests(unittest.TestCase):
    """The XP curve described in the feature spec."""

    def test_increment_per_level(self) -> None:
        self.assertEqual(level_service.xp_increment_to_reach_level(0), 75)
        self.assertEqual(level_service.xp_increment_to_reach_level(1), 175)
        self.assertEqual(level_service.xp_increment_to_reach_level(2), 275)
        self.assertEqual(level_service.xp_increment_to_reach_level(5), 575)

    def test_cumulative_totals(self) -> None:
        self.assertEqual(level_service.total_xp_for_level(0), 0)
        self.assertEqual(level_service.total_xp_for_level(1), 75)
        self.assertEqual(level_service.total_xp_for_level(2), 250)
        self.assertEqual(level_service.total_xp_for_level(3), 525)

    def test_cumulative_matches_increment_sum(self) -> None:
        total = 0
        for level in range(50):
            self.assertEqual(level_service.total_xp_for_level(level), total)
            total += level_service.xp_increment_to_reach_level(level)

    def test_level_from_total_xp(self) -> None:
        self.assertEqual(level_service.level_from_total_xp(0), 0)
        self.assertEqual(level_service.level_from_total_xp(74), 0)
        self.assertEqual(level_service.level_from_total_xp(75), 1)
        self.assertEqual(level_service.level_from_total_xp(249), 1)
        self.assertEqual(level_service.level_from_total_xp(250), 2)

    def test_level_from_total_xp_matches_a_linear_scan(self) -> None:
        expected = 0
        for xp in range(0, 20000):
            if xp >= level_service.total_xp_for_level(expected + 1):
                expected += 1
            self.assertEqual(level_service.level_from_total_xp(xp), expected)

    def test_random_gain_within_bounds(self) -> None:
        for _ in range(200):
            self.assertGreaterEqual(level_service.random_xp_gain(), 15)
            self.assertLessEqual(level_service.random_xp_gain(), 40)


class LevelRewardServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = LevelRewardService(1)
        self.service._rewards = {1: 10, 5: 50, 10: 100}

    def test_role_for_level_picks_highest_reached(self) -> None:
        self.assertIsNone(self.service.role_for_level(0))
        self.assertEqual(self.service.role_for_level(1), 10)
        self.assertEqual(self.service.role_for_level(4), 10)
        self.assertEqual(self.service.role_for_level(5), 50)
        self.assertEqual(self.service.role_for_level(999), 100)

    def test_role_ids(self) -> None:
        self.assertEqual(self.service.role_ids, {10, 50, 100})


class _FakeHTTPResponse:
    status = 403
    reason = "Forbidden"


class _FakePayloadTooLarge:
    status = 413
    reason = "Payload Too Large"


class FakeSendChannel:
    """Records messages and mimics Discord rejecting oversized ones."""

    def __init__(self, *, max_embeds: int = 10) -> None:
        self.max_embeds = max_embeds
        self.messages: list[tuple[str | None, list[discord.Embed]]] = []

    async def send(self, *, content=None, embeds=None):
        embeds = list(embeds or [])
        if len(embeds) > self.max_embeds:
            raise discord.HTTPException(
                _FakePayloadTooLarge(), {"message": "too big", "code": 40005}
            )
        self.messages.append((content, embeds))


class FakeNotifyChannel:
    def __init__(self, *, fail: bool = False) -> None:
        self.sent: list[str] = []
        self.embeds: list[discord.Embed] = []
        self.views: list[discord.ui.View | None] = []
        self._fail = fail

    async def send(
        self, content: str | None = None, *, embed=None, view=None
    ) -> None:
        if self._fail:
            raise discord.HTTPException(
                _FakeHTTPResponse(), {"message": "no", "code": 50013}
            )
        if content is not None:
            self.sent.append(content)
        if embed is not None:
            self.embeds.append(embed)
        self.views.append(view)


class FakeNotifyUser:
    mention = "<@42>"


class AnnounceLevelUpTests(unittest.IsolatedAsyncioTestCase):
    async def test_posts_formatted_message(self) -> None:
        channel = FakeNotifyChannel()
        await notifications.announce_level_up(channel, FakeNotifyUser(), 3)
        self.assertEqual(
            channel.sent,
            [t("level.level_up", user="<@42>", level=3)],
        )

    async def test_missing_channel_is_ignored(self) -> None:
        await notifications.announce_level_up(None, FakeNotifyUser(), 3)

    async def test_send_failure_is_swallowed(self) -> None:
        channel = FakeNotifyChannel(fail=True)
        await notifications.announce_level_up(channel, FakeNotifyUser(), 3)
        self.assertEqual(channel.sent, [])


class AnnounceStreakClosedTests(unittest.IsolatedAsyncioTestCase):
    def _closed(self, user_id: int, day: int) -> ClosedStreak:
        return ClosedStreak(
            user_id=user_id,
            start_date=datetime.date(2026, 10, day),
            end_date=datetime.date(2026, 10, day + 1),
        )

    async def test_lists_every_closed_streak(self) -> None:
        channel = FakeNotifyChannel()
        await notifications.announce_streak_closed(
            FakeClient(), channel, closed=[self._closed(1, 13), self._closed(2, 1)]
        )
        embed = channel.embeds[0]
        self.assertEqual(embed.title, t("streaks.closed.title"))
        self.assertEqual(
            embed.description,
            "- <@1> (`1`): October 13, 2026\n- <@2> (`2`): October 01, 2026",
        )

    async def test_missing_channel_is_ignored(self) -> None:
        await notifications.announce_streak_closed(
            FakeClient(), None, closed=[self._closed(1, 13)]
        )

    async def test_empty_list_is_ignored(self) -> None:
        channel = FakeNotifyChannel()
        await notifications.announce_streak_closed(FakeClient(), channel, closed=[])
        self.assertEqual(channel.embeds, [])

    async def test_send_failure_is_swallowed(self) -> None:
        channel = FakeNotifyChannel(fail=True)
        await notifications.announce_streak_closed(
            FakeClient(), channel, closed=[self._closed(1, 13)]
        )
        self.assertEqual(channel.embeds, [])


class PostStreakRemindersTests(unittest.IsolatedAsyncioTestCase):
    class FailingCustomChannel(FakeNotifyChannel):
        async def send(self, content=None, *, embed=None, view=None) -> None:
            if embed is not None and embed.title == t("streaks.reminders.title"):
                raise discord.HTTPException(
                    _FakeHTTPResponse(), {"message": "no", "code": 50013}
                )
            await super().send(content, embed=embed, view=view)

    def _reminder(self, user_id: int, kind: str) -> SimpleNamespace:
        return SimpleNamespace(
            goal=SimpleNamespace(user_id=user_id), kind=kind
        )

    async def test_failed_reminders_are_not_marked_sent(self) -> None:
        channel = self.FailingCustomChannel()
        reminders = [
            self._reminder(1, "custom"),
            self._reminder(2, "last_chance"),
        ]

        sent = await bot_main._post_streak_reminders(
            FakeClient(), channel, reminders
        )

        self.assertEqual([reminder.goal.user_id for reminder in sent], [2])
        self.assertEqual(
            [embed.title for embed in channel.embeds],
            [t("streaks.reminders.last_chance_title")],
        )

    async def test_successful_reminders_are_returned(self) -> None:
        channel = FakeNotifyChannel()
        reminders = [self._reminder(1, "custom")]

        sent = await bot_main._post_streak_reminders(
            FakeClient(), channel, reminders
        )

        self.assertEqual(sent, reminders)
        self.assertEqual(
            channel.embeds[0].image.url, FakeClient.transparent_embed_image
        )

    async def test_reminder_messages_have_a_log_button(self) -> None:
        channel = FakeNotifyChannel()
        reminders = [self._reminder(1, "custom")]

        await bot_main._post_streak_reminders(
            FakeClient(), channel, reminders
        )

        view = channel.views[0]
        self.assertIsInstance(view, bot_main.StreakLogView)
        self.assertEqual(view.children[0].label, t("streaks.log.button"))

    async def test_rescue_reminders_are_posted(self) -> None:
        channel = FakeNotifyChannel()
        reminders = [self._reminder(1, "rescue")]

        sent = await bot_main._post_streak_reminders(
            FakeClient(), channel, reminders
        )

        self.assertEqual(sent, reminders)
        self.assertEqual(channel.embeds[0].title, t("streaks.reminders.rescue_title"))
        self.assertIsInstance(channel.views[0], bot_main.StreakRescueView)

    async def test_mentions_are_in_the_body_and_names_in_the_embed(self) -> None:
        channel = FakeNotifyChannel()
        reminders = [self._reminder(1, "custom")]
        guild = FakeMemberGuild(
            [SimpleNamespace(id=1, display_name="Alice")]
        )

        await bot_main._post_streak_reminders(
            FakeClient(), channel, reminders, guild=guild
        )

        self.assertEqual(channel.sent[0], "<@1>")
        self.assertIn("Alice", channel.embeds[0].description)
        self.assertNotIn("<@1>", channel.embeds[0].description)


class LevelProgressTests(unittest.TestCase):
    """The progress shown starts at 0 for every level."""

    class Row:
        def __init__(self, level: int, total_xp: int) -> None:
            self.level = level
            self.total_xp = total_xp
            self.xp_frozen = False

    def _fields(
        self, level: int, total_xp: int, *, xp_frozen: bool = False
    ) -> dict[str, str]:
        service = LevelRewardService(1)
        service._rewards = {1: 10}
        row = self.Row(level, total_xp)
        row.xp_frozen = xp_frozen
        return dict(level_cmds._progress_fields(row, 1, service, None))

    def _progress(self, current: int, needed: int) -> str:
        return t(
            "level.xp.level.progress",
            current=current,
            needed=needed,
            frozen="",
        )

    def test_starts_at_zero(self) -> None:
        self.assertEqual(self._fields(0, 0)["Level progress"], self._progress(0, 75))
        self.assertEqual(
            self._fields(1, 75)["Level progress"], self._progress(0, 175)
        )
        self.assertEqual(
            self._fields(2, 250)["Level progress"], self._progress(0, 275)
        )

    def test_partial_progress(self) -> None:
        self.assertEqual(
            self._fields(0, 30)["Level progress"], self._progress(30, 75)
        )
        self.assertEqual(
            self._fields(1, 75 + 40)["Level progress"], self._progress(40, 175)
        )

    def test_never_shows_total_xp(self) -> None:
        self.assertNotIn("Total XP", self._fields(1, 75 + 40))

    def test_frozen_marker_is_shown_next_to_the_progress(self) -> None:
        fields = self._fields(1, 75, xp_frozen=True)
        self.assertEqual(
            fields[t("level.progress")],
            t(
                "level.xp.level.progress",
                current=0,
                needed=175,
                frozen=t("level.frozen"),
            ),
        )
        self.assertEqual(fields[t("level.level")], "1")

    def test_progress_bar_segments(self) -> None:
        segments = level_cmds.PROGRESS_BAR_SEGMENTS
        empty = level_cmds._progress_bar(0, 100)
        full = level_cmds._progress_bar(100, 100)
        self.assertEqual(empty.count("<:"), segments)
        self.assertEqual(full.count("<:"), segments)
        self.assertTrue(
            empty.startswith(t("level.xp.level.bar_start_empty"))
            and empty.endswith(t("level.xp.level.bar_end_empty"))
        )
        self.assertTrue(
            full.startswith(t("level.xp.level.bar_start_filled"))
            and full.endswith(t("level.xp.level.bar_end_filled"))
        )

    def test_progress_bar_partial_has_both_states(self) -> None:
        bar = level_cmds._progress_bar(50, 100)
        self.assertIn(t("level.xp.level.bar_middle_filled"), bar)
        self.assertIn(t("level.xp.level.bar_middle_empty"), bar)
        self.assertTrue(bar.startswith(t("level.xp.level.bar_start_filled")))
        self.assertTrue(bar.endswith(t("level.xp.level.bar_end_empty")))

    def test_progress_bar_clamps(self) -> None:
        segments = level_cmds.PROGRESS_BAR_SEGMENTS
        self.assertEqual(
            level_cmds._progress_bar(500, 100).count(
                t("level.xp.level.bar_middle_filled")
            ),
            segments - 2,
        )
        self.assertEqual(
            level_cmds._progress_bar(-5, 100), level_cmds._progress_bar(0, 100)
        )


class FakeLevelRole:
    def __init__(self, role_id: int) -> None:
        self.id = role_id
        self.mention = f"<@&{role_id}>"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, FakeLevelRole) and other.id == self.id

    def __hash__(self) -> int:
        return hash(self.id)


class FakeLevelMember:
    def __init__(self, *roles: FakeLevelRole) -> None:
        self.id = 42
        self.roles = list(roles)
        self.calls: list[str] = []

    async def add_roles(self, role: FakeLevelRole, **_: object) -> None:
        self.calls.append("add")
        if role not in self.roles:
            self.roles.append(role)

    async def remove_roles(self, *roles: FakeLevelRole, **_: object) -> None:
        self.calls.append("remove")
        for role in roles:
            if role in self.roles:
                self.roles.remove(role)


class FakeLevelGuild:
    def __init__(self, *roles: FakeLevelRole) -> None:
        self._roles = {role.id: role for role in roles}
        self.member: FakeLevelMember | None = None

    def get_role(self, role_id: int) -> FakeLevelRole | None:
        return self._roles.get(role_id)

    async def fetch_member(self, member_id: int) -> FakeLevelMember:
        return self.member


class SyncMemberRolesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.service = LevelRewardService(1)
        self.service._rewards = {1: 10, 5: 50, 10: 100}
        self.roles = {
            rid: FakeLevelRole(rid) for rid in (10, 50, 100, 999)
        }
        self.guild = FakeLevelGuild(*self.roles.values())

    async def test_promotes_and_removes_previous_reward(self) -> None:
        member = FakeLevelMember(self.roles[10])
        self.guild.member = member
        ok = await sync_member_roles(self.guild, member, 5, self.service)
        self.assertTrue(ok)
        self.assertEqual({r.id for r in member.roles}, {50})

    async def test_demotion_removes_higher_reward(self) -> None:
        member = FakeLevelMember(self.roles[100])
        self.guild.member = member
        await sync_member_roles(self.guild, member, 1, self.service)
        self.assertEqual({r.id for r in member.roles}, {10})

    async def test_below_first_reward_clears_all(self) -> None:
        member = FakeLevelMember(self.roles[10], self.roles[999])
        self.guild.member = member
        await sync_member_roles(self.guild, member, 0, self.service)
        self.assertEqual({r.id for r in member.roles}, {999})

    async def test_non_reward_roles_are_left_alone(self) -> None:
        member = FakeLevelMember(self.roles[10], self.roles[999])
        self.guild.member = member
        await sync_member_roles(self.guild, member, 10, self.service)
        self.assertEqual({r.id for r in member.roles}, {999, 100})

    async def test_no_api_call_when_reward_unchanged(self) -> None:
        member = FakeLevelMember(self.roles[10])
        self.guild.member = member
        ok = await sync_member_roles(self.guild, member, 4, self.service)
        self.assertTrue(ok)
        self.assertEqual(member.calls, [])


class FakeGuildMember:
    def __init__(self, user_id: int) -> None:
        self.id = user_id


class FakeMemberGuild:
    def __init__(self, members, *, absent=(), failing=()) -> None:
        self._members = {member.id: member for member in members}
        self._absent = set(absent)
        self._failing = set(failing)

    def get_member(self, user_id: int):
        return self._members.get(user_id)

    async def fetch_member(self, user_id: int):
        if user_id in self._absent:
            raise discord.NotFound(_FakeHTTPResponse(), "Not Found")
        if user_id in self._failing:
            raise discord.HTTPException(_FakeHTTPResponse(), "boom")
        return self._members[user_id]


class ResolveMemberLookupsTests(unittest.IsolatedAsyncioTestCase):
    async def test_distinguishes_absent_from_failed_lookup(self) -> None:
        guild = FakeMemberGuild([FakeGuildMember(1)], absent=[2], failing=[3])
        lookups = await resolve_member_lookups(guild, [1, 2, 3])
        self.assertEqual(lookups[0].member.id, 1)
        self.assertFalse(lookups[0].absent)
        self.assertIsNone(lookups[1].member)
        self.assertTrue(lookups[1].absent)
        self.assertIsNone(lookups[2].member)
        self.assertFalse(lookups[2].absent)

    async def test_resolve_members_projects_to_members(self) -> None:
        guild = FakeMemberGuild([FakeGuildMember(1)], failing=[2])
        members = await resolve_members(guild, [1, 2])
        self.assertEqual(members[0].id, 1)
        self.assertIsNone(members[1])

    async def test_missing_guild_yields_empty_lookups(self) -> None:
        lookups = await resolve_member_lookups(None, [1])
        self.assertIsNone(lookups[0].member)
        self.assertFalse(lookups[0].absent)


class ImportOldXpTests(unittest.TestCase):
    """The old-XP importer reconstructs total XP from level + progress."""

    def test_parse_amount(self) -> None:
        self.assertEqual(import_old_xp.parse_amount("20"), 20)
        self.assertEqual(import_old_xp.parse_amount("1,200"), 1200)
        self.assertEqual(import_old_xp.parse_amount("3.6k"), 3600)
        self.assertEqual(import_old_xp.parse_amount("22.8k"), 22800)

    def test_parse_table_skips_header_and_separator(self) -> None:
        rows = import_old_xp.parse_table(ROOT / "bkp" / "backup_old_xp.md")
        self.assertTrue(rows)
        self.assertEqual(rows[0].user_id, 477581832611954690)
        self.assertEqual(rows[0].level, 1)
        self.assertEqual(rows[0].progress, 20)

    def test_total_xp_round_trips_to_same_level(self) -> None:
        rows = import_old_xp.parse_table(ROOT / "bkp" / "backup_old_xp.md")
        for row in rows:
            total = (
                level_service.total_xp_for_level(row.level) + row.progress
            )
            self.assertEqual(
                level_service.level_from_total_xp(total),
                row.level,
                msg=f"level {row.level} progress {row.progress}",
            )


class ImportOldIntrosTests(unittest.TestCase):
    """The old-intro importer maps CSV columns to intro questions."""

    def test_parse_csv_reads_questions_and_rows(self) -> None:
        headers, rows = import_old_intros.parse_csv(
            ROOT / "bkp" / "backup_old_intros.csv"
        )
        self.assertEqual(
            headers,
            [
                "Name & Pronouns",
                "Favorite Reads",
                "Reading Habits",
                "A Beloved Book",
                "Fun Fact",
            ],
        )
        self.assertEqual(len(rows), 10)
        self.assertEqual(rows[0].user_id, 361167694755790848)
        self.assertEqual(rows[0].answers["Name & Pronouns"], "mtrics (she/her)")
        self.assertIn(
            "\n", rows[1].answers["Name & Pronouns"]
        )

    def test_resolve_header_map_matches_ignoring_emojis(self) -> None:
        mapping, unmatched, ambiguous = import_old_intros.resolve_header_map(
            ["Favorite Reads", "name & pronouns"],
            [(1, "📚 Favorite Reads"), (2, "🌸 Name & Pronouns 🌸")],
        )
        self.assertEqual(mapping, {"Favorite Reads": 1, "name & pronouns": 2})
        self.assertEqual(unmatched, [])
        self.assertEqual(ambiguous, [])

    def test_resolve_header_map_prefers_exact_match(self) -> None:
        mapping, unmatched, ambiguous = import_old_intros.resolve_header_map(
            ["Favorite Reads"],
            [(1, "Favorite Reads"), (2, "Favorite Reads (fiction)")],
        )
        self.assertEqual(mapping, {"Favorite Reads": 1})
        self.assertEqual(unmatched, [])
        self.assertEqual(ambiguous, [])

    def test_resolve_header_map_reports_unmatched_and_ambiguous(self) -> None:
        mapping, unmatched, ambiguous = import_old_intros.resolve_header_map(
            ["Fun Fact", "Reads"],
            [(1, "Favorite Reads"), (2, "Recent Reads")],
        )
        self.assertEqual(mapping, {})
        self.assertEqual(unmatched, ["Fun Fact"])
        self.assertEqual(
            ambiguous, [("Reads", ["Favorite Reads", "Recent Reads"])]
        )

    def test_seconds_until_next(self) -> None:
        self.assertEqual(
            import_old_intros.seconds_until_next(None, 485, 1000.0), 0.0
        )
        self.assertEqual(
            import_old_intros.seconds_until_next(900.0, 485, 1000.0), 385.0
        )
        self.assertEqual(
            import_old_intros.seconds_until_next(400.0, 485, 1000.0), 0.0
        )
        self.assertEqual(
            import_old_intros.seconds_until_next(0.0, 0, 1000.0), 0.0
        )


PROFILE_HTML = """
<tr class="update" data-timestamp="October 21, 2026 08:46" id="update_1">
  <td>
    <div class="updateAction">
      <span class="readOnlyStars">
        <span class="readOnlyStar full"></span>
        <span class="readOnlyStar full"></span>
        <span class="readOnlyStar full"></span>
        <span class="readOnlyStar full"></span>
        <span class="readOnlyStar empty"></span>
      </span>
    </div>
    <div class="updateImage">
      <div><a href="/book/show/210331628"><img
        alt="I Might Be in Trouble by Daniel Aleman"
        src="https://img.example/cover.jpg" /></a></div>
    </div>
    <div class="updateBodyAfterImageShort">
      <a class="bookTitle" href="/book/show/210331628">I Might Be in Trouble</a>
      <a class="authorName" href="/author/show/1">Daniel Aleman</a>
    </div>
  </td>
  <tr class="update no_border" id="update_1_2">
    <td>
      <span id="freeTextContainerreview111">short excerpt</span>
      <span id="freeTextreview111" style="display:none"><b>Full</b> review text.
        <a class="jsShowSpoiler spoilerAction">(view spoiler)</a>
        <span class="spoilerContainer" style="display:none">[secret
          <a class="jsHideSpoiler spoilerAction">(hide spoiler)</a>]</span>
        The end.</span>
    </td>
  </tr>
  <tr class="no_border feedFooterReview" id="update_comment_stuff_Review111">
    <td><div class="updateActionLinks">
      <a class="updatedTimestamp" href="/review/show/111">Oct 21, 2026 08:46AM</a>
    </div></td>
  </tr>
</tr>
<tr class="update" data-timestamp="October 20, 2026 12:00" id="update_status">
  <td>
    <div class="updateBodyAfterImageShort">
      <a class="bookTitle" href="/book/show/333">Read status only</a>
    </div>
  </td>
  <tr class="no_border feedFooterReview" id="update_comment_stuff_ReadStatus333">
    <td><div class="updateActionLinks">
      <a class="updatedTimestamp" href="/read_statuses/333">Oct 20, 2026 12:00PM</a>
    </div></td>
  </tr>
</tr>
<tr class="update" data-timestamp="October 20, 2026 08:46" id="update_2">
  <td>
    <div class="updateAction">
      <span class="readOnlyStars">
        <span class="readOnlyStar full"></span>
        <span class="readOnlyStar empty"></span>
      </span>
    </div>
    <div class="updateBodyAfterImageShort">
      <a class="bookTitle" href="/book/show/222">Rating only</a>
    </div>
  </td>
  <tr class="no_border feedFooterReview" id="update_comment_stuff_Review222">
    <td><div class="updateActionLinks">
      <a class="updatedTimestamp" href="/review/show/222">Oct 20, 2026 08:46AM</a>
    </div></td>
  </tr>
</tr>
"""

REVIEW_HTML_WITH_COMMENTS = """
<html><head><title>Alice's review of By Any Means | Goodreads</title></head>
<body>
  <div class="hreview">
    <a class="bookTitle" href="/book/show/251988514">By Any Means</a>
    <a class="authorName" href="/author/show/2">E.M. Caro</a>
    <img alt="By Any Means by E.M. Caro"
         src="https://img.example/review-cover.jpg" />
    <div class="rating"><meta content="3.5" itemprop="ratingValue" /></div>
    <a class="actionLinkLite" href="/review/list/1?tag=arc">arc</a>
    <div class="mediumText reviewText">This is the actual review.</div>
  </div>
  <div class="comments">
    <div class="mediumText reviewText">
      <a class="commenterIcon" href="/user/show/9">Commenter</a>
      This is only a comment.
    </div>
  </div>
  <div class="readingTimeline">
    <div class="readingTimeline__text">
      August  2, 2026 – Shelved as:
      <a href="/review/list/1?shelf=to-read">to-read</a>
    </div>
    <div class="readingTimeline__text">
      September  7, 2026 – Finished Reading
    </div>
  </div>
</body></html>
"""

REVIEW_HTML = """
<html><head><title>Alice's review of By Any Means | Goodreads</title></head>
<body>
  <a class="bookTitle" href="/book/show/251988514">By Any Means</a>
  <a class="authorName" href="/author/show/2">E.M. Caro</a>
  <img alt="By Any Means by E.M. Caro"
       src="https://img.example/review-cover.jpg" />
  <div class="rating">
    <span class="value-title" title="3.5"></span>
    <meta content="3.5" itemprop="ratingValue" />
  </div>
  <a class="actionLinkLite"
     href="https://www.goodreads.com/review/list/56528643-mtrics?tag=arc">arc</a>
  <a href="https://www.goodreads.com/review/list/56528643?shelf=arc">arc</a>
  <a href="/review/list/56528643-mtrics?shelf=read">Alice's Reviews</a>
  <div class="readingTimeline__text">October  6, 2026 –
    <span>Finished Reading</span></div>
  <div class="reviewText mediumText description readable">
    <b>Full</b> review text.
    <a class="jsShowSpoiler spoilerAction">(view spoiler)</a>
    <span class="spoilerContainer" style="display:none">[secret]</span>
    The end.
  </div>
</body></html>
"""

SIGN_IN_HTML = """
<html><head><title>Sign in - Goodreads</title></head>
<body><form action="/user/sign_in"></form></body></html>
"""


class ParseProfileUpdatesTests(unittest.TestCase):
    def test_parses_a_review_with_text(self) -> None:
        feed = reviews_service.parse_profile_updates(PROFILE_HTML)
        self.assertEqual(len(feed.entries), 1)
        entry = feed.entries[0]
        self.assertEqual(entry.entry_id, "111")
        self.assertEqual(
            entry.link, "https://www.goodreads.com/review/show/111"
        )
        self.assertEqual(entry.title, "I Might Be in Trouble")
        self.assertEqual(entry.author, "Daniel Aleman")
        self.assertEqual(entry.cover_url, "https://img.example/cover.jpg")
        self.assertEqual(entry.rating, "4")
        self.assertEqual(
            entry.pub_date, datetime.datetime(2026, 10, 21, 8, 46)
        )
        self.assertIn("Full", entry.review_html)
        self.assertNotIn("short excerpt", entry.review_html)
        self.assertNotIn("secret", entry.review_html)
        self.assertIn("(view spoiler)", entry.review_html)

    def test_skips_rating_only_and_read_status_updates(self) -> None:
        feed = reviews_service.parse_profile_updates(PROFILE_HTML)
        self.assertEqual(
            [entry.entry_id for entry in feed.entries], ["111"]
        )

    def test_rejects_review_links_outside_goodreads(self) -> None:
        feed = reviews_service.parse_profile_updates(
            '<tr class="update" data-timestamp="October 21, 2026 08:46">'
            '<a class="updatedTimestamp" '
            'href="https://evil.example/review/show/999">Oct 21</a>'
            '<span id="freeTextreview999">text</span>'
            "</tr>"
        )
        self.assertEqual(feed.entries, [])


class NormalizeEntryIdTests(unittest.TestCase):
    def test_extracts_review_id(self) -> None:
        self.assertEqual(
            reviews_service.normalize_entry_id(
                "https://www.goodreads.com/review/show/9025538131?utm_medium=api"
            ),
            "9025538131",
        )

    def test_falls_back_to_raw_value(self) -> None:
        self.assertEqual(reviews_service.normalize_entry_id("  abc  "), "abc")


class GoodreadsProfileUrlTests(unittest.TestCase):
    def test_accepts_profile_and_legacy_urls(self) -> None:
        expected = "https://www.goodreads.com/user/show/56528643"
        for value in (
            "https://www.goodreads.com/user/show/56528643-mtrics",
            "https://www.goodreads.com/user/show/56528643",
            "https://www.goodreads.com/review/list_rss/56528643?key=abc",
            "https://www.goodreads.com/review/list/56528643?shelf=read",
            "https://www.goodreads.com/user/delayable_user_show/56528643",
            "56528643",
        ):
            self.assertEqual(
                reviews_service.normalize_profile_url(value), expected
            )
            self.assertTrue(reviews_service.is_goodreads_profile_url(value))

    def test_rejects_other_urls(self) -> None:
        for value in (
            "https://example.com/user/show/1",
            "https://www.goodreads.com/author/show/1",
            "https://evilgoodreads.com/user/show/1",
            "",
        ):
            self.assertIsNone(reviews_service.normalize_profile_url(value))
            self.assertFalse(reviews_service.is_goodreads_profile_url(value))


class ParseReviewPageTests(unittest.TestCase):
    def _entry(self) -> FeedEntry:
        return FeedEntry(
            entry_id="111",
            link="https://www.goodreads.com/review/show/111",
            title="",
            cover_url=None,
            author=None,
            rating="4",
            date_read=None,
            review_html="<b>fallback</b>",
            pub_date=datetime.datetime(2026, 10, 21, 8, 46),
            shelves=[],
        )

    def test_overlays_review_page_details(self) -> None:
        entry = reviews_service.parse_review_page(REVIEW_HTML, self._entry())
        self.assertEqual(entry.title, "By Any Means")
        self.assertEqual(entry.author, "E.M. Caro")
        self.assertEqual(
            entry.cover_url, "https://img.example/review-cover.jpg"
        )
        self.assertEqual(entry.rating, "3.5")
        self.assertEqual(entry.shelves, ["arc"])
        self.assertEqual(entry.date_read, datetime.datetime(2026, 10, 6))
        self.assertIn("Full", entry.review_html)
        self.assertNotIn("secret", entry.review_html)
        self.assertIn("(view spoiler)", entry.review_html)

    def test_prefers_half_star_widget_over_rounded_metadata(self) -> None:
        html = """
        <div class="hreview">
          <div class="rating">
            <meta content="3" itemprop="ratingValue" />
          </div>
          <span class="readOnlyStars">
            <span class="readOnlyStar full"></span>
            <span class="readOnlyStar full"></span>
            <span class="readOnlyStar full"></span>
            <span class="readOnlyStar half"></span>
          </span>
          <div class="reviewText">A review.</div>
        </div>
        """
        entry = reviews_service.parse_review_page(html, self._entry())
        self.assertEqual(entry.rating, "3.5")

    def test_keeps_profile_values_when_page_is_empty(self) -> None:
        entry = reviews_service.parse_review_page(
            "<html></html>", self._entry()
        )
        self.assertEqual(entry.title, "")
        self.assertEqual(entry.rating, "4")
        self.assertEqual(entry.review_html, "<b>fallback</b>")

    def test_ignores_comments_and_timeline_shelves(self) -> None:
        entry = reviews_service.parse_review_page(
            REVIEW_HTML_WITH_COMMENTS, self._entry()
        )
        self.assertIn("actual review", entry.review_html)
        self.assertNotIn("comment", entry.review_html)
        self.assertNotIn("commenterIcon", entry.review_html)
        self.assertEqual(entry.shelves, ["arc"])
        self.assertEqual(entry.date_read, datetime.datetime(2026, 9, 7))


class ReviewPageContentTests(unittest.TestCase):
    def test_detects_a_review_block(self) -> None:
        self.assertTrue(reviews_service.review_page_has_content(REVIEW_HTML))
        self.assertTrue(
            reviews_service.review_page_has_content(REVIEW_HTML_WITH_COMMENTS)
        )

    def test_rejects_a_page_without_a_review(self) -> None:
        self.assertFalse(reviews_service.review_page_has_content("<html></html>"))
        self.assertFalse(reviews_service.review_page_has_content(SIGN_IN_HTML))


class RedactSpoilersTests(unittest.TestCase):
    def test_removes_hidden_goodreads_spoiler(self) -> None:
        result = reviews_service.redact_spoilers(
            '<a class="jsShowSpoiler">(view spoiler)</a>'
            '<span class="spoilerContainer">[secret]</span>'
        )
        self.assertNotIn("secret", result)
        self.assertIn("(view spoiler)", result)

    def test_removes_graphql_spoiler_control(self) -> None:
        result = reviews_service.redact_spoilers(
            '<input class="spoiler__control" />'
            '<label class="spoiler">view spoiler</label>'
        )
        self.assertNotIn("spoiler__control", result)
        self.assertIn("(view spoiler)", result)


class IsSignInPageTests(unittest.TestCase):
    def test_detects_title_form_and_redirect(self) -> None:
        self.assertTrue(reviews_service.is_sign_in_page(SIGN_IN_HTML))
        self.assertTrue(
            reviews_service.is_sign_in_page(
                "", "https://www.goodreads.com/user/sign_in"
            )
        )
        self.assertFalse(reviews_service.is_sign_in_page(REVIEW_HTML))


class ReviewAuthNoticeTests(unittest.TestCase):
    def test_notice_is_limited_to_once_per_day(self) -> None:
        service = reviews_service.ReviewService(1)
        now = datetime.datetime(2026, 10, 30, 12, 0, 0)
        self.assertTrue(service.auth_notice_due(now))
        service.mark_auth_notice_sent(now)
        self.assertFalse(
            service.auth_notice_due(now + datetime.timedelta(hours=23))
        )
        self.assertTrue(
            service.auth_notice_due(now + datetime.timedelta(days=1))
        )

    def test_saving_a_new_cookie_resets_the_notice(self) -> None:
        service = reviews_service.ReviewService(1)
        now = datetime.datetime(2026, 10, 30, 12, 0, 0)
        service.mark_auth_notice_sent(now)
        service.set_goodreads_session_cookie("a=b")
        self.assertTrue(service.auth_notice_due(now))


class HtmlToMarkdownTests(unittest.TestCase):
    def test_common_tags(self) -> None:
        result = reviews_service.html_to_markdown(
            "<b>Bold</b> and <i>italic</i><br />next<br/>"
            "<u>under</u> <s>strike</s>"
        )
        self.assertEqual(
            result, "**Bold** and *italic*\nnext\n__under__ ~~strike~~"
        )

    def test_links_use_discord_markdown(self) -> None:
        result = reviews_service.html_to_markdown(
            'See <a href="https://example.com">this</a>.'
        )
        self.assertEqual(result, "See [this](https://example.com).")

    def test_blockquote_and_entities(self) -> None:
        result = reviews_service.html_to_markdown(
            "<blockquote>Tom &amp; Jerry</blockquote>"
        )
        self.assertEqual(result, "> Tom & Jerry")

    def test_collapses_extra_blank_lines(self) -> None:
        result = reviews_service.html_to_markdown("a<br /><br /><br />b")
        self.assertEqual(result, "a\n\nb")

    def test_whitespace_inside_emphasis_is_moved_outside(self) -> None:
        result = reviews_service.html_to_markdown("hello<i> italic </i>world")
        self.assertEqual(result, "hello *italic* world")

    def test_empty_emphasis_is_dropped(self) -> None:
        result = reviews_service.html_to_markdown("<i>\n<b>Bold</b>\n</i><br/><br/>Rest")
        self.assertEqual(result, "***Bold***\n\nRest")
        self.assertEqual(reviews_service.html_to_markdown("<i>   </i>none"), "none")


class FormatRatingTests(unittest.TestCase):
    def test_whole_and_decimal(self) -> None:
        self.assertEqual(reviews_service.format_rating("3"), "3 ⭐")
        self.assertEqual(reviews_service.format_rating("3.5"), "3.5 ⭐")

    def test_zero_and_missing_use_placeholder(self) -> None:
        self.assertEqual(reviews_service.format_rating("0"), "No rating")
        self.assertEqual(reviews_service.format_rating(""), "No rating")

    def test_date_read(self) -> None:
        value = datetime.datetime(2026, 10, 6)
        self.assertEqual(
            reviews_service.format_date_read(value),
            f"<t:{int(value.replace(tzinfo=datetime.timezone.utc).timestamp())}:D>",
        )
        self.assertEqual(reviews_service.format_date_read(None), "Unknown")


class FormatShelfTests(unittest.TestCase):
    def test_tags_are_joined_after_the_bookshelf(self) -> None:
        self.assertEqual(
            reviews_service.format_shelf(
                "alice", ["5-stars-read", "fav"]
            ),
            "alice’s bookshelf: 5-stars-read, fav",
        )

    def test_no_tags_shows_just_the_shelf(self) -> None:
        self.assertEqual(
            reviews_service.format_shelf("alice", []),
            "alice’s shelf",
        )

    def test_arc_shelf_gets_star(self) -> None:
        self.assertEqual(
            reviews_service.format_shelf("alice", ["arc"]),
            t(
                "reviews.embed.shelf_arc",
                shelf="alice’s bookshelf: arc",
            ),
        )

    def test_arc_variants_get_star(self) -> None:
        for shelf in ("ARC", "arcs", "ARCs", "e-ARC", "arc-copy"):
            text = reviews_service.format_shelf("alice", [shelf])
            self.assertTrue(
                text.startswith("🌟 "),
                f"{shelf!r} should be starred, got {text!r}",
            )

    def test_arc_beside_other_tags_still_gets_star(self) -> None:
        self.assertEqual(
            reviews_service.format_shelf("alice", ["fav", "ARCs"]),
            "🌟 alice’s bookshelf: fav, ARCs",
        )

    def test_non_arc_tags_are_unchanged(self) -> None:
        self.assertEqual(
            reviews_service.format_shelf("alice", ["arcade"]),
            "alice’s bookshelf: arcade",
        )


class ReviewPollCookieTests(unittest.IsolatedAsyncioTestCase):
    def _service(self) -> reviews_service.ReviewService:
        return reviews_service.ReviewService(guild_id=1)

    async def test_no_cookie_holds_every_review(self) -> None:
        service = self._service()
        feed = SimpleNamespace(
            discord_user_id=7,
            feed_url="https://www.goodreads.com/user/show/7",
            feed_since=None,
        )
        with patch.object(
            service, "all_feeds", AsyncMock(return_value=[feed])
        ):
            # No guild/channel/client: returning early must not touch them.
            result = await service.post_new_reviews(None, None, None)
        self.assertTrue(result.missing_cookie)
        self.assertFalse(result.auth_failed)
        self.assertEqual(result.posted, 0)

    async def test_no_feeds_needs_no_cookie(self) -> None:
        service = self._service()
        with patch.object(service, "all_feeds", AsyncMock(return_value=[])):
            result = await service.post_new_reviews(None, None, None)
        self.assertFalse(result.missing_cookie)


class ShouldPostTests(unittest.TestCase):
    class Entry:
        def __init__(self, pub_date: datetime.datetime) -> None:
            self.pub_date = pub_date

    class Row:
        def __init__(
            self,
            last_pub_date: datetime.datetime,
            last_posted_at: datetime.datetime | None = None,
        ) -> None:
            self.last_pub_date = last_pub_date
            self.last_posted_at = last_posted_at

    NOW = datetime.datetime(2026, 10, 14, 12, 0, 0)
    RECENT = datetime.datetime(2026, 10, 14, 11, 0, 0)
    OLD = datetime.datetime(2026, 10, 13, 10, 0, 0)

    def _entry(self, moment: datetime.datetime) -> "ShouldPostTests.Entry":
        return self.Entry(moment)

    def test_untracked_without_tracking_time_is_skipped(self) -> None:
        self.assertFalse(
            reviews_service.should_post(self._entry(self.NOW), None, self.NOW, None)
        )

    def test_backlog_is_skipped(self) -> None:
        feed_since = datetime.datetime(2026, 10, 10)
        self.assertFalse(
            reviews_service.should_post(
                self._entry(datetime.datetime(2026, 10, 1)), None, self.NOW, feed_since
            )
        )

    def test_new_entry_is_posted(self) -> None:
        feed_since = datetime.datetime(2026, 10, 10)
        self.assertTrue(
            reviews_service.should_post(self._entry(self.NOW), None, self.NOW, feed_since)
        )

    def test_unchanged_entry_is_skipped(self) -> None:
        row = self.Row(self.NOW, self.OLD)
        self.assertFalse(
            reviews_service.should_post(self._entry(self.NOW), row, self.NOW, self.OLD)
        )

    def test_edit_after_cooldown_is_posted(self) -> None:
        entry = self._entry(self.NOW)
        row = self.Row(self.OLD, datetime.datetime(2026, 10, 13))
        self.assertTrue(
            reviews_service.should_post(entry, row, self.NOW, datetime.datetime(2026, 1, 1))
        )

    def test_edit_within_cooldown_is_skipped(self) -> None:
        entry = self._entry(self.NOW)
        row = self.Row(self.OLD, self.RECENT)
        self.assertFalse(
            reviews_service.should_post(entry, row, self.NOW, datetime.datetime(2026, 1, 1))
        )

    def test_no_last_post_allows_post_on_edit(self) -> None:
        entry = self._entry(self.NOW)
        row = self.Row(self.OLD, None)
        self.assertTrue(
            reviews_service.should_post(entry, row, self.NOW, datetime.datetime(2026, 1, 1))
        )

    def test_custom_cooldown_is_respected(self) -> None:
        entry = self._entry(self.NOW)
        row = self.Row(self.OLD, datetime.datetime(2026, 10, 11))
        self.assertFalse(
            reviews_service.should_post(
                entry,
                row,
                self.NOW,
                datetime.datetime(2026, 1, 1),
                datetime.timedelta(days=4),
            )
        )
        self.assertTrue(
            reviews_service.should_post(
                entry,
                row,
                self.NOW,
                datetime.datetime(2026, 1, 1),
                datetime.timedelta(days=2),
            )
        )


class BuildReviewEmbedTests(unittest.TestCase):
    def _entry(self) -> FeedEntry:
        return FeedEntry(
            entry_id="111",
            link="https://www.goodreads.com/review/show/111",
            title="Book One",
            cover_url="https://img.example/cover.jpg",
            author="Author A",
            rating="3.5",
            date_read=datetime.datetime(2026, 10, 6),
            review_html="<b>Great</b><br />Loved it.",
            pub_date=datetime.datetime(2026, 10, 14),
            shelves=["arc", "5-stars-read"],
        )

    def _feed(self) -> FeedData:
        return FeedData(
            logo_url="https://www.goodreads.com/logo.jpg",
            entries=[],
        )

    def test_layout(self) -> None:
        embed = reviews_service.build_review_embed(
            self._entry(), self._feed(), FakeMember(), FakeClient
        )
        self.assertTrue(embed.title.endswith(t("reviews.embed.title_suffix")))
        self.assertEqual(embed.url, "https://www.goodreads.com/review/show/111")
        self.assertEqual(embed.thumbnail.url, "https://img.example/cover.jpg")
        self.assertEqual(
            [field.name for field in embed.fields],
            ["Author(s)", "Date read", "Rating", "Review"],
        )
        self.assertTrue(embed.fields[0].inline)
        self.assertTrue(embed.fields[2].inline)
        self.assertFalse(embed.fields[3].inline)
        self.assertEqual(embed.fields[0].value, "Author A")
        self.assertEqual(
            embed.fields[2].value,
            t("reviews.embed.rating_value", rating="3.5"),
        )
        self.assertIn("**Great**", embed.fields[3].value)
        self.assertEqual(
            embed.footer.text,
            t(
                "reviews.embed.shelf_arc",
                shelf="Alice’s bookshelf: arc, 5-stars-read",
            ),
        )
        self.assertEqual(embed.footer.icon_url, "https://www.goodreads.com/logo.jpg")
        self.assertEqual(embed.colour.value, 0x97A97C)


class FakeReferenceMessage:
    def __init__(self, content: str = "", embeds: list | None = None) -> None:
        self.id = 1411841682940493904
        self.content = content
        self.embeds = embeds or []


class FakeReferenceChannel:
    def __init__(self, message: object | None = None, *, fail: bool = False) -> None:
        self._message = message
        self._fail = fail
        self.fetched: list[int] = []

    async def fetch_message(self, message_id: int) -> object:
        self.fetched.append(message_id)
        if self._fail:
            raise discord.HTTPException(
                _FakeHTTPResponse(), {"message": "no", "code": 10008}
            )
        return self._message


class FakeReferenceBot:
    def __init__(
        self,
        channel: object | None = None,
        *,
        channel_id: int = 10,
        message_id: int = 20,
    ) -> None:
        self.reference_channel_id = channel_id
        self.reference_message_id = message_id
        self._channel = channel

    def get_channel(self, channel_id: int) -> object | None:
        return self._channel

    async def fetch_channel(self, channel_id: int) -> object | None:
        return self._channel


class FakeReferenceSent:
    def __init__(self, *, pin_fail: bool = False) -> None:
        self.id = 99
        self.pinned = False
        self._pin_fail = pin_fail

    async def pin(self) -> None:
        if self._pin_fail:
            raise discord.HTTPException(
                _FakeHTTPResponse(), {"message": "no", "code": 50013}
            )
        self.pinned = True


class FakeReferenceTarget:
    def __init__(self, *, fail: bool = False, pin_fail: bool = False) -> None:
        self._fail = fail
        self._pin_fail = pin_fail
        self.sent: list[dict] = []
        self.messages: list[FakeReferenceSent] = []

    async def send(self, **kwargs: object) -> FakeReferenceSent:
        if self._fail:
            raise discord.HTTPException(
                _FakeHTTPResponse(), {"message": "no", "code": 50013}
            )
        sent = FakeReferenceSent(pin_fail=self._pin_fail)
        self.sent.append(kwargs)
        self.messages.append(sent)
        return sent


class ReferencePayloadTests(unittest.TestCase):
    def test_content_only(self) -> None:
        payload = reference_service.reference_payload(
            FakeReferenceMessage(content="hi")
        )
        self.assertEqual(payload, {"content": "hi", "embeds": None})

    def test_content_and_embeds(self) -> None:
        embed = discord.Embed(title="t")
        payload = reference_service.reference_payload(
            FakeReferenceMessage(content="hi", embeds=[embed])
        )
        self.assertEqual(payload["content"], "hi")
        self.assertEqual(payload["embeds"], [embed])

    def test_empty_is_none(self) -> None:
        self.assertIsNone(
            reference_service.reference_payload(FakeReferenceMessage())
        )


class FetchReferenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetches_from_configured_ids(self) -> None:
        message = FakeReferenceMessage(content="hi")
        channel = FakeReferenceChannel(message)
        bot = FakeReferenceBot(
            channel,
            channel_id=1406126242192953404,
            message_id=1411841682940493904,
        )
        self.assertIs(await reference_service.fetch_reference(bot), message)
        self.assertEqual(channel.fetched, [1411841682940493904])

    async def test_disabled_when_ids_missing(self) -> None:
        bot = FakeReferenceBot(FakeReferenceChannel(), channel_id=0, message_id=0)
        self.assertIsNone(await reference_service.fetch_reference(bot))

    async def test_fetch_failure_is_none(self) -> None:
        bot = FakeReferenceBot(FakeReferenceChannel(fail=True))
        self.assertIsNone(await reference_service.fetch_reference(bot))

    async def test_unreachable_channel_is_none(self) -> None:
        bot = FakeReferenceBot(None)
        self.assertIsNone(await reference_service.fetch_reference(bot))


class FirstPostTests(unittest.IsolatedAsyncioTestCase):
    async def _wait(self, failures: int) -> tuple[bool, int]:
        missing = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "unknown message"
        )
        thread = SimpleNamespace(
            id=7, fetch_message=AsyncMock(side_effect=[missing] * failures + ["post"])
        )
        with patch.object(reference_service.asyncio, "sleep", AsyncMock()):
            arrived = await reference_service.wait_for_first_post(thread)
        return arrived, thread.fetch_message.await_count

    async def test_waits_until_the_opening_message_exists(self) -> None:
        self.assertEqual(await self._wait(2), (True, 3))

    async def test_gives_up_when_it_never_arrives(self) -> None:
        attempts = len(reference_service.FIRST_POST_DELAYS) + 1
        self.assertEqual(await self._wait(attempts), (False, attempts))


class PostReferenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_posts_and_pins(self) -> None:
        embed = discord.Embed(title="t")
        bot = FakeReferenceBot(
            FakeReferenceChannel(FakeReferenceMessage(content="rules", embeds=[embed]))
        )
        target = FakeReferenceTarget()
        self.assertTrue(await reference_service.post_reference(bot, target))
        self.assertEqual(target.sent, [{"content": "rules", "embeds": [embed]}])
        self.assertTrue(target.messages[0].pinned)

    async def test_empty_reference_is_skipped(self) -> None:
        bot = FakeReferenceBot(FakeReferenceChannel(FakeReferenceMessage()))
        target = FakeReferenceTarget()
        self.assertFalse(await reference_service.post_reference(bot, target))
        self.assertEqual(target.sent, [])

    async def test_send_failure_is_swallowed(self) -> None:
        bot = FakeReferenceBot(
            FakeReferenceChannel(FakeReferenceMessage(content="rules"))
        )
        target = FakeReferenceTarget(fail=True)
        self.assertFalse(await reference_service.post_reference(bot, target))

    async def test_pin_failure_still_counts_as_posted(self) -> None:
        bot = FakeReferenceBot(
            FakeReferenceChannel(FakeReferenceMessage(content="rules"))
        )
        target = FakeReferenceTarget(pin_fail=True)
        self.assertTrue(await reference_service.post_reference(bot, target))
        self.assertFalse(target.messages[0].pinned)


class FakeIntroQuestion:
    def __init__(
        self,
        question_id: int,
        content: str,
        active: bool = True,
        placeholder: str | None = None,
    ) -> None:
        self.id = question_id
        self.content = content
        self.active = active
        self.placeholder = placeholder


class FakeIntroAvatar:
    url = "https://example.com/avatar.png"


class FakeIntroUser:
    name = "alice"
    display_name = "Alice"
    id = 42
    display_avatar = FakeIntroAvatar()


class SelectModalQuestionsTests(unittest.TestCase):
    def test_keeps_only_active_and_caps_at_five(self) -> None:
        questions = [
            FakeIntroQuestion(i, f"Q{i}", active=(i % 2 == 0))
            for i in range(1, 11)
        ]
        selected = intro_service.select_modal_questions(questions)
        self.assertEqual(len(selected), 5)
        self.assertTrue(all(question.active for question in selected))
        self.assertEqual([question.id for question in selected], [2, 4, 6, 8, 10])

    def test_preserves_given_order(self) -> None:
        questions = [
            FakeIntroQuestion(3, "c"),
            FakeIntroQuestion(1, "a"),
            FakeIntroQuestion(2, "b"),
        ]
        selected = intro_service.select_modal_questions(questions)
        self.assertEqual([question.id for question in selected], [3, 1, 2])


class BlankAnswerTests(unittest.TestCase):
    def test_is_not_just_whitespace(self) -> None:
        # Discord drops an all-whitespace field value, so the placeholder must
        # contain a non-space character to keep the field visible.
        self.assertTrue(intro_service.blank_answer().strip())


class BuildIntroEmbedTests(unittest.TestCase):
    def _questions(self) -> list[FakeIntroQuestion]:
        return [
            FakeIntroQuestion(1, "Name", placeholder="Your name"),
            FakeIntroQuestion(2, "Favourite book"),
        ]

    def test_layout(self) -> None:
        edited = datetime.datetime(2026, 10, 2, 13, 30, 0)
        embed = intro_service.build_intro_embed(
            FakeIntroUser(), self._questions(), {"1": "Alice"}, edited, FakeClient
        )
        self.assertEqual(embed.title, "Alice")
        self.assertIsNone(embed.author.name)
        self.assertEqual(embed.thumbnail.url, "https://example.com/avatar.png")
        self.assertEqual(
            [field.name for field in embed.fields], ["Name", "Favourite book"]
        )
        self.assertEqual(embed.fields[0].value, "Alice")
        self.assertEqual(embed.fields[1].value, intro_service.blank_answer())
        self.assertFalse(embed.fields[0].inline)
        self.assertFalse(embed.fields[1].inline)
        self.assertEqual(embed.image.url, FakeClient.transparent_embed_image)
        self.assertEqual(embed.colour.value, 0x97A97C)

    def test_timestamp_is_the_last_edit_in_utc(self) -> None:
        edited = datetime.datetime(2026, 10, 2, 13, 30, 0)
        embed = intro_service.build_intro_embed(
            FakeIntroUser(), self._questions(), {}, edited, FakeClient
        )
        self.assertEqual(
            embed.timestamp,
            edited.replace(tzinfo=datetime.timezone.utc),
        )

    def test_empty_answer_falls_back_to_blank(self) -> None:
        embed = intro_service.build_intro_embed(
            FakeIntroUser(),
            [FakeIntroQuestion(1, "Name")],
            {"1": "   "},
            datetime.datetime(2026, 10, 1),
            FakeClient,
        )
        self.assertEqual(embed.fields[0].value, intro_service.blank_answer())


class StickyEmbedTests(unittest.TestCase):
    def test_layout(self) -> None:
        embed = intro_cmds.sticky_embed(FakeClient)
        self.assertEqual(embed.title, t("intro.sticky.title"))
        self.assertEqual(
            [field.name for field in embed.fields],
            [
                t("intro.sticky.how_to_post_title"),
                t("intro.sticky.formatting_title"),
            ],
        )
        self.assertEqual(
            embed.fields[0].value, t("intro.sticky.how_to_post_text")
        )
        self.assertEqual(
            embed.fields[1].value, t("intro.sticky.formatting_text")
        )
        self.assertFalse(embed.fields[0].inline)
        self.assertFalse(embed.fields[1].inline)
        self.assertEqual(embed.image.url, FakeClient.transparent_embed_image)


class QuestionsViewTests(unittest.TestCase):
    def _view(
        self, questions: list[FakeIntroQuestion]
    ) -> "intro_cmds.QuestionsView":
        return intro_cmds.QuestionsView(
            intro_service.IntroService(1), author_id=1, questions=questions
        )

    def _buttons(self, view) -> list:
        return [
            child for child in view.children if isinstance(child, discord.ui.Button)
        ]

    def test_all_buttons_are_added(self) -> None:
        view = self._view([FakeIntroQuestion(1, "Name")])
        labels = [button.label for button in self._buttons(view)]
        self.assertEqual(
            labels,
            [
                t("intro.questions.button.edit"),
                t("intro.questions.button.toggle_active"),
                t("intro.questions.button.move_up"),
                t("intro.questions.button.move_down"),
                t("intro.questions.button.remove"),
            ],
        )

    def test_buttons_disabled_until_selected(self) -> None:
        view = self._view([FakeIntroQuestion(1, "Name")])
        self.assertTrue(all(button.disabled for button in self._buttons(view)))

    def test_move_buttons_disabled_at_boundaries(self) -> None:
        questions = [FakeIntroQuestion(1, "a"), FakeIntroQuestion(2, "b")]
        view = self._view(questions)
        view.selected_id = 1
        view.sync()
        self.assertTrue(view.up_button.disabled)
        self.assertFalse(view.down_button.disabled)
        view.selected_id = 2
        view.sync()
        self.assertFalse(view.up_button.disabled)
        self.assertTrue(view.down_button.disabled)

    def test_single_question_disables_both_move_buttons(self) -> None:
        view = self._view([FakeIntroQuestion(1, "only")])
        view.selected_id = 1
        view.sync()
        self.assertTrue(view.up_button.disabled)
        self.assertTrue(view.down_button.disabled)
        self.assertFalse(view.edit_button.disabled)
        self.assertFalse(view.remove_button.disabled)


class IntroRefreshViewTests(unittest.TestCase):
    def test_has_refresh_and_delete_buttons(self) -> None:
        view = intro_cmds.IntroRefreshView()
        buttons = {
            child.custom_id: child
            for child in view.children
            if isinstance(child, discord.ui.Button)
        }
        self.assertEqual(set(buttons), {"intro:refresh", "intro:delete"})
        self.assertIsNone(buttons["intro:refresh"].label)
        self.assertEqual(buttons["intro:refresh"].emoji.name, t("intro.refresh.button_emoji"))
        self.assertIsNone(buttons["intro:delete"].label)
        self.assertEqual(
            buttons["intro:delete"].style, discord.ButtonStyle.secondary
        )


class DeleteConfirmViewTests(unittest.TestCase):
    class _Post:
        channel_id = 10
        message_id = 20
        id = 1

    def test_has_confirm_and_cancel_buttons(self) -> None:
        view = intro_cmds.DeleteConfirmView(
            intro_service.IntroService(1), self._Post(), author_id=42
        )
        buttons = [
            child for child in view.children if isinstance(child, discord.ui.Button)
        ]
        self.assertEqual(len(buttons), 2)
        self.assertEqual(
            buttons[0].label, t("intro.delete.confirm_button")
        )
        self.assertEqual(buttons[1].label, t("intro.delete.cancel_button"))


class DeleteConfirmViewTimeoutTests(unittest.IsolatedAsyncioTestCase):
    class _Post:
        channel_id = 10
        message_id = 20
        id = 1

    async def test_timeout_disables_every_button(self) -> None:
        view = intro_cmds.DeleteConfirmView(
            intro_service.IntroService(1), self._Post(), author_id=42
        )
        await view.on_timeout()
        self.assertTrue(all(child.disabled for child in view.children))


class ReleaseConfirmViewTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_disables_every_button(self) -> None:
        view = release_cmds.ReleaseConfirmView(draft_id=1, author_id=2)
        self.assertIsNotNone(view.timeout)
        await view.on_timeout()
        self.assertTrue(all(child.disabled for child in view.children))


class ParseMessageIdTests(unittest.TestCase):
    def test_bare_id(self) -> None:
        self.assertEqual(
            say_cmds.parse_message_id("1411841682940493904"),
            1411841682940493904,
        )

    def test_bare_id_with_whitespace(self) -> None:
        self.assertEqual(say_cmds.parse_message_id("  123  "), 123)

    def test_message_link(self) -> None:
        self.assertEqual(
            say_cmds.parse_message_id(
                "https://discord.com/channels/"
                "1405910078342565979/1406126242192953404/1411841682940493904"
            ),
            1411841682940493904,
        )

    def test_link_host_variants(self) -> None:
        for host in ("discordapp.com", "ptb.discord.com", "canary.discord.com"):
            self.assertEqual(
                say_cmds.parse_message_id(f"http://{host}/channels/1/2/345"), 345
            )

    def test_invalid_values(self) -> None:
        for value in ("", "abc", "123abc", "https://example.com/1/2/3"):
            self.assertIsNone(say_cmds.parse_message_id(value))


class ParseMessageLinkTests(unittest.TestCase):
    def test_message_link(self) -> None:
        self.assertEqual(
            say_cmds.parse_message_link(
                "https://discord.com/channels/"
                "1405910078342565979/1406126242192953404/1411841682940493904"
            ),
            (1406126242192953404, 1411841682940493904),
        )

    def test_link_host_variants(self) -> None:
        for host in ("discordapp.com", "ptb.discord.com", "canary.discord.com"):
            self.assertEqual(
                say_cmds.parse_message_link(f"http://{host}/channels/1/2/3"),
                (2, 3),
            )

    def test_rejects_bare_id_and_non_links(self) -> None:
        for value in ("123", "  123  ", "", "abc", "https://example.com/1/2/3"):
            self.assertIsNone(say_cmds.parse_message_link(value))


class ValidMessageTests(unittest.TestCase):
    def test_accepts_text_with_emojis(self) -> None:
        self.assertTrue(say_cmds.is_valid_message("hi <:Bunny:123> \U0001F600"))

    def test_rejects_blank(self) -> None:
        self.assertFalse(say_cmds.is_valid_message("   "))

    def test_rejects_too_long(self) -> None:
        self.assertFalse(
            say_cmds.is_valid_message("a" * (say_cmds.MESSAGE_LIMIT + 1))
        )

    def test_accepts_exactly_the_limit(self) -> None:
        self.assertTrue(say_cmds.is_valid_message("a" * say_cmds.MESSAGE_LIMIT))


class RenderMessageTests(unittest.TestCase):
    def test_escaped_newlines_become_real_ones(self) -> None:
        self.assertEqual(say_cmds.render_message("line1\\nline2"), "line1\nline2")

    def test_plain_text_is_unchanged(self) -> None:
        self.assertEqual(say_cmds.render_message("hello world"), "hello world")

    def test_single_escaped_newline_is_blank(self) -> None:
        self.assertFalse(say_cmds.is_valid_message(say_cmds.render_message("\\n")))


class BotGroupTests(unittest.TestCase):
    def test_group_hosts_say_edit_and_react(self) -> None:
        names = {command.name for command in bot_group.commands}
        self.assertEqual(names, {"say", "edit", "react"})


class XpGroupTests(unittest.TestCase):
    def test_group_hosts_the_weekly_channel_command(self) -> None:
        names = {command.name for command in level_cmds.xp_group.commands}
        self.assertIn("weekly", names)


class SettingsGroupTests(unittest.TestCase):
    def test_group_hosts_list_and_edit(self) -> None:
        names = {command.name for command in settings_cmds.settings_group.commands}
        self.assertEqual(names, {"list", "edit"})


class PingTextTests(unittest.TestCase):
    def test_response_includes_latency(self) -> None:
        self.assertIn("42", t("ping.response", latency=42))


GOODREADS_JSON_LD_HTML = """
<html><head>
<script type="application/ld+json">
{"@context": "https://schema.org", "@type": "Book",
 "name": "The Testing Book",
 "author": [{"@type": "Person", "name": "Ada Author"}],
 "datePublished": "2026-10-13",
 "image": "https://example.com/cover.jpg",
 "description": "<p>A <b>great</b> book.</p>",
 "genre": ["Fantasy", "Adventure"]}
</script>
</head><body></body></html>
"""

GOODREADS_DOM_HTML = """
<main class="BookPage">
  <h1 data-testid="bookTitle">DOM Book</h1>
  <div class="ContributorLinksList">
    <span class="ContributorLink__name">Jane Doe</span>
  </div>
  <div class="BookCard__cover"><img src="https://example.com/dom.jpg"></div>
  <div class="BookPageMetadataSection__description">
    <div class="Formatted"><p>Blurb here.</p></div>
  </div>
  <div class="BookPageMetadataSection__genres">
    <span class="BookPageMetadataSection__genreButton">Sci-Fi</span>
  </div>
  <div class="PreReleaseDetails">Expected publication: November 5, 2026</div>
</main>
"""

NETGALLEY_HTML = """
<div id="page-content">
  <div itemtype="https://schema.org/Book">
    <h1 class="heading-1">NetGalley Book</h1>
    <span itemprop="author" itemtype="https://schema.org/Person">
      <span itemprop="name">Sam Writer</span>
    </span>
    <img class="cover-width" itemprop="image" src="https://example.com/ng.jpg">
    <div class="publication-dates">
      Pub Date Oct 13 2026 | Archive Date Oct 13 2026
    </div>
    <div id="descriptionFullTextBox"><p>Interesting.</p></div>
    <div class="categories"><a>Mystery</a></div>
  </div>
</div>
"""


class ParseSourceUrlTests(unittest.TestCase):
    def test_goodreads(self) -> None:
        self.assertEqual(
            release_sources.parse_source_url(
                "https://www.goodreads.com/book/show/12345"
            ),
            ("goodreads", "12345"),
        )

    def test_netgalley_region(self) -> None:
        self.assertEqual(
            release_sources.parse_source_url(
                "https://www.netgalley.fr/catalog/book/999"
            ),
            ("netgalley", "999"),
        )

    def test_netgalley_supported_regions(self) -> None:
        for host in (
            "www.netgalley.com",
            "www.netgalley.co.uk",
            "www.netgalley.fr",
            "www.netgalley.de",
        ):
            with self.subTest(host=host):
                self.assertEqual(
                    release_sources.parse_source_url(
                        f"https://{host}/catalog/book/1"
                    ),
                    ("netgalley", "1"),
                )

    def test_netgalley_unsupported_region(self) -> None:
        with self.assertRaises(release_sources.BookScrapeError) as ctx:
            release_sources.parse_source_url(
                "https://www.netgalley.es/catalog/book/1"
            )
        self.assertEqual(
            ctx.exception.key, "releases.errors.unsupported_region"
        )

    def test_unsupported_host(self) -> None:
        with self.assertRaises(release_sources.BookScrapeError) as ctx:
            release_sources.parse_source_url("https://example.com/book/show/1")
        self.assertEqual(ctx.exception.key, "releases.errors.unsupported_source")

    def test_missing_book_path(self) -> None:
        with self.assertRaises(release_sources.BookScrapeError) as ctx:
            release_sources.parse_source_url(
                "https://www.goodreads.com/author/1"
            )
        self.assertEqual(ctx.exception.key, "releases.errors.invalid_path")

    def test_not_a_url(self) -> None:
        with self.assertRaises(release_sources.BookScrapeError) as ctx:
            release_sources.parse_source_url("not a url")
        self.assertEqual(ctx.exception.key, "releases.errors.invalid_url")


class ParseDateTextTests(unittest.TestCase):
    def test_iso(self) -> None:
        self.assertEqual(
            release_sources.parse_date_text("2026-10-13"),
            datetime.date(2026, 10, 13),
        )

    def test_english_month_first(self) -> None:
        self.assertEqual(
            release_sources.parse_date_text(
                "Expected publication: October 13, 2026"
            ),
            datetime.date(2026, 10, 13),
        )

    def test_english_day_first(self) -> None:
        self.assertEqual(
            release_sources.parse_date_text("13 Oct 2026"),
            datetime.date(2026, 10, 13),
        )

    def test_two_digit_year(self) -> None:
        self.assertEqual(
            release_sources.parse_date_text("Not yet published Expected 27 Oct 26"),
            datetime.date(2026, 10, 27),
        )

    def test_french(self) -> None:
        self.assertEqual(
            release_sources.parse_date_text("13 octobre 2026"),
            datetime.date(2026, 10, 13),
        )

    def test_dotted(self) -> None:
        self.assertEqual(
            release_sources.parse_date_text("13.10.2026"),
            datetime.date(2026, 10, 13),
        )

    def test_netgalley_line(self) -> None:
        self.assertEqual(
            release_sources.parse_date_text(
                "Pub Date Oct 13 2026 | Archive Date Oct 13 2026"
            ),
            datetime.date(2026, 10, 13),
        )

    def test_netgalley_regions(self) -> None:
        cases = {
            "Pub Date 18.10.2026 | Archive Date 18.10.2026": datetime.date(
                2026, 10, 18
            ),
            "Pub Date 8 oct. 2026 | Archive Date 8 oct. 2026": datetime.date(
                2026, 10, 8
            ),
            "Pub Date Nov 17 2026 | Archive Date Nov 17 2026": datetime.date(
                2026, 11, 17
            ),
            "Pub Date 11 Feb 2027 | Archive Date 11 Feb 2027": datetime.date(
                2027, 2, 11
            ),
            "Pub Date 20 août 2026 | Archive Date 30 sept. 2026": datetime.date(
                2026, 8, 20
            ),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(
                    release_sources.parse_date_text(text), expected
                )

    def test_netgalley_prefers_first_date(self) -> None:
        self.assertEqual(
            release_sources.parse_date_text(
                "Pub Date Nov 17 2026 | Archive Date Dec 1 2026"
            ),
            datetime.date(2026, 11, 17),
        )

    def test_missing(self) -> None:
        self.assertIsNone(release_sources.parse_date_text("no date here"))
        self.assertIsNone(release_sources.parse_date_text(None))


class ParseGoodreadsTests(unittest.TestCase):
    def test_json_ld(self) -> None:
        parsed = release_sources.parse_goodreads_html(GOODREADS_JSON_LD_HTML)
        self.assertEqual(parsed.title, "The Testing Book")
        self.assertEqual(parsed.authors, ["Ada Author"])
        self.assertEqual(parsed.release_date, datetime.date(2026, 10, 13))
        self.assertEqual(parsed.image_url, "https://example.com/cover.jpg")
        self.assertEqual(parsed.tags, ["Fantasy", "Adventure"])
        self.assertIn("**great**", parsed.blurb)

    def test_dom_fallback(self) -> None:
        parsed = release_sources.parse_goodreads_html(GOODREADS_DOM_HTML)
        self.assertEqual(parsed.title, "DOM Book")
        self.assertEqual(parsed.authors, ["Jane Doe"])
        self.assertEqual(parsed.release_date, datetime.date(2026, 11, 5))
        self.assertEqual(parsed.image_url, "https://example.com/dom.jpg")
        self.assertEqual(parsed.tags, ["Sci-Fi"])
        self.assertIn("Blurb here.", parsed.blurb)

    def test_json_ld_decodes_html_entities(self) -> None:
        html = (
            '<script type="application/ld+json">'
            '{"@type": "Book",'
            ' "name": "The Writer&apos;s Journey",'
            ' "author": [{"@type": "Person", "name": "O&apos;Brien"}],'
            ' "description": "<p>The author&apos;s tale.</p>",'
            ' "datePublished": "2026-10-13"}'
            "</script>"
        )
        parsed = release_sources.parse_goodreads_html(html)
        self.assertEqual(parsed.title, "The Writer's Journey")
        self.assertEqual(parsed.authors, ["O'Brien"])
        self.assertIn("author's tale", parsed.blurb)

    def test_two_digit_year_prerelease(self) -> None:
        html = (
            "<main class='BookPage'>"
            "<h1 data-testid='bookTitle'>To Dream in Darkness</h1>"
            "<div class='PreReleaseDetails'>"
            "<span> Not yet published </span> Expected<!-- --> 27 Oct 26"
            "</div></main>"
        )
        parsed = release_sources.parse_goodreads_html(html)
        self.assertEqual(parsed.title, "To Dream in Darkness")
        self.assertEqual(parsed.release_date, datetime.date(2026, 10, 27))

    def test_blurb_condenses_blank_lines(self) -> None:
        html = (
            "<main class='BookPage'>"
            "<h1 data-testid='bookTitle'>X</h1>"
            "<div class='PreReleaseDetails'>Expected 27 Oct 26</div>"
            "<div class='BookPageMetadataSection__description'>"
            "<div class='Formatted'><p>One</p><p></p><p>Two</p></div>"
            "</div></main>"
        )
        parsed = release_sources.parse_goodreads_html(html)
        self.assertEqual(parsed.blurb, "One\nTwo")

    def test_missing_release_date_raises(self) -> None:
        with self.assertRaises(release_sources.BookScrapeError) as ctx:
            release_sources.parse_goodreads_html(
                "<main class='BookPage'><h1 data-testid='bookTitle'>X</h1></main>"
            )
        self.assertEqual(ctx.exception.key, "releases.errors.no_release_date")


class ParseNetgalleyTests(unittest.TestCase):
    def test_microdata(self) -> None:
        parsed = release_sources.parse_netgalley_html(NETGALLEY_HTML)
        self.assertEqual(parsed.title, "NetGalley Book")
        self.assertEqual(parsed.authors, ["Sam Writer"])
        self.assertEqual(parsed.release_date, datetime.date(2026, 10, 13))
        self.assertEqual(parsed.image_url, "https://example.com/ng.jpg")
        self.assertEqual(parsed.tags, ["Mystery"])
        self.assertIn("Interesting.", parsed.blurb)


class BookDataSerializationTests(unittest.TestCase):
    def test_roundtrip(self) -> None:
        data = BookData(
            title="T",
            authors=["A", "B"],
            release_date=datetime.date(2026, 10, 13),
            blurb="b",
            image_url=None,
            tags=["x"],
            source="goodreads",
            source_id="1",
            url="https://goodreads.com/book/show/1",
        )
        self.assertEqual(
            release_sources.book_data_from_dict(
                release_sources.book_data_to_dict(data)
            ),
            data,
        )


class ReleaseEmbedTests(unittest.TestCase):
    class _Book:
        def __init__(self, **kwargs) -> None:
            self.id = 1
            self.title = "The Book"
            self.authors = ["Ada Author"]
            self.release_date = datetime.date(2026, 10, 13)
            self.blurb = ""
            self.image_url = None
            self.source = "goodreads"
            self.source_id = "1"
            self.url = "https://goodreads.com/book/show/1"
            self.tags: list[str] = []
            self.announcement_sent = False
            self.discord_user_id = 42
            self.created_at = datetime.datetime(2026, 1, 1)
            self.__dict__.update(kwargs)

    def test_embed_contents(self) -> None:
        embed = release_service.build_book_embed(
            self._Book(), FakeMember(), FakeClient()
        )
        self.assertEqual(embed.title, "The Book")
        self.assertEqual(embed.url, "https://goodreads.com/book/show/1")
        self.assertIn("Ada Author", embed.fields[0].value)
        self.assertIn(t("releases.sources.goodreads"), embed.footer.text)
        self.assertIn("(id: the-book)", embed.footer.text)

    def test_release_date_is_plain_text(self) -> None:
        embed = release_service.build_book_embed(
            self._Book(), FakeMember(), FakeClient()
        )
        field = next(
            entry
            for entry in embed.fields
            if entry.name == t("releases.embed.release_date_field")
        )
        self.assertEqual(field.value, "October 13, 2026")
        self.assertNotIn("<t:", field.value)

    def test_embed_prefers_stored_reference(self) -> None:
        embed = release_service.build_book_embed(
            self._Book(reference="custom-handle"), FakeMember(), FakeClient()
        )
        self.assertIn("(id: custom-handle)", embed.footer.text)

    @staticmethod
    def _count_release_lines(embeds) -> int:
        return sum(
            line.startswith("- ")
            for embed in embeds
            for field in embed.fields
            for line in field.value.split("\n")
        )

    def test_month_embed_uses_date_fields_with_markdown_list(self) -> None:
        embed = release_service.build_month_embeds(
            [self._Book()], FakeClient()
        )[0]
        self.assertIsNone(embed.description)
        self.assertEqual(len(embed.fields), 1)
        field = embed.fields[0]
        self.assertEqual(field.name, "October 13th")
        self.assertTrue(
            field.value.startswith("- **The Book** by Ada Author")
        )
        self.assertIn("<@42>", field.value)
        self.assertIsNone(embed.image.url)

    def test_month_embed_does_not_strike_announced(self) -> None:
        books = [
            self._Book(id=1, announcement_sent=True),
            self._Book(id=2, announcement_sent=False, title="Other"),
        ]
        embeds = release_service.build_month_embeds(
            books, FakeClient()
        )
        self.assertEqual(len(embeds), 1)
        self.assertNotIn("~~", embeds[0].fields[0].value)

    def test_month_embed_continues_in_new_embed(self) -> None:
        start = datetime.date(2026, 10, 1)
        books = [
            self._Book(
                id=index,
                title=f"Book {index}",
                release_date=start + datetime.timedelta(days=index),
            )
            for index in range(30)
        ]
        embeds = release_service.build_month_embeds(
            books, FakeClient()
        )
        self.assertGreater(len(embeds), 1)
        self.assertEqual(self._count_release_lines(embeds), len(books))

    def test_month_embed_splits_a_crowded_date(self) -> None:
        books = [
            self._Book(
                id=index,
                title=f"An Extremely Long Book Title Number {index}",
            )
            for index in range(120)
        ]
        embeds = release_service.build_month_embeds(
            books, FakeClient()
        )
        self.assertGreater(len(embeds), 1)
        self.assertEqual(self._count_release_lines(embeds), len(books))
        for embed in embeds:
            for field in embed.fields:
                self.assertLessEqual(len(field.value), 1024)

    def test_month_embed_footer_counts_releases(self) -> None:
        books = [self._Book(id=index, title=f"B{index}") for index in range(3)]
        embeds = release_service.build_month_embeds(
            books, FakeClient()
        )
        self.assertEqual(embeds[-1].footer.text, "3 releases")

    def test_month_embed_footer_is_singular_for_one(self) -> None:
        embeds = release_service.build_month_embeds(
            [self._Book()], FakeClient()
        )
        self.assertEqual(embeds[-1].footer.text, "1 release")

    def test_search_key_ignores_case_and_punctuation(self) -> None:
        self.assertEqual(
            release_service.search_key("K. J. Charles"), "kjcharles"
        )
        self.assertEqual(
            release_service.search_key("KJ Charles"), "kjcharles"
        )

    def test_search_key_keeps_accented_letters(self) -> None:
        self.assertEqual(release_service.search_key("Brontë"), "brontë")

    def test_confirm_embed_has_instruction_and_background(self) -> None:
        embed = release_service.build_confirm_embed(FakeClient())
        self.assertEqual(embed.title, t("releases.update.instruction_title"))
        self.assertEqual(
            embed.description, t("releases.update.instruction_body")
        )
        self.assertEqual(embed.image.url, FakeClient.transparent_embed_image)

    def test_disambiguate_embed_urls_unshares_same_url(self) -> None:
        first = discord.Embed(url="https://goodreads.com/book/show/1")
        second = discord.Embed(url="https://goodreads.com/book/show/1")
        release_service.disambiguate_embed_urls([first, second])
        self.assertNotEqual(first.url, second.url)

    def test_disambiguate_embed_urls_skips_urlless_embeds(self) -> None:
        embed = discord.Embed(title="No url")
        release_service.disambiguate_embed_urls([embed])
        self.assertIsNone(embed.url)

    def test_blurb_can_be_omitted(self) -> None:
        book = self._Book(blurb="A thrilling tale.")
        field = t("releases.embed.description_field")
        with_blurb = release_service.build_book_embed(book, None, FakeClient())
        without_blurb = release_service.build_book_embed(
            book, None, FakeClient(), include_blurb=False
        )
        self.assertIn(field, [f.name for f in with_blurb.fields])
        self.assertNotIn(field, [f.name for f in without_blurb.fields])


class BookReferenceTests(unittest.TestCase):
    def test_base_uses_first_two_words(self) -> None:
        self.assertEqual(
            release_service.book_reference("To Dream in Darkness"),
            "to-dream",
        )

    def test_strips_punctuation_and_possessives(self) -> None:
        self.assertEqual(
            release_service.book_reference("A Court's Throne: Part 2"),
            "a-courts",
        )

    def test_short_title_keeps_all_words(self) -> None:
        self.assertEqual(release_service.book_reference("Dune"), "dune")

    def test_blank_title_falls_back(self) -> None:
        self.assertEqual(release_service.book_reference("   "), "book")

    def test_unique_prefers_two_words(self) -> None:
        self.assertEqual(
            release_service.unique_reference("To Dream in Darkness", set()),
            "to-dream",
        )

    def test_unique_escalates_to_three_words(self) -> None:
        self.assertEqual(
            release_service.unique_reference(
                "To Dream in Darkness", {"to-dream"}
            ),
            "to-dream-in",
        )

    def test_unique_adds_random_suffix_when_exhausted(self) -> None:
        handle = release_service.unique_reference("Untitled", {"untitled"})
        self.assertTrue(handle.startswith("untitled-"))
        self.assertEqual(len(handle), len("untitled-") + 4)
        self.assertNotEqual(handle, "untitled")

    def test_unique_separates_two_untitled_books(self) -> None:
        taken = {"untitled"}
        second = release_service.unique_reference("Untitled", taken)
        self.assertNotEqual(second, "untitled")
        self.assertNotIn(second, taken)


class OrdinalTests(unittest.TestCase):
    def test_first_three(self) -> None:
        self.assertEqual(ordinal(1), "1st")
        self.assertEqual(ordinal(2), "2nd")
        self.assertEqual(ordinal(3), "3rd")

    def test_teens_use_th(self) -> None:
        self.assertEqual(ordinal(11), "11th")
        self.assertEqual(ordinal(12), "12th")
        self.assertEqual(ordinal(13), "13th")

    def test_twenties(self) -> None:
        self.assertEqual(ordinal(21), "21st")
        self.assertEqual(ordinal(22), "22nd")
        self.assertEqual(ordinal(23), "23rd")
        self.assertEqual(ordinal(30), "30th")


class ParseDaysTests(unittest.TestCase):
    def test_accepts_a_plain_number(self) -> None:
        self.assertEqual(settings_cmds.parse_days("30"), 30)

    def test_ignores_surrounding_whitespace(self) -> None:
        self.assertEqual(settings_cmds.parse_days("  7  "), 7)

    def test_accepts_the_bounds(self) -> None:
        self.assertEqual(
            settings_cmds.parse_days(str(settings_cmds.MIN_DAYS)),
            settings_cmds.MIN_DAYS,
        )
        self.assertEqual(
            settings_cmds.parse_days(str(settings_cmds.MAX_DAYS)),
            settings_cmds.MAX_DAYS,
        )

    def test_rejects_non_numbers(self) -> None:
        for value in ("", "abc", "3.5", "-5", "10 days"):
            with self.assertRaises(ValueError):
                settings_cmds.parse_days(value)

    def test_rejects_out_of_range(self) -> None:
        for value in ("0", str(settings_cmds.MAX_DAYS + 1)):
            with self.assertRaises(ValueError):
                settings_cmds.parse_days(value)


class ParseHourTests(unittest.TestCase):
    def test_accepts_a_plain_hour(self) -> None:
        self.assertEqual(settings_cmds.parse_hour("13"), 13)

    def test_accepts_the_bounds(self) -> None:
        self.assertEqual(settings_cmds.parse_hour("0"), settings_cmds.MIN_HOUR)
        self.assertEqual(settings_cmds.parse_hour("23"), settings_cmds.MAX_HOUR)

    def test_rejects_non_numbers(self) -> None:
        for value in ("", "abc", "13:00"):
            with self.assertRaises(ValueError):
                settings_cmds.parse_hour(value)

    def test_rejects_out_of_range(self) -> None:
        for value in ("24", "-1"):
            with self.assertRaises(ValueError):
                settings_cmds.parse_hour(value)


class ParseChannelIdTests(unittest.TestCase):
    def test_accepts_a_mention(self) -> None:
        self.assertEqual(
            settings_cmds.parse_channel_id("<#123456789>"), 123456789
        )

    def test_accepts_a_bare_id(self) -> None:
        self.assertEqual(settings_cmds.parse_channel_id("123456789"), 123456789)

    def test_clear_returns_none(self) -> None:
        self.assertIsNone(settings_cmds.parse_channel_id("none"))
        self.assertIsNone(settings_cmds.parse_channel_id("NONE"))

    def test_rejects_garbage(self) -> None:
        for value in ("", "#chan", "<#>", "abc"):
            with self.assertRaises(ValueError):
                settings_cmds.parse_channel_id(value)


class ParseUrlTests(unittest.TestCase):
    def test_accepts_http_and_https(self) -> None:
        self.assertEqual(
            settings_cmds.parse_url("http://example.com/a.png"),
            "http://example.com/a.png",
        )
        self.assertEqual(
            settings_cmds.parse_url("  https://example.com/a.png  "),
            "https://example.com/a.png",
        )

    def test_clear_returns_none(self) -> None:
        self.assertIsNone(settings_cmds.parse_url("none"))

    def test_rejects_other_schemes(self) -> None:
        for value in ("", "example.com", "ftp://example.com"):
            with self.assertRaises(ValueError):
                settings_cmds.parse_url(value)


class ParseColorTests(unittest.TestCase):
    def test_accepts_hex(self) -> None:
        self.assertEqual(
            settings_cmds.parse_color("#97a97c"), discord.Colour(0x97A97C)
        )
        self.assertEqual(
            settings_cmds.parse_color("97A97C"), discord.Colour(0x97A97C)
        )

    def test_clear_returns_none(self) -> None:
        self.assertIsNone(settings_cmds.parse_color("none"))

    def test_rejects_garbage(self) -> None:
        for value in ("", "red", "#12345"):
            with self.assertRaises(ValueError):
                settings_cmds.parse_color(value)


class ParseSecretTests(unittest.TestCase):
    def test_accepts_a_cookie_header(self) -> None:
        self.assertEqual(
            settings_cmds.parse_secret("a=b; c=d"), "a=b; c=d"
        )
        self.assertEqual(
            settings_cmds.parse_secret("Cookie: a=b; c=d"), "a=b; c=d"
        )

    def test_clear_returns_none(self) -> None:
        self.assertIsNone(settings_cmds.parse_secret("none"))

    def test_rejects_garbage(self) -> None:
        for value in ("", "abc", "a=b\nc=d"):
            with self.assertRaises(ValueError):
                settings_cmds.parse_secret(value)


class ParseMessageLinkSettingTests(unittest.TestCase):
    LINK = "https://discord.com/channels/1/222/333"

    def test_accepts_a_jump_link(self) -> None:
        self.assertEqual(
            settings_cmds.parse_message_link_setting(self.LINK), self.LINK
        )
        self.assertEqual(
            settings_cmds.parse_message_link_setting(f"  {self.LINK}  "),
            self.LINK,
        )

    def test_clear_returns_none(self) -> None:
        self.assertIsNone(settings_cmds.parse_message_link_setting("none"))

    def test_rejects_garbage(self) -> None:
        for value in ("", "123", "https://example.com", "https://discord.com/channels/1"):
            with self.assertRaises(ValueError):
                settings_cmds.parse_message_link_setting(value)


class AddMissingColumnsTests(unittest.TestCase):
    def test_adds_columns_the_models_declare(self) -> None:
        from sqlalchemy import create_engine, inspect as sa_inspect, text

        engine = create_engine("sqlite://")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE bot_settings ("
                    "id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, "
                    "updates_channel_id BIGINT, "
                    "transparent_embed_image VARCHAR(512), "
                    "default_embed_color VARCHAR(7))"
                )
            )
        with engine.begin() as conn:
            added = db_module._add_missing_columns(conn)
            columns = {
                col["name"]
                for col in sa_inspect(conn).get_columns("bot_settings")
            }
        engine.dispose()
        self.assertIn("bot_settings.reference_forum_channel_id", added)
        self.assertIn("bot_settings.reference_message_link", added)
        self.assertIn("bot_settings.admin_test_channel_id", added)
        self.assertIn("reference_message_link", columns)

    def test_leaves_existing_columns_alone(self) -> None:
        from sqlalchemy import create_engine

        engine = create_engine("sqlite://")
        with engine.begin() as conn:
            added = db_module._add_missing_columns(conn)
        engine.dispose()
        self.assertEqual(added, [])


class SettingsDisplayTests(unittest.TestCase):
    class _Releases:
        purge_days = 30

    class _Streaks:
        log_retention_days = 90

    class _Reviews:
        repost_cooldown_days = 1

    class _BotSettings:
        updates_channel_id = 42
        daily_reset_hour = 6
        transparent_embed_image = "https://example.com/bg.png"
        default_embed_color = "#97a97c"
        reference_forum_channel_id = 77
        reference_message_link = (
            "https://discord.com/channels/1/222/333"
        )
        gen_chat_channel_id = 55
        admin_test_channel_id = 99
        goodreads_session_cookie = "a=b; c=d"

    class _Client:
        def __init__(self) -> None:
            self.releases = SettingsDisplayTests._Releases()
            self.streaks = SettingsDisplayTests._Streaks()
            self.reviews = SettingsDisplayTests._Reviews()
            self.bot_settings = SettingsDisplayTests._BotSettings()

    class _Interaction:
        def __init__(self) -> None:
            self.client = SettingsDisplayTests._Client()

    def test_every_key_renders(self) -> None:
        interaction = self._Interaction()
        for key in settings_cmds.SETTING_KEYS:
            self.assertTrue(settings_cmds.current_display(interaction, key))

    def test_reset_hour_names_its_timezone(self) -> None:
        interaction = self._Interaction()
        rendered = settings_cmds.current_display(
            interaction, settings_cmds.DAILY_RESET_HOUR
        )
        self.assertEqual(rendered, "06:00 UTC")

    def test_description_lists_each_setting(self) -> None:
        interaction = self._Interaction()
        description = "\n".join(
            settings_cmds.build_setting_blocks(interaction)
        )
        for key in settings_cmds.SETTING_KEYS:
            self.assertIn(settings_cmds.setting_label(key), description)
        self.assertIn("-# ", description)
        self.assertIn("Value: `30` days", description)
        self.assertIn("Value: <#42>", description)
        self.assertNotIn("`<#42>`", description)

    def test_secret_value_is_masked(self) -> None:
        interaction = self._Interaction()
        self.assertEqual(
            settings_cmds.current_display(
                interaction, settings_cmds.GOODREADS_SESSION_COOKIE
            ),
            "set",
        )

    def test_expected_hints_resolve(self) -> None:
        for kind in set(settings_cmds._KINDS.values()):
            self.assertTrue(
                t(
                    f"settings.edit.expected.{kind}",
                    min=settings_cmds.MIN_DAYS,
                    max=settings_cmds.MAX_DAYS,
                    min_hour=settings_cmds.MIN_HOUR,
                    max_hour=settings_cmds.MAX_HOUR,
                )
            )

    def test_edit_success_text_resolves(self) -> None:
        rendered = t("settings.edit.success", label="Streak logs", value="90 days")
        self.assertIn("Streak logs", rendered)
        self.assertIn("90 days", rendered)


class CondenseNewlinesTests(unittest.TestCase):
    def test_collapses_blank_lines(self) -> None:
        self.assertEqual(
            release_sources._condense_newlines("a\n\n\nb\n\nc"), "a\nb\nc"
        )

    def test_normalises_carriage_returns(self) -> None:
        self.assertEqual(
            release_sources._condense_newlines("a\r\n\r\nb"), "a\nb"
        )

    def test_plain_text_is_unchanged(self) -> None:
        self.assertEqual(
            release_sources._condense_newlines("one\n two"), "one\n two"
        )


class EmbedBatchTests(unittest.TestCase):
    @staticmethod
    def _embed(size: int) -> discord.Embed:
        return discord.Embed(title="x" * size)

    def test_caps_at_ten_per_message(self) -> None:
        embeds = [self._embed(10) for _ in range(25)]
        self.assertEqual(
            [len(batch) for batch in release_service._embed_batches(embeds)],
            [10, 10, 5],
        )

    def test_splits_on_total_size(self) -> None:
        embeds = [self._embed(3000), self._embed(3000), self._embed(100)]
        self.assertEqual(
            [len(batch) for batch in release_service._embed_batches(embeds)],
            [1, 2],
        )

    def test_single_oversized_embed_is_kept(self) -> None:
        embeds = [self._embed(6000)]
        self.assertEqual(
            [len(batch) for batch in release_service._embed_batches(embeds)],
            [1],
        )


class SendEmbedBatchesTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _embed(size: int) -> discord.Embed:
        return discord.Embed(title="x" * size)

    async def test_posts_all_embeds_across_messages(self) -> None:
        channel = FakeSendChannel()
        embeds = [self._embed(10) for _ in range(25)]
        posted = await release_service._send_embed_batches(channel, embeds)
        self.assertEqual(posted, list(range(25)))
        self.assertEqual(
            [len(batch) for _, batch in channel.messages], [10, 10, 5]
        )

    async def test_splits_further_when_discord_rejects_batch(self) -> None:
        channel = FakeSendChannel(max_embeds=4)
        embeds = [self._embed(10) for _ in range(10)]
        posted = await release_service._send_embed_batches(channel, embeds)
        self.assertEqual(posted, list(range(10)))
        for _, batch in channel.messages:
            self.assertLessEqual(len(batch), 4)

    async def test_content_is_only_on_the_first_message(self) -> None:
        channel = FakeSendChannel()
        embeds = [self._embed(10) for _ in range(12)]
        await release_service._send_embed_batches(
            channel, embeds, content="heads up"
        )
        self.assertEqual(channel.messages[0][0], "heads up")
        self.assertTrue(all(c is None for c, _ in channel.messages[1:]))

    async def test_unsendable_single_embed_is_skipped(self) -> None:
        channel = FakeSendChannel(max_embeds=0)
        posted = await release_service._send_embed_batches(
            channel, [self._embed(10)]
        )
        self.assertEqual(posted, [])
        self.assertEqual(channel.messages, [])


class PostMonthlyTests(unittest.IsolatedAsyncioTestCase):
    class _Service(release_service.ReleaseService):
        def __init__(self, books) -> None:
            super().__init__(1)
            self._books = books
            self.marked: list[str] = []

        async def month_releases(self, year, month):
            return list(self._books)

        async def mark_monthly_posted(self, period):
            self.marked.append(period)

    @staticmethod
    def _book():
        return ReleaseEmbedTests._Book()

    async def test_failed_send_is_not_marked_posted(self) -> None:
        service = self._Service([self._book()])
        channel = FakeSendChannel(max_embeds=0)
        await service._post_monthly(
            None, channel, FakeClient(), datetime.date(2026, 10, 1)
        )
        self.assertEqual(service.marked, [])

    async def test_successful_send_is_marked_posted(self) -> None:
        service = self._Service([self._book()])
        channel = FakeSendChannel()
        await service._post_monthly(
            None, channel, FakeClient(), datetime.date(2026, 10, 1)
        )
        self.assertEqual(service.marked, ["2026-10"])

    async def test_force_monthly_does_not_mark_posted(self) -> None:
        service = self._Service([self._book()])
        channel = FakeSendChannel()
        await service.force_post_monthly(None, channel, FakeClient())
        self.assertEqual(service.marked, [])
        self.assertTrue(channel.messages)


class MonthOptionsTests(unittest.TestCase):
    def test_spans_twelve_months(self) -> None:
        options = release_cmds._month_options(datetime.date(2026, 11, 15))
        self.assertEqual(len(options), 12)
        self.assertEqual(options[0].value, "2026-11-01")
        self.assertEqual(options[-1].value, "2027-10-01")
        self.assertIn("November 2026", options[0].label)


class ReleaseSearchHelpersTests(unittest.TestCase):
    def test_parse_user_id_from_mention(self) -> None:
        self.assertEqual(
            release_service.parse_user_id("<@123456789>"), 123456789
        )
        self.assertEqual(
            release_service.parse_user_id("<@!123456789>"), 123456789
        )

    def test_parse_user_id_from_numeric_snowflake(self) -> None:
        self.assertEqual(
            release_service.parse_user_id(" 123456789012345678 "),
            123456789012345678,
        )

    def test_parse_user_id_rejects_text(self) -> None:
        self.assertIsNone(release_service.parse_user_id("KJ Charles"))

    def test_parse_user_id_ignores_short_number(self) -> None:
        self.assertIsNone(release_service.parse_user_id("1984"))

    def test_format_plain_date(self) -> None:
        self.assertEqual(
            release_service.format_plain_date(datetime.date(2026, 10, 16)),
            "October 16, 2026",
        )


class StickyIsLastTests(unittest.TestCase):
    class _Channel:
        def __init__(self, last_message_id: int | None) -> None:
            self.last_message_id = last_message_id

    class _Intros:
        def __init__(self, sticky_message_id: int | None) -> None:
            self.sticky_message_id = sticky_message_id

    def test_true_when_sticky_is_the_last_message(self) -> None:
        self.assertTrue(
            bot_main._sticky_is_last(self._Channel(50), self._Intros(50))
        )

    def test_false_when_another_message_is_last(self) -> None:
        self.assertFalse(
            bot_main._sticky_is_last(self._Channel(51), self._Intros(50))
        )

    def test_false_when_no_sticky_is_stored(self) -> None:
        self.assertFalse(
            bot_main._sticky_is_last(self._Channel(50), self._Intros(None))
        )

    def test_false_when_channel_has_no_messages(self) -> None:
        self.assertFalse(
            bot_main._sticky_is_last(self._Channel(None), self._Intros(None))
        )


if __name__ == "__main__":
    unittest.main()
