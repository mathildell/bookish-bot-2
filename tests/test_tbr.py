"""Unit tests for the monthly TBR.

No network, database or Discord connection is required.
"""

from __future__ import annotations

import asyncio
import json
import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord

from bot.commands import tbr as tbr_commands
from bot.services import tbr as tbr_service
from bot.services import tbr_events, tbr_reader
from bot.services.chat import ChatService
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
            "# March",
            "## Books for Mar",
        ):
            self.assertEqual(tbr_service.heading_months(content), [3], content)
        self.assertEqual(tbr_service.heading_months("## Sept TBR"), [9])

    def test_ignores_text_outside_headings(self) -> None:
        for content in (
            "My March TBR",
            "-# march",
            "#### march",
            "#march",
            "  # march",
            "see # march",
            "#\nmarch",
        ):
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


class ModelRequestTests(unittest.TestCase):
    def test_lists_get_a_longer_limit_and_no_thinking(self) -> None:
        chat = ChatService({"timeout_seconds": 60})
        chat._request_completion = AsyncMock(
            return_value={"choices": [{"message": {"content": '{"books": []}'}}]}
        )
        reader = tbr_reader.TbrReader(chat, SimpleNamespace(chat_enabled=True))
        asyncio.run(reader.read("## March"))
        call = chat._request_completion.await_args
        self.assertEqual(call.args[0]["reasoning_effort"], "none")
        self.assertEqual(call.kwargs["timeout"], tbr_reader.READ_TIMEOUT_SECONDS)


class PlainLegendTests(unittest.TestCase):
    post = (
        "### Legend\n\U0001F33B  \u2014  `TBR`\n\U0001F36F  \u2014  `CURRENTLY READING`\n"
        "\U0001F41D  \u2014  `FINISHED`\n\U0001F49B  \u2014  `READ & FAVORITED`\n"
        "\U0001F34B  \u2014  `DNF`\n### Yearly goals\n100+ books"
    )
    listing = (
        "## December TBR\n\U0001F41D  **La Peur** by A\n\U0001F36F  *City of Dusk*\n"
        "\U0001F33B  **Reborn** by B"
    )

    def _read(self, content, hints=()):
        reply = json.dumps(
            {"books": [{"title": t_, "status": "tbr"} for t_ in
                       ("La Peur", "City of Dusk", "Reborn")]}
        )
        chat = SimpleNamespace(complete_json=AsyncMock(return_value=reply))
        reader = tbr_reader.TbrReader(chat, SimpleNamespace(chat_enabled=True))
        books_ = asyncio.run(reader.read(content, hints))
        return [book.status for book in books_]

    def test_a_plain_legend_is_read_without_the_model(self) -> None:
        reader = tbr_reader.TbrReader(None, None)
        legend = asyncio.run(reader.read_legend(self.post))
        self.assertEqual(
            [pair["status"] for pair in legend.pairs],
            ["tbr", "reading", "read", "read", "dnf"],
        )
        self.assertTrue(tbr_service.legend_intact(legend.lines, self.post))

    def test_the_legend_decides_whatever_the_model_says(self) -> None:
        hints = tbr_reader.scan_legend(self.post).pairs
        self.assertEqual(self._read(self.listing, hints), ["read", "reading", "tbr"])

    def test_the_lists_own_legend_overrides_the_older_one(self) -> None:
        old = [{"symbol": "\U0001F41D", "status": "dnf"}]
        content = self.listing + "\n\U0001F41D = finished\n\U0001F33B = tbr"
        self.assertEqual(self._read(content, old)[0], "read")

    def test_legend_entries_listed_as_books_are_dropped(self) -> None:
        content = (
            "\U0001F384 Not started\n\U0001F381 Finished\n\U0001F622 DNF\n"
            "\U0001F381 **Dolly Parton, Songteller**\n\U0001F384 **Coraline**"
        )
        titles = ["Not started", "\U0001F381 Finished", "DNF", "\U0001F384",
                  ":xmas_present:",
                  "Dolly Parton, Songteller", "Coraline"]
        reply = json.dumps(
            {"books": [{"title": title, "status": "dnf"} for title in titles]}
        )
        chat = SimpleNamespace(complete_json=AsyncMock(return_value=reply))
        reader = tbr_reader.TbrReader(chat, SimpleNamespace(chat_enabled=True))
        self.assertEqual(
            [(b.title, b.status) for b in asyncio.run(reader.read(content))],
            [("Dolly Parton, Songteller", "read"), ("Coraline", "tbr")],
        )

    def test_books_and_notes_are_not_a_legend(self) -> None:
        content = "\U0001F33B The Reading List\n\U0001F41D Finished 3 books\n- read\n- dnf"
        self.assertEqual(tbr_reader.scan_legend(content).pairs, [])

    def test_to_be_read_symbol_forces_tbr_over_the_models_guess(self) -> None:
        content = (
            ":TBR_purple: To be Read\n:Whirl: Finished\n"
            ":TBR_purple: Beauty\n:Whirl: Making Merry"
        )
        reply = json.dumps(
            {
                "books": [
                    {"title": "Beauty", "status": "read"},
                    {"title": "Making Merry", "status": "read"},
                ]
            }
        )
        chat = SimpleNamespace(complete_json=AsyncMock(return_value=reply))
        reader = tbr_reader.TbrReader(chat, SimpleNamespace(chat_enabled=True))
        self.assertEqual(
            [(b.title, b.status) for b in asyncio.run(reader.read(content))],
            [("Beauty", "tbr"), ("Making Merry", "read")],
        )


