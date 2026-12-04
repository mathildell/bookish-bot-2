"""Unit tests for the monthly TBR.

No network, database or Discord connection is required.
"""

from __future__ import annotations

import asyncio
import unittest
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from bot.commands import tbr as tbr_commands
from bot.services import tbr as tbr_service
from bot.services import tbr_events, tbr_reader
from bot.services.level import LevelChangeResult
from bot.services.members import MemberLookup
from bot.services.text import placement
from bot.texts import t


def books(*statuses: str) -> list[tbr_service.Book]:
    return [tbr_service.Book(f"b{i}", status) for i, status in enumerate(statuses)]


def standing(user_id, tally, xp, *, total=0, frozen=False):
    return tbr_service.Standing(user_id, tally, xp, total, frozen)


class HeadingTests(unittest.TestCase):
    def test_reads_months_from_headings(self) -> None:
        for content in (
            "## Desiree's March TBR",
            "intro\n# MAR tbr\n- a",
            "### mar. list",
        ):
            self.assertEqual(tbr_service.heading_months(content), [3], content)
        self.assertEqual(tbr_service.heading_months("## Sept TBR"), [9])

    def test_ignores_text_outside_headings(self) -> None:
        for content in ("My March TBR", "-# march", "#### march", "#march"):
            self.assertEqual(tbr_service.heading_months(content), [], content)


class WindowTests(unittest.TestCase):
    # The reset is 06:00 UTC.
    def test_opens_three_days_before_the_first(self) -> None:
        content = "## March TBR"
        self.assertIsNone(
            tbr_service.list_month(content, datetime(2027, 2, 26, 5, 59), 7)
        )
        self.assertEqual(
            tbr_service.list_month(content, datetime(2027, 2, 26, 6), 7), "2027-03"
        )

    def test_closes_after_the_join_days(self) -> None:
        content = "## March TBR"
        self.assertEqual(
            tbr_service.list_month(content, datetime(2027, 3, 9, 5, 59), 7),
            "2027-03",
        )
        self.assertIsNone(
            tbr_service.list_month(content, datetime(2027, 3, 9, 6), 7)
        )

    def test_infers_the_year_across_new_year(self) -> None:
        self.assertEqual(
            tbr_service.list_month("# January TBR", datetime(2026, 12, 30, 12), 7),
            "2027-01",
        )

    def test_months_in_play(self) -> None:
        self.assertEqual(
            tbr_service.months_in_play(datetime(2026, 12, 15)), ["2026-12"]
        )
        self.assertEqual(
            tbr_service.months_in_play(datetime(2026, 12, 29, 6)),
            ["2026-12", "2027-01"],
        )

    def test_tally_is_the_reset_on_the_next_first(self) -> None:
        self.assertEqual(tbr_service.tally_time("2026-12"), datetime(2027, 1, 1, 6))

    def test_parse_month(self) -> None:
        today = date(2026, 12, 20)
        self.assertEqual(tbr_service.parse_month(None, today), "2026-12")
        self.assertEqual(tbr_service.parse_month("January", today), "2027-01")
        self.assertEqual(tbr_service.parse_month("2025-3", today), "2025-03")
        self.assertIsNone(tbr_service.parse_month("2025-13", today))
        self.assertIsNone(tbr_service.parse_month("soon", today))


class ScoreTests(unittest.TestCase):
    def test_read_and_dnf_points(self) -> None:
        tally = tbr_service.tally_books(books("read", "dnf", "tbr", "reading"))
        self.assertEqual((tally.points, tally.score, tally.xp(500)), (1.5, 0.375, 188))

    def test_full_and_empty_lists(self) -> None:
        self.assertEqual(tbr_service.tally_books(books("read", "read")).xp(800), 800)
        self.assertEqual(tbr_service.tally_books([]).xp(500), 0)

    def test_ties_share_a_place(self) -> None:
        full = tbr_service.tally_books(books("read"))
        none = tbr_service.tally_books(books("tbr"))
        lines = tbr_events.ranked_entries(
            [standing(1, none, 0), standing(2, full, 500), standing(3, full, 500)]
        )
        first, third = placement(0), placement(2)
        self.assertIn(f"{first} <@2>", lines[0])
        self.assertIn(f"{first} <@3>", lines[1])
        self.assertIn(f"{third} <@1>", lines[2])
        self.assertIn("0%", lines[2])

    def test_shows_the_level_progress_earned(self) -> None:
        full = tbr_service.tally_books(books("read"))
        [block] = tbr_events.ranked_entries([standing(1, full, 500)])
        self.assertIn("**`500` XP** (Level `0` → `2`", block)

    def test_frozen_xp_is_struck_out_and_not_applied(self) -> None:
        full = tbr_service.tally_books(books("read"))
        result = standing(1, full, 500, frozen=True)
        self.assertEqual(result.change.new_total_xp, result.change.old_total_xp)
        [block] = tbr_events.ranked_entries([result])
        self.assertIn("~~**`500` XP**~~", block)
        self.assertIn(t("level.frozen"), block)


