"""Unit tests for the monthly TBR.

No network, database or Discord connection is required.
"""

from __future__ import annotations

import asyncio
import json
import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from bot.commands import tbr as tbr_commands
from bot.services import tbr as tbr_service
from bot.services import tbr_events, tbr_reader
from bot.services.chat import ChatService, ChatUnavailableError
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
    def test_opens_seven_days_before_the_first(self) -> None:
        content = "## March TBR"
        self.assertIsNone(
            tbr_service.list_month(content, datetime(2027, 2, 22, 5, 59), 7)
        )
        self.assertEqual(
            tbr_service.list_month(content, datetime(2027, 2, 22, 6), 7), "2027-03"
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
        tally = tbr_service.tally_books(books("read", "partial", "tbr", "reading"))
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


BELLA = (
    "<:TBR_purple:3>  To be Read\n<:BookMagicWhirl:4>  Finished \n"
    "<:zzmilkbook:2>  Currently Reading\n<:mPingu:6>  DNF\n\n"
    "# <a:xmas:1> Bella's December TBR <a:xmas:1>\n\n"
    "<:zzmilkbook:2> A Court of Splintered Harmony\n"
    "<:TBR_purple:3> A Pack of Cozy\n"
    "<:BookMagicWhirl:4> Better Not Pout\n"
    "<:zzmilkbook:2>Long Live Evil\n"
    "<:BookMagicWhirl:4>  Hockey Boy\n"
    "<:mPingu:6> Beauty\n"
    "<:TBR_purple:3> Zero Pucks Given\n"
    "-# I'll stop now <:mCackle:5>"
)


def _reader(reply=None, *, chat_enabled=True):
    chat = SimpleNamespace(
        complete_json=AsyncMock(
            return_value=reply if isinstance(reply, str) else json.dumps(reply or {"markers": {}})
        )
    )
    return tbr_reader.TbrReader(chat, SimpleNamespace(chat_enabled=chat_enabled)), chat


def _statuses(content, hints=(), reply=None):
    reader, _ = _reader(reply)
    return [(b.title, b.status) for b in asyncio.run(reader.read(content, hints))]


class StatusWordsTests(unittest.TestCase):
    def test_wording_becomes_a_status(self) -> None:
        for wording, status in (
            ("FINISHED", "read"),
            ("Read & Favorited", "read"),
            ("`DNF`", "partial"),
            ("did not finish", "partial"),
            ("Currently Reading", "reading"),
            ("in progress", "reading"),
            ("To be Read", "tbr"),
            ("Not started", "tbr"),
            ("Paused", "tbr"),
        ):
            self.assertEqual(tbr_reader.status_of(wording), status, wording)

    def test_longer_phrases_win_over_the_words_inside_them(self) -> None:
        self.assertEqual(tbr_reader.status_of("to be read"), "tbr")
        self.assertEqual(tbr_reader.status_of("not started"), "tbr")

    def test_unknown_or_conflicting_wording_is_not_a_status(self) -> None:
        for wording in ("Audiobook", "read and dnf", "Dune Messiah", ""):
            self.assertIsNone(tbr_reader.status_of(wording), wording)


class ReaderTests(unittest.TestCase):
    def test_a_legend_in_the_post_gives_every_line_its_status(self) -> None:
        self.assertEqual(
            _statuses(BELLA),
            [
                ("A Court of Splintered Harmony", "reading"),
                ("A Pack of Cozy", "tbr"),
                ("Better Not Pout", "read"),
                ("Long Live Evil", "reading"),
                ("Hockey Boy", "read"),
                ("Beauty", "partial"),
                ("Zero Pucks Given", "tbr"),
            ],
        )

    def test_plain_text_legends_in_every_layout(self) -> None:
        content = (
            "### Legend\n\U0001f33b  \u2014  `TBR`\n\U0001f41d  \u2014  `FINISHED`\n"
            "\U0001f34b  \u2014  `DNF`\n:b: - Currently Reading\n"
            "\U0001f33b **Dune** by Frank Herbert\n\U0001f41d **Emma** by Jane Austen\n"
            "\U0001f34b Ulysses\n:b:Hobbit"
        )
        self.assertEqual(
            _statuses(content),
            [
                ("Dune** by Frank Herbert".replace("**", ""), "tbr"),
                ("Emma by Jane Austen", "read"),
                ("Ulysses", "partial"),
                ("Hobbit", "reading"),
            ],
        )

    def test_a_one_line_legend_keeps_each_entry_apart(self) -> None:
        content = (
            "\U0001f41d finished | \U0001f34b DNF | \U0001f33b in progress\n"
            "\U0001f41d Dune\n\U0001f34b Emma\n\U0001f33b Oz"
        )
        self.assertEqual(
            _statuses(content),
            [("Dune", "read"), ("Emma", "partial"), ("Oz", "reading")],
        )

    def test_letters_are_not_symbols(self) -> None:
        content = "V = read | X = dnf\nDune V\nEmma X"
        self.assertEqual(
            [status for _, status in _statuses(content)], ["tbr", "tbr", "tbr"]
        )

    def test_a_heading_gives_its_section_a_status(self) -> None:
        content = (
            ":hohoho: **Holiday Picks** :hohoho:\n- Silent Night\n- Snowed Inn\n"
            ":check_red: **Done** :check_red:\n- Zero Judgment  3:star:\n- Muneca"
        )
        self.assertEqual(
            _statuses(content),
            [
                ("Silent Night", "tbr"),
                ("Snowed Inn", "tbr"),
                ("Zero Judgment  3", "read"),
                ("Muneca", "read"),
            ],
        )

    def test_a_marker_beats_the_heading_it_sits_under(self) -> None:
        content = ":x: - DNF\n:y: - Finished\n## Finished\n:x: Dune\n:z: Emma"
        self.assertEqual(_statuses(content), [("Dune", "partial"), ("Emma", "read")])

    def test_tags_are_markers_too(self) -> None:
        content = "## books\nfirst book `IN PROGRESS`\nsecond book `TBR`"
        self.assertEqual(
            _statuses(content),
            [("first book", "reading"), ("second book", "tbr")],
        )

    def test_unexplained_markers_never_make_a_book_read(self) -> None:
        content = (
            "## December's Plan\n- The Silmarillion\n- A Christmas Carol\n"
            "- Nonfiction <a:aMushroomGiggle:1>"
        )
        self.assertEqual({s for _, s in _statuses(content)}, {"tbr"})

    def test_legend_goals_and_chatter_are_not_books(self) -> None:
        content = (
            "<:a:1> Not started\n<:b:2> Finished\n---\n"
            "<:a:1> **Dune** by Frank Herbert\n<:b:2> **Emma** by Jane Austen\n"
            "Monthly Goal: 1/10\n- Yearly: 187/100 books\n"
            "This finishes off bingo and I read more than this in a month.\n"
            "https://example.com/gif"
        )
        self.assertEqual(
            _statuses(content),
            [("Dune by Frank Herbert", "tbr"), ("Emma by Jane Austen", "read")],
        )

    def test_long_titles_are_still_books(self) -> None:
        title = "Beyond the Wand: The Magic & Mayhem of Growing Up a Wizard - Tom Felton"
        self.assertEqual(_statuses(f"> - {title}"), [(title, "tbr")])

    def test_a_struck_line_with_no_other_clue_is_a_dnf(self) -> None:
        content = ":a: - Currently Reading\n:b: - Finished\n- ~~Emma~~\n:a: Oz"
        self.assertEqual(_statuses(content), [("Emma", "partial"), ("Oz", "reading")])

    def test_other_clues_beat_strike_through(self) -> None:
        content = (
            ":a: - Currently Reading\n:b: - Finished\n"
            ":b: ~~Emma~~\n:a: ~~Dune~~\n- ~~Ulysses~~ \u2b50\n"
            "## Done\n~~Hobbit~~"
        )
        self.assertEqual(
            _statuses(content),
            [
                ("Emma", "read"),
                ("Dune", "reading"),
                ("Ulysses", "read"),
                ("Hobbit", "read"),
            ],
        )

    def test_a_partly_struck_line_is_not_a_dnf(self) -> None:
        content = (
            ":a: - Currently Reading\n:b: - Finished\n"
            ":a: Dune by ||~~Frank~~||\n:b: ~~Emma~~ by Jane\n:a: Oz"
        )
        self.assertEqual(
            [status for _, status in _statuses(content)],
            ["reading", "read", "reading"],
        )

    def test_paused_books_count_as_not_started(self) -> None:
        self.assertEqual(
            _statuses(":a: Paused\n:b: Finished\n:a: Dune"), [("Dune", "tbr")]
        )

    def test_a_saved_legend_fills_in_what_the_list_does_not_explain(self) -> None:
        hints = [{"symbol": ":BookMagicWhirl:", "status": "read"}]
        content = BELLA.split("# <a:xmas")[1]
        self.assertEqual(
            _statuses("# <a:xmas" + content, hints)[2], ("Better Not Pout", "read")
        )

    def test_the_lists_own_legend_beats_the_saved_one(self) -> None:
        hints = [{"symbol": ":BookMagicWhirl:", "status": "partial"}]
        self.assertEqual(_statuses(BELLA, hints)[2], ("Better Not Pout", "read"))

    def test_an_empty_post_has_no_books(self) -> None:
        self.assertEqual(_statuses("  "), [])


class FaceValueTests(unittest.TestCase):
    def test_names_and_check_marks_mean_what_they_say(self) -> None:
        for marker, status in (
            (":read:", "read"),
            (":done:", "read"),
            (":Finished:", "read"),
            (":to_read:", "tbr"),
            (":currently_reading:", "reading"),
            (":dnf:", "partial"),
            (":DNF2:", "partial"),
            (":check:", "read"),
            ("\u2705", "read"),
            ("\u2714", "read"),
        ):
            self.assertEqual(tbr_reader.face_value(marker), status, marker)

    def test_other_names_say_nothing(self) -> None:
        for marker in (":giggle:", ":BunnyReading:", ":xmas_present:", ":x1:", "\u2b50"):
            self.assertIsNone(tbr_reader.face_value(marker), marker)

    def test_they_count_without_a_legend_and_without_the_model(self) -> None:
        reader, chat = _reader()
        content = ":read: Dune\n:read: Emma\n\u2705 Oz\n:dnf: Hobbit\n:tbr: Ulysses"
        books = asyncio.run(reader.read(content))
        self.assertEqual(
            [b.status for b in books], ["read", "read", "read", "partial", "tbr"]
        )
        chat.complete_json.assert_not_called()

    def test_a_legend_overrides_a_name(self) -> None:
        content = ":read: - Currently Reading\n:dnf: - Finished\n:read: Dune\n:dnf: Oz"
        self.assertEqual(
            _statuses(content), [("Dune", "reading"), ("Oz", "read")]
        )


class ChatterTests(unittest.TestCase):
    ORIOLE = (
        "Favorite genres: sci-fi, low fantasy, whatever else I found on the wall\n\n"
        "I might have to get Nitro again. It has been a month.\n\n"
        "\U0001f4da TBR\n<:r:1> read\n\n"
        "December TBR\n<:r:1> Hollywood, Ending\n<:r:1> Friends with Secrets\n"
        "\U0001f4da  The Boxcar Librarian\n\n"
        "This finishes off bingo and I read more than this in a month.\n\n"
        "https://example.com/gif"
    )

    def test_remarks_and_captions_around_the_list_are_not_books(self) -> None:
        self.assertEqual(
            _statuses(self.ORIOLE),
            [
                ("Hollywood, Ending", "read"),
                ("Friends with Secrets", "read"),
                ("The Boxcar Librarian", "tbr"),
            ],
        )

    def test_a_note_among_marked_lines_is_not_a_book(self) -> None:
        content = (
            "__Paused Reads__\n*In Progress reads <:a:1> that may make an appearance*\n"
            "<:h:2> Rooftoppers\n<:h:2> Dune Messiah"
        )
        self.assertEqual(
            [title for title, _ in _statuses(content)], ["Rooftoppers", "Dune Messiah"]
        )

    def test_unmarked_lists_keep_every_line(self) -> None:
        content = "## books\nDune\nEmma\n\n## essays\nOz\nHobbit"
        self.assertEqual(
            [title for title, _ in _statuses(content)], ["Dune", "Emma", "Oz", "Hobbit"]
        )

    def test_without_any_list_every_paragraph_is_a_book(self) -> None:
        self.assertEqual(
            [title for title, _ in _statuses("Dune\n\nEmma\n\nOz")],
            ["Dune", "Emma", "Oz"],
        )

    def test_a_single_line_under_a_heading_is_a_list(self) -> None:
        content = "## Done\nDune\nEmma\n## Next\nOz"
        self.assertEqual(
            [title for title, _ in _statuses(content)], ["Dune", "Emma", "Oz"]
        )

    def test_ratings_on_some_lines_do_not_hide_the_others(self) -> None:
        content = "Dune \u2b50\u2b50\nEmma\nOz"
        self.assertEqual(
            [title for title, _ in _statuses(content)], ["Dune", "Emma", "Oz"]
        )

    def test_chatter_markers_do_not_call_the_model(self) -> None:
        reader, chat = _reader()
        content = "<:a:1> - Finished\n<:a:1> Dune\n<:a:1> Emma\nA remark <:giggle:2>\n"
        asyncio.run(reader.read(content))
        chat.complete_json.assert_not_called()


class ProgressWordingTests(unittest.TestCase):
    def test_made_progress_is_a_partial_read(self) -> None:
        for wording in ("Made Progress", "made some progress", "Progressed", "progress made"):
            self.assertEqual(tbr_reader.status_of(wording), "partial", wording)

    def test_in_progress_and_progressing_are_not_partial(self) -> None:
        self.assertEqual(tbr_reader.status_of("In Progress"), "reading")
        self.assertIsNone(tbr_reader.status_of("progressing"))

    def test_a_legend_can_use_progress_and_dnf_together(self) -> None:
        content = ":a: - Made progress\n:b: - DNF\n:a: Dune\n:b: Emma\n:a: Oz"
        self.assertEqual(
            [status for _, status in _statuses(content)],
            ["partial", "partial", "partial"],
        )


class SharedLabelTests(unittest.TestCase):
    def test_two_symbols_can_share_a_label(self) -> None:
        for line in (
            "\U0001f4d6 / \U0001f3a7 Currently Reading/Listening",
            "\U0001f4d6/\U0001f3a7 In Progress",
            "- <:a:1> / <:b:2> - Listening",
        ):
            pairs, lines, _ = tbr_reader.legend_entries(line)
            self.assertEqual(list(pairs.values()), ["reading", "reading"], line)
            self.assertEqual(len(lines), 1)

    def test_bracketed_notes_on_legend_lines_are_ignored(self) -> None:
        content = (
            ":a:  TBR (books I am in the mood, for)\n:b: Finished [yay]\n"
            ":b: Dune (41%)"
        )
        self.assertEqual(
            tbr_reader.legend_entries(content)[0], {":a:": "tbr", ":b:": "read"}
        )
        self.assertEqual(_statuses(content), [("Dune (41%)", "read")])

    def test_brackets_holding_the_label_or_symbol_still_count(self) -> None:
        for line in (":a: (Currently Reading)", "Currently Reading (:a:)"):
            self.assertEqual(
                tbr_reader.legend_entries(line)[0], {":a:": "reading"}, line
            )

    def test_clashing_wording_is_not_a_label(self) -> None:
        for line in ("\u274c / \u2705 TBR/DNF", ":a: / :b: Finished/Listening"):
            self.assertEqual(tbr_reader.legend_entries(line)[0], {}, line)

    def test_a_one_line_legend_still_splits_on_slashes(self) -> None:
        for line in (":a: Read / :b: DNF", "Read :a: / :b: DNF"):
            self.assertEqual(
                tbr_reader.legend_entries(line)[0],
                {":a:": "read", ":b:": "partial"},
                line,
            )

    def test_progress_made_beats_the_listening_emoji(self) -> None:
        content = (
            "\U0001f4d6 / \U0001f3a7 Reading/Listening\n\u2705 Made Progress\n"
            "\U0001f3a7 Dune \u2705\n\U0001f3a7 Emma"
        )
        self.assertEqual(
            _statuses(content), [("Dune", "partial"), ("Emma", "reading")]
        )


class SectionAndRatingTests(unittest.TestCase):
    def test_a_rated_book_has_been_read(self) -> None:
        content = "\u2b50 Dune\nEmma \u2b50\u2b50\nOz <:star_full:1>\nHobbit"
        self.assertEqual(
            [status for _, status in _statuses(content)],
            ["tbr", "read", "read", "tbr"],
        )

    def test_a_rating_never_overrides_reading_or_dnf(self) -> None:
        content = (
            ":a: - Currently Reading\n:b: - DNF\n"
            ":a: Dune \u2b50\u2b50\n:b: Emma \u2b50"
        )
        self.assertEqual(
            [status for _, status in _statuses(content)], ["reading", "partial"]
        )

    def test_stars_are_never_put_to_the_model(self) -> None:
        reader, chat = _reader()
        asyncio.run(reader.read(":a: Dune <:sGoldStar:1> \u2b50\n:a: Emma"))
        digest = chat.complete_json.await_args.args[1]
        self.assertIn("MARKER :a:", digest)
        self.assertNotIn("MARKER :sGoldStar:", digest)
        self.assertNotIn("MARKER \u2b50", digest)

    def test_status_labels_and_reads_headings_open_sections(self) -> None:
        content = (
            "Want to read:\n- Dune\n- Emma\nStarted:\n- Oz\n\n"
            "__Current Reads__\n:a: Hobbit\n:a: Ulysses"
        )
        self.assertEqual(
            _statuses(content),
            [
                ("Dune", "tbr"),
                ("Emma", "tbr"),
                ("Oz", "reading"),
                ("Hobbit", "reading"),
                ("Ulysses", "reading"),
            ],
        )

    def test_a_legend_line_over_plain_titles_is_a_section(self) -> None:
        content = (
            "\U0001f4d7 Reading\nDune\nEmma\n\n\U0001f4d8 Finished\n\n"
            "\U0001f4d9 Paused\nOz"
        )
        self.assertEqual(
            _statuses(content),
            [("Dune", "reading"), ("Emma", "reading"), ("Oz", "tbr")],
        )

    def test_a_legend_followed_by_marked_books_is_not_a_section(self) -> None:
        content = ":a: - DNF\n:b: - Finished\n---\nDune\nEmma"
        self.assertEqual(
            [status for _, status in _statuses(content)], ["tbr", "tbr"]
        )

    def test_a_decorated_bold_title_is_not_a_book(self) -> None:
        content = "\u2744\ufe0f __**December Reading**__ \u2744\ufe0f\n\n**TBR**\nDune\nEmma"
        self.assertEqual(
            [title for title, _ in _statuses(content)], ["Dune", "Emma"]
        )

    def test_a_check_mark_beats_a_tbr_guess_on_another_symbol(self) -> None:
        reply = {"markers": {"\U0001f9d9": "tbr"}}
        self.assertEqual(
            _statuses("\U0001f9d9 Dune \u2705\n\U0001f9d9 Emma", reply=reply),
            [("Dune", "read"), ("Emma", "tbr")],
        )

    def test_a_guess_never_beats_the_heading_it_sits_under(self) -> None:
        reply = {"markers": {":sparkle:": "reading"}}
        content = "Want to read:\n- Dune :sparkle:\n- Emma\n\nStarted:\n- Oz :sparkle:"
        self.assertEqual(
            [status for _, status in _statuses(content, reply=reply)],
            ["tbr", "tbr", "reading"],
        )

    def test_a_guess_applies_where_nothing_else_speaks(self) -> None:
        reply = {"markers": {":sparkle:": "reading"}}
        self.assertEqual(
            _statuses(":sparkle: Dune\n:sparkle: Emma", reply=reply),
            [("Dune", "reading"), ("Emma", "reading")],
        )


class ModelFallbackTests(unittest.TestCase):
    NO_LEGEND = "# December\n<:done:1> Dune\n<:giggle:2> Emma\n<:done:1> Oz"

    def test_the_model_decodes_markers_the_wording_could_not_explain(self) -> None:
        reply = {"markers": {":done:": "read", ":giggle:": "none"}}
        self.assertEqual(
            _statuses(self.NO_LEGEND, reply=reply),
            [("Dune", "read"), ("Emma", "tbr"), ("Oz", "read")],
        )

    def test_the_model_sees_only_the_unexplained_markers(self) -> None:
        reader, chat = _reader()
        content = "<:a:1> - Finished\n<:a:1> Dune\n<:b:2> Emma"
        asyncio.run(reader.read(content))
        digest = chat.complete_json.await_args.args[1]
        self.assertIn("MARKER :b:", digest)
        self.assertNotIn("MARKER :a:", digest)
        self.assertNotIn("<:", digest)

    def test_a_list_the_wording_explains_never_calls_the_model(self) -> None:
        reader, chat = _reader()
        asyncio.run(reader.read(BELLA))
        asyncio.run(reader.read("## Done\nDune\nEmma `TBR`"))
        chat.complete_json.assert_not_called()

    def test_the_lists_own_legend_beats_the_model(self) -> None:
        reply = {"markers": {":a:": "partial"}}
        self.assertEqual(
            _statuses(":a: - Finished\n:a: Dune", reply=reply), [("Dune", "read")]
        )

    def test_a_tag_after_a_symbol_is_its_description_not_a_marker(self) -> None:
        reader, chat = _reader()
        asyncio.run(reader.read(":a: - `Devoured`\n:a: Dune"))
        digest = chat.complete_json.await_args.args[1]
        self.assertIn("MARKER :a:", digest)
        self.assertNotIn("MARKER `Devoured`", digest)

    def test_loosely_quoted_markers_and_paused_are_understood(self) -> None:
        reply = {"markers": {"done": {"status": "Read"}, "giggle": "paused"}}
        self.assertEqual(
            _statuses(self.NO_LEGEND, reply=reply),
            [("Dune", "read"), ("Emma", "tbr"), ("Oz", "read")],
        )

    def test_a_chatbot_that_is_off_fails_only_lists_that_need_it(self) -> None:
        reader, chat = _reader(chat_enabled=False)
        with self.assertRaises(tbr_reader.TbrReadError):
            asyncio.run(reader.read(self.NO_LEGEND))
        chat.complete_json.assert_not_called()
        self.assertTrue(asyncio.run(reader.read(BELLA)))

    def test_an_unreachable_model_fails_the_list(self) -> None:
        reader, chat = _reader()
        chat.complete_json.side_effect = ChatUnavailableError()
        with self.assertRaises(tbr_reader.TbrReadError) as caught:
            asyncio.run(reader.read(self.NO_LEGEND))
        self.assertEqual(caught.exception.key, "tbr.errors.model_unavailable")

    def test_garbage_replies_are_rejected(self) -> None:
        for reply in ("nope", "{}", '{"markers": []}', '{"markers": "x"}'):
            reader, _ = _reader(reply)
            with self.assertRaises(tbr_reader.TbrReadError):
                asyncio.run(reader.read(self.NO_LEGEND))

    def test_requests_get_a_longer_limit_a_repeat_penalty_and_no_thinking(self) -> None:
        chat = ChatService({"timeout_seconds": 60})
        chat._request_completion = AsyncMock(
            return_value={"choices": [{"message": {"content": '{"markers": {}}'}}]}
        )
        reader = tbr_reader.TbrReader(chat, SimpleNamespace(chat_enabled=True))
        asyncio.run(reader.read(self.NO_LEGEND))
        call = chat._request_completion.await_args
        payload = call.args[0]
        self.assertEqual(payload["reasoning_effort"], "none")
        self.assertEqual(payload["options"]["repeat_penalty"], tbr_reader.REPEAT_PENALTY)
        self.assertEqual(call.kwargs["timeout"], tbr_reader.READ_TIMEOUT_SECONDS)


class ReminderTests(unittest.TestCase):
    client = SimpleNamespace(default_embed_color=None, transparent_embed_image=None)

    def _messages(self, readings):
        return tbr_events.reminder_messages(
            self.client, 1, readings, when=datetime(2027, 1, 1, 6)
        )

    @staticmethod
    def _reading(user_id, **values):
        entry = SimpleNamespace(id=user_id, user_id=user_id, thread_id=2, message_id=3)
        return tbr_events.Reading(entry, **values)

    def test_pings_outside_and_progress_inside_the_embed(self) -> None:
        half = tbr_service.tally_books(books("read", "partial", "tbr", "read"))
        [message] = self._messages(
            [self._reading(1, tally=half), self._reading(2, error="down")]
        )
        self.assertEqual(message["content"], "<@1> <@2>")
        text = message["embed"].description
        self.assertIn("<t:1798783200:f>", text)
        self.assertIn("/channels/1/2/3", text)
        self.assertIn("(2/4 read, plus 1 partial)", text)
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
        entry.books, entry.read_books, entry.partial_books = (
            tally.books,
            tally.read,
            tally.partial,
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
        partial_books=None,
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
                tally = tbr_service.Tally(books=2, read=1, partial=0)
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
        tally = tbr_service.Tally(books=1, read=1, partial=0)
        self.assertFalse(
            asyncio.run(tbr_events.set_counts(None, service, "2026-12", 1, tally))
        )


class ReviewPostTests(unittest.TestCase):
    client = SimpleNamespace(default_embed_color=None, transparent_embed_image=None)

    def _rows(self, count):
        full = tbr_service.Tally(books=4, read=1, partial=1)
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
        self.assertIn("(1/4 read, plus 1 partial) -> `1375` XP", embeds[0].description)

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
            tbr_service.Tally(books=4, read=2, partial=1),
        )
        for values in (("3", "2", "4"), ("-1", "0", "4"), ("a", "0", "4")):
            self.assertIsNone(tbr_commands.parse_counts(*values))

    def test_the_correction_forms_build(self) -> None:
        async def build():
            current = tbr_service.Tally(books=4, read=2, partial=1)
            modal = tbr_commands.TbrCountsModal("2026-12", 1, current)
            picker = tbr_commands.TbrMemberPicker("2026-12", "adjust")
            return modal.to_dict(), picker.to_components()

        modal, picker = asyncio.run(build())
        self.assertEqual(
            [row["label"] for row in modal["components"]],
            ["Books read", "Partly read books (DNF, progress made)", "Books on the list"],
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

    LEGEND_POST = (
        "I like fantasy :a: \u2014 not a legend\n"
        "<:tbr:1>  To be Read\n<:done:2>  Finished\n<:dnf:3>  DNF\n"
        "My favourites: <:fav:4>\n<:audio:5>  Audiobook"
    )

    def test_keeps_the_symbols_the_post_explains_and_their_lines(self) -> None:
        legend = _reader()[0].read_legend(self.LEGEND_POST)
        self.assertEqual(
            [(p["symbol"], p["status"]) for p in legend],
            [(":tbr:", "tbr"), (":done:", "read"), (":dnf:", "partial")],
        )

    def test_one_status_is_not_a_legend(self) -> None:
        self.assertEqual(
            _reader()[0].read_legend("<:a:1> DNF\n<:b:2> Audiobook"),
            [],
        )

    def test_a_title_is_not_a_legend(self) -> None:
        self.assertEqual(
            _reader()[0].read_legend("* ~ December Reading ~ *"),
            [],
        )

    def test_a_post_without_a_legend_has_none(self) -> None:
        self.assertEqual(
            _reader()[0].read_legend("Just words"), []
        )

    def _hints(self, saved, content):
        service = SimpleNamespace(
            legend=AsyncMock(return_value=saved), save_legend=AsyncMock()
        )
        thread = SimpleNamespace(
            id=7,
            fetch_message=AsyncMock(return_value=SimpleNamespace(content=content)),
        )
        hints = asyncio.run(
            tbr_events._legend_hints(thread, service, _reader()[0], 1)
        )
        return hints, service

    def test_the_first_post_is_read_again_despite_a_saved_legend(self) -> None:
        saved = SimpleNamespace(pairs=[{"symbol": ":a:", "status": "read"}])
        hints, service = self._hints(saved, self.LEGEND_POST)
        self.assertEqual(
            [pair["symbol"] for pair in hints], [":tbr:", ":done:", ":dnf:"]
        )
        service.save_legend.assert_awaited_once()

    def test_the_saved_legend_covers_a_post_that_lost_it(self) -> None:
        saved = SimpleNamespace(pairs=[{"symbol": ":a:", "status": "dnf"}])
        hints, service = self._hints(saved, "Just words")
        self.assertEqual(hints, ({"symbol": ":a:", "status": "partial"},))
        service.save_legend.assert_not_awaited()


class ParticipantRoleTests(unittest.TestCase):
    def test_gives_the_role_to_participants_and_takes_it_from_the_rest(self):
        keeper = SimpleNamespace(id=1, roles=[], add_roles=AsyncMock())
        leaver = SimpleNamespace(id=2, remove_roles=AsyncMock())
        role = SimpleNamespace(id=9, members=[leaver])
        keeper.roles = []
        guild = SimpleNamespace(
            get_role=lambda role_id: role,
            get_member=lambda user_id: keeper if user_id == 1 else None,
        )
        service = SimpleNamespace(
            participant_role_id=9, participant_ids=AsyncMock(return_value={1, 3})
        )
        asyncio.run(tbr_events.sync_participant_role(guild, service))
        keeper.add_roles.assert_awaited_once()
        leaver.remove_roles.assert_awaited_once()

    def test_the_role_follows_joining_and_dropping_out(self):
        role = SimpleNamespace(id=9, members=[])
        member = SimpleNamespace(id=1, roles=[])

        async def add(*roles, reason=None):
            member.roles.append(role)
            role.members.append(member)

        async def remove(*roles, reason=None):
            member.roles.remove(role)
            role.members.remove(member)

        member.add_roles, member.remove_roles = add, remove
        guild = SimpleNamespace(
            get_role=lambda _: role, get_member=lambda _: member
        )
        participants: set[int] = set()
        service = SimpleNamespace(
            participant_role_id=9,
            participant_ids=AsyncMock(side_effect=lambda: set(participants)),
        )

        def sync():
            asyncio.run(tbr_events.sync_participant_role(guild, service))
            return role in member.roles

        self.assertFalse(sync())
        participants.add(1)
        self.assertTrue(sync())
        participants.clear()
        self.assertFalse(sync())

    def test_one_refused_member_does_not_block_the_rest(self):
        refused = discord.Forbidden(SimpleNamespace(status=403, reason=""), "no")
        first = SimpleNamespace(id=1, remove_roles=AsyncMock(side_effect=refused))
        second = SimpleNamespace(id=2, remove_roles=AsyncMock())
        role = SimpleNamespace(id=9, members=[first, second])
        service = SimpleNamespace(
            participant_role_id=9, participant_ids=AsyncMock(return_value=set())
        )
        with self.assertLogs("bh2", "WARNING"):
            asyncio.run(
                tbr_events.sync_participant_role(
                    SimpleNamespace(get_role=lambda _: role), service
                )
            )
        second.remove_roles.assert_awaited_once()

    def test_does_nothing_without_a_role(self):
        service = SimpleNamespace(participant_role_id=None)
        asyncio.run(tbr_events.sync_participant_role(None, service))

    def test_reminder_pings_the_role_instead_of_members(self):
        entry = SimpleNamespace(user_id=5, thread_id=2, message_id=3)
        messages = tbr_events.reminder_messages(
            MasterpostEmbedTests.client,
            1,
            [tbr_events.Reading(entry)],
            when=datetime(2026, 12, 31),
            role_id=9,
        )
        self.assertEqual(messages[0]["content"], "<@&9>")


class RosterUpkeepTests(unittest.TestCase):
    def test_the_hourly_run_redraws_unfinished_lists(self) -> None:
        row = SimpleNamespace(
            month="2026-12", state="review", review_message_ids=[1]
        )
        service = SimpleNamespace(participant_role_id=None, unfinished_months=AsyncMock(return_value=[row]))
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
            participant_role_id=None,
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
                "role",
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