class RatingTests(unittest.TestCase):
    def _statuses(self, content: str, *replies, hints=()) -> list[str]:
        reply = json.dumps(
            {"books": [{"title": t_, "status": s} for t_, s in replies]}
        )
        chat = SimpleNamespace(complete_json=AsyncMock(return_value=reply))
        reader = tbr_reader.TbrReader(chat, SimpleNamespace(chat_enabled=True))
        return [book.status for book in asyncio.run(reader.read(content, hints))]

    def test_rated_books_are_read(self) -> None:
        content = (
            "# my december TBR\n\U0001f3aa book 1 by author\n"
            "\U0001f921 book 2 by james \u2b50\u2b50\u2b50\n"
            "book 3 <:star_full:1501773717578059807>\n"
            "book 10 \u2b50\ufe0f"
        )
        self.assertEqual(
            self._statuses(
                content,
                ("book 1 by author", "tbr"),
                ("book 2 by james", "reading"),
                ("book 3", "tbr"),
                ("book 10", "reading"),
            ),
            ["tbr", "read", "read", "read"],
        )

    def test_rated_dnfs_and_star_bullets_are_left_alone(self) -> None:
        self.assertEqual(
            self._statuses(
                "\u2b50 Dune\n:star: Emma\nUlysses \u2b50",
                ("Dune", "tbr"),
                ("Emma", "reading"),
                ("Ulysses", "dnf"),
            ),
            ["tbr", "reading", "dnf"],
        )

    def test_a_members_own_meaning_for_stars_wins(self) -> None:
        hints = [{"symbol": "\u2b50", "status": "tbr"}]
        self.assertEqual(
            self._statuses("Dune \u2b50", ("Dune", "tbr"), hints=hints), ["tbr"]
        )