class ReaderTests(unittest.TestCase):
    def test_parses_a_fenced_reply(self) -> None:
        reply = '```json\n{"books": [{"title": "A", "status": "READ"}, {"title": "B", "status": "?"}]}\n```'
        self.assertEqual(
            [book.status for book in tbr_reader.parse_books(reply)], ["read", "tbr"]
        )

    def test_rejects_garbage(self) -> None:
        for reply in ("nope", "{}", '{"books": "x"}', '{"books": [1]}'):
            with self.assertRaises(tbr_reader.TbrReadError):
                tbr_reader.parse_books(reply)

    def test_chatbot_off_never_calls_the_model(self) -> None:
        chat = SimpleNamespace(complete_json=AsyncMock())
        reader = tbr_reader.TbrReader(chat, SimpleNamespace(chat_enabled=False))
        with self.assertRaises(tbr_reader.TbrReadError):
            asyncio.run(reader.read("## March"))
        chat.complete_json.assert_not_called()


class ReminderTests(unittest.TestCase):
    def test_single_message(self) -> None:
        messages = tbr_events.reminder_messages(
            [1, 2], link="https://x", when=datetime(2027, 1, 1, 6)
        )
        self.assertEqual(len(messages), 1)
        self.assertIn("<@1> <@2>", messages[0])
        self.assertIn("<t:1798783200:F>", messages[0])

    def test_many_participants_are_split(self) -> None:
        messages = tbr_events.reminder_messages(
            list(range(10**17, 10**17 + 250)),
            link="https://x",
            when=datetime(2027, 1, 1, 6),
        )
        self.assertGreater(len(messages), 1)
        self.assertTrue(all(len(message) <= 2000 for message in messages))


class _FakeService(tbr_service.TbrService):
    def __init__(self, entries) -> None:
        super().__init__(guild_id=1)
        self.row = SimpleNamespace(
            state="open",
            month="2026-12",
            roster_message_id=99,
            emoji=None,
            emoji2=None,
        )
        self.rows = {entry.id: entry for entry in entries}
        self.payments: list[int] = []

    async def month(self, month):
        return self.row

    async def update_month(self, month, **values):
        self.row.__dict__.update(values)

    async def entries(self, month):
        return list(self.rows.values())

    async def record_tally(self, entry_id, tally):
        entry = self.rows[entry_id]
        entry.books, entry.read_books, entry.dnf_books = (
            tally.books,
            tally.read,
            tally.dnf,
        )

    async def delete_entry(self, entry_id):
        del self.rows[entry_id]

    async def pay(self, entry_id):
        entry = self.rows[entry_id]
        if entry.paid:
            return None
        entry.paid = True
        entry.xp = 500
        entry.total_before, entry.xp_frozen = 0, False
        self.payments.append(entry_id)
        return LevelChangeResult(1, 1, 0, 0)


def _entry(number: int):
    return SimpleNamespace(
        id=number,
        month="2026-12",
        user_id=number,
        thread_id=number,
        message_id=number,
        books=None,
        read_books=None,
        dnf_books=None,
        paid=False,
        xp=None,
    )


class TallyTests(unittest.TestCase):
    def _run(self, service, readings, absent=()):
        roster = SimpleNamespace(delete=AsyncMock())
        masterpost = SimpleNamespace(
            send=AsyncMock(), get_partial_message=lambda _: roster
        )
        self.roster = roster

        async def read(guild, svc, reader, entry, *, persist):
            reading = readings[entry.id]
            if reading.tally is not None:
                await svc.record_tally(entry.id, reading.tally)
            return reading

        async def lookups(guild, ids):
            return [MemberLookup(None, absent=i in absent) for i in ids]

        alert = AsyncMock()
        with patch.object(
            tbr_events, "_open_masterpost", AsyncMock(return_value=masterpost)
        ), patch.object(tbr_events, "_read_entry", read), patch.object(
            tbr_events, "resolve_member_lookups", lookups
        ), patch.object(tbr_events, "_alert_failure", alert), patch.object(
            tbr_events, "leaderboard_embeds", lambda *args, **kwargs: ["board"]
        ):
            done = asyncio.run(
                tbr_events.run_tally(None, None, service, None, "2026-12", None)
            )
        return done, masterpost, alert

    def test_nobody_is_paid_until_every_list_is_read(self) -> None:
        entries = [_entry(1), _entry(2)]
        service = _FakeService(entries)
        full = tbr_service.tally_books(books("read"))
        done, masterpost, alert = self._run(
            service,
            {
                1: tbr_events.Reading(entries[0], tally=full),
                2: tbr_events.Reading(entries[1], error="down"),
            },
        )
        self.assertFalse(done)
        self.assertEqual(service.payments, [])
        self.assertEqual(service.row.state, "failed")
        masterpost.send.assert_not_called()
        alert.assert_awaited_once()

    def test_pays_posts_and_closes_once(self) -> None:
        entries = [_entry(1), _entry(2)]
        service = _FakeService(entries)
        full = tbr_service.tally_books(books("read"))
        readings = {i: tbr_events.Reading(entries[i - 1], tally=full) for i in (1, 2)}
        done, masterpost, _ = self._run(service, readings, absent={2})
        self.assertTrue(done)
        self.assertEqual(service.payments, [1])
        self.assertEqual(service.row.state, "done")
        masterpost.send.assert_awaited_once()
        self.roster.delete.assert_awaited_once()
        self.assertIsNone(service.row.roster_message_id)
        done, masterpost, _ = self._run(service, readings)
        self.assertEqual(service.payments, [1])
        masterpost.send.assert_not_called()