class ReminderTests(unittest.TestCase):
    client = SimpleNamespace(default_embed_color=None, transparent_embed_image=None)

    def _messages(self, readings):
        return tbr_events.reminder_messages(
            self.client, 1, readings, link="https://x", when=datetime(2027, 1, 1, 6)
        )

    @staticmethod
    def _reading(user_id, **values):
        entry = SimpleNamespace(id=user_id, user_id=user_id, thread_id=2, message_id=3)
        return tbr_events.Reading(entry, **values)

    def test_pings_outside_and_progress_inside_the_embed(self) -> None:
        half = tbr_service.tally_books(books("read", "dnf", "tbr", "read"))
        [message] = self._messages(
            [self._reading(1, tally=half), self._reading(2, error="down")]
        )
        self.assertEqual(message["content"], "<@1> <@2>")
        text = message["embed"].description
        self.assertIn("<t:1798783200:f>", text)
        self.assertIn("/channels/1/2/3", text)
        self.assertIn("(2/4 read, plus 1 DNF)", text)
        self.assertIn("(couldn't be counted yet)", text)

    def test_many_participants_are_split_without_losing_anyone(self) -> None:
        ids = range(10**17, 10**17 + 250)
        messages = self._messages([self._reading(i) for i in ids])
        contents = [m["content"] for m in messages if "content" in m]
        self.assertTrue(all(len(content) <= 2000 for content in contents))
        self.assertEqual(sum(content.count("<@") for content in contents), 250)
        embeds = [m["embed"] for m in messages if "embed" in m]
        self.assertTrue(all(len(embed.description) <= 4096 for embed in embeds))
        self.assertEqual(sum(e.description.count("<@") for e in embeds), 250)

    def test_lists_that_changed_during_reading_are_not_counted(self) -> None:
        def entry(number, message_id):
            return SimpleNamespace(id=number, message_id=message_id)

        full = tbr_service.tally_books(books("read"))
        service = SimpleNamespace(
            entries=AsyncMock(
                side_effect=[
                    [entry(1, 10), entry(2, 20), entry(3, 30)],
                    [entry(1, 10), entry(2, 21), entry(3, 30), entry(4, 40)],
                ]
            )
        )
        read = [
            tbr_events.Reading(entry(1, 10), tally=full),
            tbr_events.Reading(entry(2, 20), tally=full),
        ]
        with patch.object(tbr_events, "preview", AsyncMock(return_value=read)):
            readings = asyncio.run(
                tbr_events.reminder_readings(None, service, None, "2026-12")
            )
        # Entry 3 was left out of the preview (its owner left).
        self.assertEqual(
            [(r.entry.id, r.tally) for r in readings],
            [(1, full), (2, None), (4, None)],
        )


class _FakeService(tbr_service.TbrService):
    async def entry(self, month, user_id):
        return next((e for e in self.rows.values() if e.user_id == user_id), None)

    async def projected_standing(self, user_id, tally):
        return tbr_service.Standing(user_id, tally, 1000, 0, False)

    def __init__(self, entries) -> None:
        super().__init__(guild_id=1)
        self.row = SimpleNamespace(
            state="open",
            month="2026-12",
            roster_message_id=99,
            emoji=None,
            emoji2=None,
            review_message_ids=None,
        )
        self.rows = {entry.id: entry for entry in entries}
        self.payments: list[int] = []
        self.later: list[str] = []

    async def unfinished_months(self):
        rows = [self.row] if self.row.state != "done" else []
        return rows + [SimpleNamespace(month=month) for month in self.later]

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
    def _patched(self, service, readings, absent, action):
        roster = SimpleNamespace(delete=AsyncMock(), unpin=AsyncMock())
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

        self.review = AsyncMock()
        self.redraw = AsyncMock()
        self.unpin, self.unmark = AsyncMock(), AsyncMock()
        with patch.object(tbr_events, "_unpin_list", self.unpin), patch.object(
            tbr_events, "_unmark", self.unmark
        ), patch.object(
            tbr_events, "_open_masterpost", AsyncMock(return_value=masterpost)
        ), patch.object(tbr_events, "_read_entry", read), patch.object(
            tbr_events, "refresh_roster", self.redraw
        ), patch.object(
            tbr_events, "resolve_member_lookups", lookups
        ), patch.object(tbr_events, "post_review", self.review), patch.object(
            tbr_events, "leaderboard_embeds", lambda *args, **kwargs: ["board"]
        ):
            return asyncio.run(action()), masterpost

    def _open(self, service, readings, absent=()):
        return self._patched(
            service,
            readings,
            absent,
            lambda: tbr_events.open_review(None, service, None, "2026-12"),
        )[1]

    def _publish(self, service, absent=()):
        return self._patched(
            service,
            {},
            absent,
            lambda: tbr_events.publish(None, None, service, "2026-12", "@admin"),
        )

    def test_the_tally_waits_for_an_admin(self) -> None:
        entries = [_entry(1), _entry(2)]
        service = _FakeService(entries)
        full = tbr_service.tally_books(books("read"))
        masterpost = self._open(
            service,
            {
                1: tbr_events.Reading(entries[0], tally=full),
                2: tbr_events.Reading(entries[1], error="down"),
            },
        )
        self.assertEqual(service.row.state, "review")
        self.assertEqual(service.payments, [])
        masterpost.send.assert_not_called()
        self.review.assert_awaited_once()
        outcome, masterpost = self._publish(service)
        self.assertEqual((outcome, service.payments), ("uncounted", []))
        masterpost.send.assert_not_called()

    def test_a_manual_count_unblocks_publishing_once(self) -> None:
        entries = [_entry(1), _entry(2)]
        service = _FakeService(entries)
        service.later = ["2027-01"]
        service.row.state = "review"
        with patch.object(tbr_events, "post_review", AsyncMock()):
            for entry in entries:
                tally = tbr_service.Tally(books=2, read=1, dnf=0)
                self.assertTrue(
                    asyncio.run(
                        tbr_events.set_counts(
                            None, service, "2026-12", entry.user_id, tally
                        )
                    )
                )
        outcome, masterpost = self._publish(service, absent={2})
        self.assertEqual(outcome, "done")
        self.assertEqual(service.payments, [1])
        self.assertEqual(service.row.state, "done")
        masterpost.send.assert_awaited_once()
        self.roster.unpin.assert_awaited_once()
        self.roster.delete.assert_not_awaited()
        self.unmark.assert_awaited_once()
        self.unpin.assert_awaited_once_with(None, entries[0])
        self.redraw.assert_awaited_once_with(None, service, "2027-01")
        self.review.assert_awaited_once_with(
            None, service, "2026-12", publisher="@admin"
        )
        outcome, masterpost = self._publish(service)
        self.assertEqual((outcome, service.payments), ("closed", [1]))
        masterpost.send.assert_not_called()

    def test_counts_only_change_during_review(self) -> None:
        service = _FakeService([_entry(1)])
        tally = tbr_service.Tally(books=1, read=1, dnf=0)
        self.assertFalse(
            asyncio.run(tbr_events.set_counts(None, service, "2026-12", 1, tally))
        )


class ReviewPostTests(unittest.TestCase):
    client = SimpleNamespace(default_embed_color=None, transparent_embed_image=None)

    def _rows(self, count):
        full = tbr_service.Tally(books=4, read=1, dnf=1)
        rows = []
        for number in range(count):
            entry = SimpleNamespace(user_id=10**18 + number, thread_id=10**18,
                                    message_id=10**18)
            standing = tbr_service.Standing(entry.user_id, full, 1375, 0, False)
            rows.append((tbr_events.Reading(entry, tally=full), standing))
        return rows

    def test_every_member_is_listed_within_discord_limits(self) -> None:
        rows = self._rows(40)
        rows[0] = (rows[0][0], None)
        embeds = tbr_events.review_embeds(self.client, 10**18, "2026-12", rows)
        self.assertEqual(len(embeds), 3)
        self.assertTrue(all(len(e.description) <= 4096 for e in embeds))
        self.assertEqual(sum(e.description.count("<@") for e in embeds), 40)
        self.assertIn("1 list(s) still need counts", embeds[0].description)
        self.assertIn("(1/4 read, plus 1 DNF) -> `1375` XP", embeds[0].description)

    def test_buttons_sit_on_the_last_message_and_leave_when_published(self) -> None:
        row = SimpleNamespace(review_message_ids=[7])
        service = SimpleNamespace(
            client=self.client,
            month=AsyncMock(return_value=row),
            update_month=AsyncMock(),
            review_view=lambda: "buttons",
        )
        old = SimpleNamespace(edit=AsyncMock())
        channel = SimpleNamespace(
            get_partial_message=lambda _: old,
            send=AsyncMock(return_value=SimpleNamespace(id=8)),
        )
        with patch.object(
            tbr_events, "resolve_updates_channel", AsyncMock(return_value=channel)
        ), patch.object(
            tbr_events, "_stored_rows", AsyncMock(return_value=self._rows(20))
        ):
            guild = SimpleNamespace(id=1)
            asyncio.run(tbr_events.post_review(guild, service, "2026-12"))
            self.assertIsNone(old.edit.await_args.kwargs["view"])
            self.assertEqual(channel.send.await_args.kwargs["view"], "buttons")
            service.update_month.assert_awaited_with(
                "2026-12", review_message_ids=[7, 8]
            )
            asyncio.run(
                tbr_events.post_review(guild, service, "2026-12", publisher="@a")
            )
            self.assertNotIn("view", channel.send.await_args.kwargs)

    def test_counts_must_fit_the_list(self) -> None:
        self.assertEqual(
            tbr_commands.parse_counts(" 2", "1", "4"),
            tbr_service.Tally(books=4, read=2, dnf=1),
        )
        for values in (("3", "2", "4"), ("-1", "0", "4"), ("a", "0", "4")):
            self.assertIsNone(tbr_commands.parse_counts(*values))

    def test_the_correction_forms_build(self) -> None:
        async def build():
            current = tbr_service.Tally(books=4, read=2, dnf=1)
            modal = tbr_commands.TbrCountsModal("2026-12", 1, current)
            picker = tbr_commands.TbrMemberPicker("2026-12", "adjust")
            return modal.to_dict(), picker.to_components()

        modal, picker = asyncio.run(build())
        self.assertEqual(
            [row["label"] for row in modal["components"]],
            ["Books read", "Books not finished (DNF)", "Books on the list"],
        )
        self.assertEqual(len(picker), 1)

    def test_the_buttons_survive_restarts(self) -> None:
        async def build():
            return tbr_commands.TbrReviewView()

        self.assertTrue(asyncio.run(build()).is_persistent())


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