class WelcomeTests(unittest.TestCase):
    def _welcome(self, source):
        service = tbr_service.TbrService(guild_id=1)
        thread = SimpleNamespace(id=1, send=AsyncMock())
        with patch.object(
            tbr_events, "fetch_source_message", AsyncMock(return_value=source)
        ):
            asyncio.run(tbr_events.welcome_thread(thread, service))
        return thread

    def test_reposts_and_pins_the_chosen_message(self) -> None:
        source = SimpleNamespace(id=2, content="Hello readers", embeds=[])
        thread = self._welcome(source)
        thread.send.assert_awaited_once_with(content="Hello readers", embeds=None)
        thread.send.return_value.pin.assert_awaited_once()

    def test_falls_back_to_the_built_in_text(self) -> None:
        for source in (None, SimpleNamespace(id=2, content="", embeds=[])):
            thread = self._welcome(source)
            thread.send.assert_awaited_once()
            self.assertIn("TBR thread", thread.send.await_args.args[0])


class LengthWarningTests(unittest.TestCase):
    def test_flags_the_list_while_it_is_over_the_limit(self) -> None:
        service = tbr_service.TbrService(
            guild_id=1, client=SimpleNamespace(user=object())
        )
        service.char_limit = 10
        entry = SimpleNamespace(id=1, length_warned=False)

        async def remember(entry_id, warned):
            entry.length_warned = warned

        service.set_length_warned = remember
        message = SimpleNamespace(
            id=2,
            reply=AsyncMock(),
            add_reaction=AsyncMock(),
            remove_reaction=AsyncMock(),
        )

        def edit(content):
            asyncio.run(tbr_events._check_length(service, entry, message, content))
            return (
                message.reply.await_count,
                message.add_reaction.await_count,
                message.remove_reaction.await_count,
            )

        self.assertEqual(edit("short"), (0, 0, 0))
        self.assertEqual(edit("x" * 11), (1, 1, 0))
        self.assertEqual(edit("x" * 20), (1, 2, 0))
        self.assertEqual(edit("short"), (1, 2, 1))
        self.assertEqual(edit("x" * 11), (2, 3, 1))


class DismissWarningTests(unittest.TestCase):
    def _click(self, user_id: int):
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=user_id),
            channel=SimpleNamespace(owner_id=1),
            response=SimpleNamespace(
                defer=AsyncMock(),
                send_message=AsyncMock(),
                is_done=lambda: False,
            ),
            message=SimpleNamespace(delete=AsyncMock()),
        )

        async def click():
            view = tbr_commands.TbrDismissView()
            await view.children[0].callback(interaction)

        asyncio.run(click())
        return interaction

    def test_the_thread_owner_deletes_the_warning(self) -> None:
        self._click(1).message.delete.assert_awaited_once()

    def test_anyone_else_is_refused(self) -> None:
        interaction = self._click(2)
        interaction.message.delete.assert_not_awaited()
        interaction.response.send_message.assert_awaited_once()


class MasterpostEmbedTests(unittest.TestCase):
    client = SimpleNamespace(default_embed_color=None, transparent_embed_image=None)

    def test_participant_list(self) -> None:
        entry = SimpleNamespace(user_id=5, thread_id=6, message_id=7)
        [embed] = tbr_events.roster_embeds(self.client, 1, "2026-12", [entry], "X")
        self.assertEqual(
            embed.description,
            "## X December 2026 TBR participants X\n"
            "- **<@5>:** [View TBR list](https://discord.com/channels/1/6/7)",
        )
        [embed] = tbr_events.roster_embeds(self.client, 1, "2026-12", [], "X", "Y")
        self.assertTrue(
            embed.description.startswith("## X December 2026 TBR participants Y")
        )

    def test_results_use_the_emoji_and_maximum_xp(self) -> None:
        full = tbr_service.tally_books(books("read"))
        [embed] = tbr_events.leaderboard_embeds(
            self.client, "2026-12", [standing(5, full, 800)], max_xp=800, emoji="X"
        )
        self.assertTrue(
            embed.description.startswith("## X December 2026 TBR results X")
        )
        self.assertIn("800 XP", embed.description)
        self.assertIn("**`800` XP**", embed.description)


class CommandTreeTests(unittest.TestCase):
    def test_group_serialises(self) -> None:
        client = discord.Client(intents=discord.Intents.none())
        tree = discord.app_commands.CommandTree(client)
        payload = tbr_commands.tbr_group.to_dict(tree)
        self.assertEqual(
            {option["name"] for option in payload["options"]},
            {
                "channel",
                "masterpost",
                "welcome",
                "emoji",
                "xp",
                "window",
                "limit",
                "entry",
                "view",
                "dryrun",
            },
        )


if __name__ == "__main__":
    unittest.main()