class ListPinTests(unittest.TestCase):
    def test_a_tracked_list_is_pinned(self) -> None:
        service = tbr_service.TbrService(guild_id=1)
        service.entry = AsyncMock(return_value=None)
        message = SimpleNamespace(
            id=1, channel=None, add_reaction=AsyncMock(), pin=AsyncMock()
        )
        asyncio.run(tbr_events._mark_tracked(service, "2026-12", 1, message))
        message.pin.assert_awaited_once()

    def test_dropping_a_list_unpins_it_even_in_an_archived_thread(self) -> None:
        service = tbr_service.TbrService(guild_id=1)
        message = SimpleNamespace(unpin=AsyncMock(), remove_reaction=AsyncMock())
        thread = SimpleNamespace(
            archived=True, edit=AsyncMock(), get_partial_message=lambda _: message
        )
        entry = SimpleNamespace(thread_id=1, message_id=2, length_warned=False)
        with patch.object(tbr_events, "fetch_thread", AsyncMock(return_value=thread)):
            asyncio.run(
                tbr_events._unmark(SimpleNamespace(me=object()), service, entry)
            )
        thread.edit.assert_awaited_with(archived=False)
        message.unpin.assert_awaited_once()
        message.remove_reaction.assert_awaited_once()

    def test_missing_pins_are_restored_without_repinning(self) -> None:
        service = _FakeService([_entry(1), _entry(2)])
        service.unfinished_months = AsyncMock(return_value=[service.row])
        service.set_heading_tracked = AsyncMock()
        for entry in service.rows.values():
            entry.heading_tracked = None
        messages = {
            1: SimpleNamespace(content="## December", pinned=True, pin=AsyncMock()),
            2: SimpleNamespace(content="no heading", pinned=False, pin=AsyncMock()),
        }
        thread = SimpleNamespace(
            archived=False,
            fetch_message=AsyncMock(side_effect=lambda i: messages[i]),
        )
        with patch.object(tbr_events, "fetch_thread", AsyncMock(return_value=thread)):
            asyncio.run(tbr_events.check_tracked_lists(None, service))
        messages[1].pin.assert_not_awaited()
        messages[2].pin.assert_awaited_once()
        # Older rows are only held to the heading once seen with one.
        service.set_heading_tracked.assert_awaited_once_with(1)

    def _edit(self, content, heading_tracked):
        entry = _entry(1)
        entry.paid, entry.heading_tracked = False, heading_tracked
        entry.month, entry.message_id = "2026-12", 5
        service = _FakeService([entry])
        service.entries_for_message = AsyncMock(return_value=[entry])
        replace, unmark, length = AsyncMock(), AsyncMock(), AsyncMock()
        thread = SimpleNamespace(get_partial_message=lambda _: None)
        with patch.object(
            tbr_events, "fetch_thread", AsyncMock(return_value=thread)
        ), patch.object(tbr_events, "_replacement", replace), patch.object(
            tbr_events, "_unmark", unmark
        ), patch.object(tbr_events, "_check_length", length), patch.object(
            tbr_events, "refresh_roster", AsyncMock()
        ):
            asyncio.run(tbr_events.handle_edited_message(None, service, 5, content))
        return service, unmark, length

    def test_an_edit_that_removes_the_heading_unpins_the_list(self) -> None:
        service, unmark, length = self._edit("# my books", True)
        unmark.assert_awaited_once()
        length.assert_not_awaited()
        self.assertEqual(service.lapsed, {5})

    def test_other_edits_and_forced_lists_stay_tracked(self) -> None:
        for content, tracked in (("## December\nmore", True), ("books", False)):
            service, unmark, length = self._edit(content, tracked)
            unmark.assert_not_awaited()
            length.assert_awaited_once()


class TrackingEmojiTests(unittest.TestCase):
    def test_moves_the_reaction_on_unfinished_lists(self) -> None:
        service = _FakeService([_entry(1)])
        old = service.tracking_emoji
        service.unfinished_months = AsyncMock(return_value=[service.row])

        async def remember(emoji):
            service.custom_tracking_emoji = emoji

        service.set_tracking_emoji = remember
        message = SimpleNamespace(add_reaction=AsyncMock(), remove_reaction=AsyncMock())
        thread = SimpleNamespace(
            archived=True, edit=AsyncMock(), get_partial_message=lambda _: message
        )
        guild = SimpleNamespace(me=object())
        with patch.object(tbr_events, "fetch_thread", AsyncMock(return_value=thread)):
            failed = asyncio.run(
                tbr_events.change_tracking_emoji(guild, service, "X")
            )
        self.assertEqual(failed, 0)
        self.assertEqual(service.tracking_emoji, "X")
        thread.edit.assert_awaited_once_with(archived=False)
        message.add_reaction.assert_awaited_once_with("X")
        message.remove_reaction.assert_awaited_once_with(old, guild.me)
        self.assertIn("X", tbr_events.welcome_text(service))


class LegendTests(unittest.TestCase):
    post = "## March\nKey: V = read\nX = dnf\n- Dune V"

    @staticmethod
    def _reply(*pairs) -> str:
        return json.dumps(
            {"legend": [{"symbol": s, "status": status} for s, status in pairs]}
        )

    def test_keeps_pairs_the_post_explains_and_their_lines(self) -> None:
        legend = tbr_reader.parse_legend(
            self._reply(("V", "Read"), ("X", "dnf"), ("?", "tbr")), self.post
        )
        self.assertEqual([pair["symbol"] for pair in legend.pairs], ["V", "X"])
        self.assertEqual(legend.lines, ["Key: V = read", "X = dnf"])

    def test_accepts_symbol_to_meaning_replies(self) -> None:
        post = ":a: Not Started\n:b: Currently Reading\n:c: Finished\n:d: DNF"
        meanings = ("Not Started", "Currently Reading", "Finished", "DNF")
        reply = json.dumps(
            {"legend": [{s: m} for s, m in zip((":a:", ":b:", ":c:", ":d:"), meanings)]}
        )
        self.assertEqual(
            [p["status"] for p in tbr_reader.parse_legend(reply, post).pairs],
            ["tbr", "reading", "read", "dnf"],
        )

    def test_one_line_legends_keep_each_entry_apart(self) -> None:
        post = "legend: V read | X dnf | o in progress"
        legend = tbr_reader.parse_legend(
            self._reply(("V", "read"), ("X", "read"), ("X", "dnf"), ("o", "reading")),
            post,
        )
        self.assertEqual(
            [(p["symbol"], p["status"]) for p in legend.pairs],
            [("V", "read"), ("X", "dnf"), ("o", "reading")],
        )

    def test_a_title_is_not_a_legend(self) -> None:
        legend = tbr_reader.parse_legend(
            self._reply(("*", "reading"), ("~", "reading")), "* ~ December Reading ~ *"
        )
        self.assertEqual(legend.pairs, [])

    def test_invented_legends_are_dropped(self) -> None:
        post = (
            ":snow: December TBR\n- Dune \u2705\n- Emma \u2705\n"
            "**DNFs**\n:y_green: Not Started"
        )
        for pairs in (
            [("\u2705", "read"), ("-", "dnf")],
            [(":snow:", "tbr"), ("DNFs", "dnf")],
            [(":y_green:", "reading"), (":snow:", "tbr")],
        ):
            legend = tbr_reader.parse_legend(self._reply(*pairs), post)
            self.assertEqual(legend, tbr_reader.Legend([], []), pairs)

    def test_decorative_lines_are_hidden_from_the_model(self) -> None:
        content = "<a:spin:1> <:flower:2>\n\n-\n- 1984 <:ok:3>"
        self.assertEqual(tbr_reader.model_view(content), "\n- 1984 :ok:")

    def test_only_changed_legend_lines_call_for_a_new_reading(self) -> None:
        lines = ["Key: V = read", "X = dnf"]
        self.assertTrue(tbr_service.legend_intact(lines, self.post + " V"))
        self.assertFalse(
            tbr_service.legend_intact(lines, self.post.replace("dnf", "read"))
        )
        self.assertFalse(tbr_service.legend_intact([], self.post))

    def test_emoji_ids_are_hidden_from_the_model(self) -> None:
        chat = SimpleNamespace(complete_json=AsyncMock(return_value='{"books": []}'))
        reader = tbr_reader.TbrReader(chat, SimpleNamespace(chat_enabled=True))
        asyncio.run(
            reader.read(
                "<:check_green:146> Dune <a:spin:99>",
                [{"symbol": "<:tbr:5>", "status": "tbr"}],
            )
        )
        prompt, content = chat.complete_json.await_args.args
        self.assertEqual(content, ":check_green: Dune :spin:")
        self.assertIn(":tbr: = tbr", prompt)
        self.assertTrue(
            tbr_service.legend_intact([":ok: = read"], "<:ok:12> = read")
        )

    def test_hints_reach_the_model(self) -> None:
        chat = SimpleNamespace(complete_json=AsyncMock(return_value='{"books": []}'))
        reader = tbr_reader.TbrReader(chat, SimpleNamespace(chat_enabled=True))
        asyncio.run(reader.read("list", [{"symbol": "V", "status": "read"}]))
        self.assertIn("V = read", chat.complete_json.await_args.args[0])
        asyncio.run(reader.read("list"))
        self.assertNotIn("Older notes", chat.complete_json.await_args.args[0])

    def _hints(self, saved, *, answer=None):
        pairs = [{"symbol": "V", "status": "read"}]
        service = SimpleNamespace(
            legend=AsyncMock(return_value=saved),
            save_legend=AsyncMock(),
            keep_legend=AsyncMock(),
        )
        reader = SimpleNamespace(
            read_legend=AsyncMock(
                side_effect=answer,
                return_value=tbr_reader.Legend(pairs, []),
            )
        )
        thread = SimpleNamespace(
            id=7,
            fetch_message=AsyncMock(return_value=SimpleNamespace(content=self.post)),
        )
        hints = asyncio.run(tbr_events._legend_hints(thread, service, reader, 1))
        return hints, thread, service

    def test_a_fresh_legend_needs_neither_discord_nor_the_model(self) -> None:
        saved = SimpleNamespace(stale=False, thread_id=7, pairs=[{"symbol": "o"}])
        hints, thread, service = self._hints(saved)
        self.assertEqual(hints, ({"symbol": "o"},))
        thread.fetch_message.assert_not_awaited()
        service.save_legend.assert_not_awaited()

    def test_a_missing_or_stale_legend_is_read_and_saved(self) -> None:
        for saved in (None, SimpleNamespace(stale=True, thread_id=7, pairs=[])):
            hints, thread, service = self._hints(saved)
            self.assertEqual(hints[0]["symbol"], "V")
            thread.fetch_message.assert_awaited_once_with(7)
            service.save_legend.assert_awaited_once()

    def test_a_garbled_answer_keeps_the_old_hints(self) -> None:
        saved = SimpleNamespace(stale=True, thread_id=7, pairs=[{"symbol": "o"}])
        error = tbr_reader.TbrReadError("tbr.errors.unreadable_reply")
        hints, _, service = self._hints(saved, answer=error)
        self.assertEqual(hints, ({"symbol": "o"},))
        service.save_legend.assert_not_awaited()


class RosterUpkeepTests(unittest.TestCase):
    def test_the_hourly_run_redraws_unfinished_lists(self) -> None:
        row = SimpleNamespace(
            month="2026-12", state="review", review_message_ids=[1]
        )
        service = SimpleNamespace(unfinished_months=AsyncMock(return_value=[row]))
        with patch.object(tbr_events, "update_roster", AsyncMock()) as redraw:
            asyncio.run(tbr_events.run_due(None, service, None))
        redraw.assert_awaited_once_with(None, service, "2026-12")


class NewRosterTests(unittest.TestCase):
    def _post(self, now: datetime, *unfinished: str):
        message = SimpleNamespace(id=5, pin=AsyncMock())
        thread = SimpleNamespace(send=AsyncMock(return_value=message))
        row = SimpleNamespace(
            state="open", roster_message_id=None, emoji=None, emoji2=None
        )
        service = SimpleNamespace(
            client=MasterpostEmbedTests.client,
            month=AsyncMock(return_value=row),
            entries=AsyncMock(
                return_value=[SimpleNamespace(user_id=1, thread_id=2, message_id=3)]
            ),
            unfinished_months=AsyncMock(
                return_value=[SimpleNamespace(month=m) for m in unfinished]
            ),
            update_month=AsyncMock(),
        )
        with patch.object(
            tbr_events, "_open_masterpost", AsyncMock(return_value=thread)
        ), patch.object(tbr_events, "utcnow", lambda: now):
            asyncio.run(
                tbr_events.refresh_roster(SimpleNamespace(id=1), service, "2027-01")
            )
        return thread.send.await_count

    def test_waits_for_the_month_to_start_and_earlier_ones_to_close(self) -> None:
        start = tbr_service.clock.start_of(date(2027, 1, 1))
        before = start - timedelta(minutes=1)
        self.assertEqual(self._post(before, "2027-01"), 0)
        self.assertEqual(self._post(start, "2026-12", "2027-01"), 0)
        self.assertEqual(self._post(start, "2027-01", "2027-02"), 1)


class RewardTests(unittest.TestCase):
    def test_everyone_gets_the_participation_xp_on_top(self) -> None:
        self.assertEqual(tbr_service.reward(tbr_service.tally_books([]), 500), 1000)
        half = tbr_service.tally_books(books("read", "tbr"))
        self.assertEqual(tbr_service.reward(half, 500), 1250)


class EmojiCommandTests(unittest.TestCase):
    def _set(self, kind: str, emoji: str, emoji2: str | None = None):
        interaction = SimpleNamespace(
            response=SimpleNamespace(defer=AsyncMock())
        )
        with patch.object(
            tbr_commands, "require_admin", AsyncMock(return_value=True)
        ), patch.object(
            tbr_commands, "_set_tracking_mark", AsyncMock()
        ) as mark, patch.object(
            tbr_commands, "_set_participants_emoji", AsyncMock()
        ) as titles:
            asyncio.run(
                tbr_commands.set_emoji.callback(interaction, kind, emoji, emoji2)
            )
        return interaction, mark, titles

    def test_the_kind_picks_what_changes(self) -> None:
        interaction, mark, titles = self._set("tracking", "X", "Y")
        mark.assert_awaited_once_with(interaction, "X")
        titles.assert_not_awaited()
        interaction, mark, titles = self._set("participants", "none", "Y")
        titles.assert_awaited_once_with(interaction, None, "Y", None)
        mark.assert_not_awaited()


class MasterpostEmbedTests(unittest.TestCase):
    client = SimpleNamespace(default_embed_color=None, transparent_embed_image=None)

    def test_participant_list(self) -> None:
        entry = SimpleNamespace(user_id=5, thread_id=6, message_id=7)
        [embed] = tbr_events.roster_embeds(self.client, 1, "2026-12", [entry], "X")
        self.assertEqual(
            embed.description,
            "## X December 2026 participants X\n"
            "- **<@5> \u2014** [current planning](https://discord.com/channels/1/6/7)",
        )
        [embed] = tbr_events.roster_embeds(self.client, 1, "2026-12", [], "X", "Y")
        self.assertTrue(
            embed.description.startswith("## X December 2026 participants Y")
        )

    def test_results_use_the_emoji_and_maximum_xp(self) -> None:
        full = tbr_service.tally_books(books("read"))
        [embed] = tbr_events.leaderboard_embeds(
            self.client, "2026-12", [standing(5, full, 800)], max_xp=800, emoji="X"
        )
        self.assertTrue(
            embed.description.startswith("## X December 2026 Leaderboard X")
        )
        self.assertIn("max `800` XP", embed.description)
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
                "planning",
                "view",
                "dryrun",
            },
        )


if __name__ == "__main__":
    unittest.main()
