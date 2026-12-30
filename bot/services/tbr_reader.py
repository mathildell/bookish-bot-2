"""Counts the books of a free-form TBR list.

Members use their own layouts and emojis, so a list is read through its legend:
lines pairing a symbol with status words ("FINISHED", "to be read"), `tags`
and headings are turned into statuses with a small dictionary of wording, and
every other line takes the status of the marker it carries. Only markers that
way of reading cannot explain (a ":done:" emoji, a lone check mark) are put to
the utility model, which judges them by name and example lines; whatever stays
unexplained means nothing.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field

from ..texts import t
from .chat import ChatError, ChatService
from .settings import BotSettingsService
from .tbr import (
    STATUSES,
    STATUS_PARTIAL,
    STATUS_READ,
    STATUS_READING,
    STATUS_TBR,
    Book,
    shorten_emojis,
)

REPLY_MAX_TOKENS = 1000
# Long lists take minutes on a CPU-only server, and nobody is waiting on them.
READ_TIMEOUT_SECONDS = 300
# Small models can fall into loops at temperature 0.
REPEAT_PENALTY = 1.1
EXAMPLES_PER_MARKER = 2
EXAMPLE_LENGTH = 70
OPENING_LINES = 12
LEGEND_MAX_PAIRS = 20
LEGEND_SYMBOL_LENGTH = 40
# A legend tells states apart; one lone state is more likely a stray label.
LEGEND_MIN_STATUSES = 2

# What each status is called in legends, tags and headings. The longest phrase
# found wins and its words are used up, so "to be read" is not "read".
STATUS_WORDS = {
    STATUS_READ: (
        "finished",
        "finished reading",
        "read",
        "done",
        "completed",
        "complete",
        "read & favorited",
        "favorited",
        "favourited",
        "loved",
        "check",
        "checked",
        "checkmark",
    ),
    STATUS_PARTIAL: (
        "partial",
        "dnf",
        "did not finish",
        "didn't finish",
        "abandoned",
        "gave up",
        "dropped",
        "quit",
        "made progress",
        "made some progress",
        "some progress",
        "progress made",
        "progressed",
    ),
    STATUS_READING: (
        "currently reading",
        "reading",
        "currently listening",
        "listening",
        "in progress",
        "current",
        "currently",
        "ongoing",
        "started",
    ),
    STATUS_TBR: (
        "tbr",
        "to be read",
        "to read",
        "not started",
        "unread",
        "planned",
        "upcoming",
        "want to read",
        "paused",
        "on hold",
    ),
}
_PHRASES = sorted(
    ((phrase, status) for status, words in STATUS_WORDS.items() for phrase in words),
    key=lambda item: -len(item[0]),
)
_FILLER = frozenset(
    {"and", "&", "the", "a", "my", "reads", "books", "list", "-", "\u2014", "\u2013", "="}
)

_EMOJI_NAME_RE = re.compile(r":\w+:")
_TAG_RE = re.compile(r"`([^`]+)`")
_RATIO_RE = re.compile(r"\d+\s*/\s*\d+")
_BULLET_RE = re.compile(r"^\s*(?:>\s*)*(?:[-*+•]+|\d+[.)])\s+")
# What separates the entries of a legend written on one line.
_ENTRY_SPLIT_RE = re.compile(r"\s*(?:\||;|,|•|·| / )\s*")
_VARIATION_SELECTOR = "️"
_BRACKETED_RE = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")
# Symbols sharing one label at the start of a legend line, as in "A / B Reading".
_SYMBOL = r"(?::\w+:|[^\w\s:/|;,`*~#>-])️?"
_SHARED_LABEL_RE = re.compile(rf"^(?:[-*+•>]\s+)*{_SYMBOL}(?:\s*/\s*{_SYMBOL})+")
# A line struck through from start to end, unless something else says more.
_STRIKE = "~~"
_STRUCK_RE = re.compile(r"~~.+?~~")
_CHECKMARKS = frozenset("\u2705\u2714\u2713\u2611")
# Star ratings, as characters or as custom emoji named after a star.
_STAR_RE = re.compile("[\u2b50\u2605\U0001f31f]|:\\w*star\\w*:", re.IGNORECASE)
_EMOJI_START_RE = re.compile(r"(?:>\s*)*(?::\w+:|[^\w\s])")


class TbrReadError(Exception):
    """A list could not be read; ``key`` names the reason shown to admins."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


@dataclass
class Key:
    """What the markers and headings of a list mean."""

    markers: dict[str, str] = field(default_factory=dict)
    headings: dict[str, str] = field(default_factory=dict)
    legend_lines: set[str] = field(default_factory=set)
    # A legend entry written like a section header, with its status.
    legend_sections: dict[str, str] = field(default_factory=dict)
    # What the model made of markers the wording left open: the weakest evidence.
    guessed: dict[str, str] = field(default_factory=dict)


def _is_symbol(char: str) -> bool:
    return (
        char != _VARIATION_SELECTOR
        and ord(char) > 0x2000
        and unicodedata.category(char) in ("So", "Sk")
    )


def _marker_key(marker: str) -> str:
    """A marker without colons, backticks or case."""
    return re.sub(r"[\s:`]", "", marker).casefold()


def _text_key(text: str) -> str:
    return "".join(char for char in text.casefold() if char.isalnum())


def markers_of(line: str) -> list[str]:
    """Every marker on a line, in order: emoji, symbols, `tags` and strike-through."""
    line = shorten_emojis(line)
    found = [(m.start(), m[0]) for m in _EMOJI_NAME_RE.finditer(line)]
    found += [(i, char) for i, char in enumerate(line) if _is_symbol(char)]
    found += [(m.start(), f"`{m[1]}`") for m in _TAG_RE.finditer(line)]
    if _STRIKE in line:
        found.append((line.index(_STRIKE), _STRIKE))
    return [marker for _, marker in sorted(found)]


def _without_markers(line: str) -> str:
    line = _TAG_RE.sub(" ", _EMOJI_NAME_RE.sub(" ", shorten_emojis(line)))
    return "".join(
        char
        for char in line
        if not _is_symbol(char) and char not in (_VARIATION_SELECTOR, "\u200d")
    )


def is_heading(line: str) -> bool:
    """A markdown heading, a line of nothing but bold text, or a status label
    such as ``Want to read:``, emoji aside."""
    text = _without_markers(line).strip()
    return bool(
        re.match(r"#{1,6}\s", text)
        or re.fullmatch(r"[*_]{2,}[^*_]+[*_]{2,}\s*:?", text)
        or re.fullmatch(r"\*\*[^*]+:\*\*", text)
        or (text.endswith(":") and status_of(text.rstrip(": ")) is not None)
    )


def _title_of(line: str) -> str:
    text = _BULLET_RE.sub("", _without_markers(line))
    return re.sub(r"[*_~|>`]+", "", text).strip(" -:—")


def status_of(wording: str) -> str | None:
    """The status some wording stands for, or ``None`` if any word is unknown."""
    rest = " " + re.sub(r"[`*_~|:()\[\]/]", " ", wording.casefold()) + " "
    rest = re.sub(r"\s+", " ", rest)
    found = set()
    for phrase, status in _PHRASES:
        needle = f" {phrase} "
        while needle in rest:
            found.add(status)
            rest = rest.replace(needle, " ", 1)
    if any(word not in _FILLER for word in rest.split()):
        return None
    return found.pop() if len(found) == 1 else None


def _without_notes(line: str) -> str:
    """A line minus bracketed remarks; brackets holding a symbol or status stay."""
    return _BRACKETED_RE.sub(
        lambda match: match[0]
        if markers_of(match[0]) or status_of(match[0])
        else " ",
        line,
    )


def legend_entries(content: str) -> tuple[dict[str, str], list[str], dict[str, str]]:
    """The symbols a post explains, the lines explaining them, and the status
    of each line holding a single entry.

    A legend entry is a line (or one entry of a one-line legend) holding a
    single symbol, or several joined by "/" at the start of the line, and
    nothing but status wording that agrees on one status. Bracketed remarks are
    ignored.
    """
    pairs: dict[str, str] = {}
    lines: list[str] = []
    sections: dict[str, str] = {}
    for raw in shorten_emojis(content).splitlines():
        line = raw.strip()
        if not line or is_heading(line):
            continue
        found = []
        text = _without_notes(line).strip()
        shared = _SHARED_LABEL_RE.match(text)
        if shared:
            # Keeps " / " from splitting the symbols into separate entries.
            text = re.sub(r"\s*/\s*", "/", shared[0]) + text[shared.end() :]
        for entry in _ENTRY_SPLIT_RE.split(text):
            markers = markers_of(entry)
            symbols = [m for m in markers if m != _STRIKE and not m.startswith("`")]
            words = " ".join(
                [re.sub(r"[*_>-]", " ", _without_markers(entry))]
                + [m.strip("`") for m in markers if m.startswith("`")]
            ).strip(" -:\u2014=")
            label = _SHARED_LABEL_RE.match(entry)
            explained = len(symbols) == 1 or (
                label is not None and symbols == markers_of(label[0])
            )
            status = status_of(words) if explained and words else None
            if status is not None:
                pairs.update(dict.fromkeys(symbols, status))
                found.append(status)
        if found:
            if line not in lines:
                lines.append(line)
            if len(found) == 1:
                sections[_text_key(_without_markers(line))] = found[0]
    return pairs, lines, sections


def read_key(content: str, hints: Sequence[dict] = ()) -> Key:
    """What a list's markers and headings mean.

    Its own legend, `tags` and headings come first, then the member's saved legend.
    """
    pairs, lines, sections = legend_entries(content)
    key = Key(
        markers={_marker_key(symbol): status for symbol, status in pairs.items()},
        legend_lines={_text_key(_without_markers(line)) for line in lines},
        legend_sections=sections,
    )
    for raw in shorten_emojis(content).splitlines():
        if is_heading(raw):
            status = status_of(_title_of(raw).lstrip("# "))
            if status is not None:
                key.headings[_text_key(_without_markers(raw))] = status
            continue
        for tag in _TAG_RE.findall(raw):
            status = status_of(tag)
            if status is not None:
                key.markers.setdefault(_marker_key(f"`{tag}`"), status)
    for pair in hints:
        key.markers.setdefault(_marker_key(str(pair["symbol"])), pair["status"])
    return key


def _is_candidate(line: str, title: str, key: Key) -> bool:
    return not (
        not any(char.isalnum() for char in title)
        or line.startswith(("-#", "http"))
        or _text_key(_without_markers(line)) in key.legend_lines
        or title.endswith(".")
        or _RATIO_RE.search(title)
    )


def _starts_marked(line: str) -> bool:
    """Whether a list line starts with an emoji, symbol or bullet, as list lines do.

    A star is a bullet or a rating, not a sign that the line belongs to a list.
    """
    if _STAR_RE.match(re.sub(r"^[\s>]+", "", line)):
        return False
    return bool(_BULLET_RE.match(line)) or bool(
        _EMOJI_START_RE.match(line.replace(_VARIATION_SELECTOR, ""))
        and not re.match(r"[\s>]*[*_~|`(\[\"']", line)
    )


def _opens_section(lines: Sequence[str], index: int, key: Key) -> bool:
    """Whether a legend entry is followed by plain book lines, as in
    ``EMOJI Reading`` above the titles being read."""
    following = lines[index + 1] if index + 1 < len(lines) else ""
    return bool(
        following
        and not is_heading(following)
        and not _starts_marked(following)
        and _is_candidate(following, _title_of(following), key)
    )


@dataclass
class _BookLine:
    line: str
    title: str
    section: str | None


def book_lines(content: str, key: Key) -> list[_BookLine]:
    """The lines of ``content`` that list a book, chatter removed.

    Lines are grouped into blocks (runs between blank lines and headings). A
    plain line among lines that start with a symbol or bullet is a caption or
    remark, and so is a lone plain paragraph standing apart from the lists.
    """
    blocks: list[tuple[bool, list[_BookLine]]] = []
    current: list[_BookLine] | None = None
    section: str | None = None
    fresh = False
    lines = [raw.strip() for raw in shorten_emojis(content).splitlines()]
    for index, line in enumerate(lines):
        if is_heading(line):
            section = key.headings.get(_text_key(_without_markers(line)))
            current, fresh = None, True
            continue
        if not line:
            current = None
            continue
        line_key = _text_key(_without_markers(line))
        if line_key in key.legend_sections and _opens_section(lines, index, key):
            section = key.legend_sections[line_key]
            current, fresh = None, True
            continue
        title = _title_of(line)
        if not _is_candidate(line, title, key):
            continue
        if current is None:
            current = []
            blocks.append((fresh, current))
            fresh = False
        current.append(_BookLine(line, title, section))
    has_list = any(
        len(lines) > 1 or any(_starts_marked(item.line) for item in lines)
        for _, lines in blocks
    )
    kept = []
    for after_heading, lines in blocks:
        marked = [item for item in lines if _starts_marked(item.line)]
        if marked:
            kept += marked
        elif len(lines) > 1 or after_heading or not has_list:
            kept += lines
    return kept


def _is_rated(line: str) -> bool:
    """Whether stars follow the line's text; leading ones are mere bullets."""
    text = _EMOJI_NAME_RE.sub(lambda match: " " * len(match[0]), line)
    start = next((i for i, char in enumerate(text) if char.isalnum()), None)
    return start is not None and bool(_STAR_RE.search(line, start))


def face_value(marker: str) -> str | None:
    """What a marker plainly says by itself: a check mark, or a name like ``:read:``."""
    if marker in _CHECKMARKS:
        return STATUS_READ
    if not _EMOJI_NAME_RE.fullmatch(marker):
        return None
    name = re.sub(r"([a-z])([A-Z])", r"\1 \2", marker.strip(":"))
    return status_of(re.sub(r"[_\d]+", " ", name))


def _fully_struck(line: str) -> bool:
    """Whether every word of the line, emoji aside, is struck through."""
    text = _BULLET_RE.sub("", _without_markers(line))
    struck = _STRUCK_RE.findall(text)
    outside = _STRUCK_RE.sub(" ", text)
    return (
        any(char.isalnum() for item in struck for char in item)
        and not any(char.isalnum() for char in outside)
    )


def _marked_status(line: str, meanings: dict[str, str]) -> str | None:
    """The status the markers of a line give it.

    A finished or partial one beats "reading" (which may only say the format, as
    in an audiobook emoji), and any of them beats "not started".
    """
    found = [
        meanings[_marker_key(marker)]
        for marker in markers_of(line)
        if marker != _STRIKE and _marker_key(marker) in meanings
    ]
    for wanted in ((STATUS_READ, STATUS_PARTIAL), (STATUS_READING,), (STATUS_TBR,)):
        for status in found:
            if status in wanted:
                return status
    return None


def count_books(content: str, key: Key) -> list[Book]:
    """Every book of ``content`` with the status its markers or section give.

    A rated book that nothing else marks has been read, and a line struck
    through from start to end that has no other clue was dropped.
    """
    books = []
    for item in book_lines(content, key):
        status = _marked_status(item.line, key.markers)
        if status is None:
            status = item.section
        if status is None:
            status = _marked_status(item.line, key.guessed)
        if status in (None, STATUS_TBR) and _is_rated(item.line):
            status = STATUS_READ
        if status is None:
            status = STATUS_PARTIAL if _fully_struck(item.line) else STATUS_TBR
        books.append(Book(item.title, status))
    return books


@dataclass
class _Use:
    """How one marker is placed on the lines of a post."""

    lead: int = 0
    trail: int = 0
    mid: int = 0
    examples: list[str] = field(default_factory=list)


def _described_by(line: str) -> set[str]:
    """The `tag` a symbol is followed by, as in ``EMOJI - `Devoured```.

    It describes the symbol rather than marking the line.
    """
    markers = markers_of(line)
    if len(markers) < 2 or markers[0].startswith("`") or not markers[1].startswith("`"):
        return set()
    between = line[line.find(markers[0]) + len(markers[0]) : line.find(markers[1])]
    return set() if any(char.isalnum() for char in between) else {markers[1]}


def unexplained_markers(content: str, key: Key) -> dict[str, _Use]:
    """The markers on book lines that the legend, tags and headings left open."""
    uses: dict[str, _Use] = {}
    for item in book_lines(content, key):
        line = item.line
        described = _described_by(line)
        for marker in dict.fromkeys(markers_of(line)):
            if marker == _STRIKE or marker in described or _STAR_RE.fullmatch(marker):
                continue
            if _marker_key(marker) in key.markers:
                continue
            use = uses.setdefault(marker, _Use())
            at = line.find(marker)
            before = _title_of(line[:at]) if at >= 0 else ""
            after = _title_of(line[at + len(marker) :]) if at >= 0 else ""
            if not before:
                use.lead += 1
            elif not after:
                use.trail += 1
            else:
                use.mid += 1
            if len(use.examples) < EXAMPLES_PER_MARKER:
                use.examples.append(line[:EXAMPLE_LENGTH])
    return uses


def _named(marker: str) -> str:
    """A symbol with its Unicode name, so the model does not guess from looks."""
    name = unicodedata.name(marker, "") if len(marker) == 1 else ""
    return f"{marker} ({name})" if name else marker


def digest(content: str, uses: dict[str, _Use]) -> str:
    """What the model sees: the opening lines and the markers to decode."""
    lines = shorten_emojis(content).splitlines()
    opening = [line.strip() for line in lines if line.strip()][:OPENING_LINES]
    markers = [
        t(
            "tbr.reader.digest.marker",
            marker=_named(marker),
            lead=use.lead,
            trail=use.trail,
            mid=use.mid,
            examples=" ; ".join(f"\u00ab{example}\u00bb" for example in use.examples),
        )
        for marker, use in uses.items()
    ]
    return "\n\n".join(
        [
            t("tbr.reader.digest.opening", lines="\n".join(opening)),
            t("tbr.reader.digest.markers", lines="\n".join(markers)),
        ]
    )


def parse_markers(reply: str) -> dict[str, str]:
    """The statuses in a model reply, by marker; ``none`` and unknown ones are left out."""
    start, end = reply.find("{"), reply.rfind("}")
    try:
        data = json.loads(reply[start : end + 1]) if 0 <= start < end else None
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("markers"), dict):
        raise TbrReadError("tbr.errors.unreadable_reply")
    statuses = {}
    for marker, value in data["markers"].items():
        if isinstance(value, dict):
            value = value.get("status")
        status = {"paused": STATUS_TBR, "dnf": STATUS_PARTIAL}.get(
            str(value).strip().lower(), str(value).strip().lower()
        )
        if _marker_key(str(marker)) and status in STATUSES:
            statuses[_marker_key(str(marker))] = status
    return statuses


def legend_text(pairs: Sequence[dict]) -> str:
    return ", ".join(
        f"{shorten_emojis(pair['symbol'])} = {pair['status']}" for pair in pairs
    )


class TbrReader:
    def __init__(self, chat: ChatService, settings: BotSettingsService) -> None:
        self._chat = chat
        self._settings = settings

    async def read(self, content: str, hints: Sequence[dict] = ()) -> list[Book]:
        """The books of a list; ``hints`` are the saved legend of its owner.

        A marker that says its meaning by itself (``:read:``, a check mark) is
        taken at face value; the model is only asked about the rest.
        """
        key = read_key(content, hints)
        uses = unexplained_markers(content, key)
        for marker in list(uses):
            status = face_value(marker)
            if status is not None:
                key.markers[_marker_key(marker)] = status
                del uses[marker]
        if uses:
            key.guessed.update(await self._decode(content, uses))
        return count_books(content, key)

    def read_legend(self, content: str) -> list[dict]:
        """The legend of a member's first post; empty if it has none."""
        pairs, _, _ = legend_entries(content)
        if len(set(pairs.values())) < LEGEND_MIN_STATUSES:
            return []
        return [
            {"symbol": symbol[:LEGEND_SYMBOL_LENGTH], "status": status}
            for symbol, status in list(pairs.items())[:LEGEND_MAX_PAIRS]
        ]

    async def _decode(self, content: str, uses: dict[str, _Use]) -> dict[str, str]:
        if not self._settings.chat_enabled:
            raise TbrReadError("tbr.errors.chatbot_off")
        try:
            reply = await self._chat.complete_json(
                t("tbr.reader.prompt"),
                digest(content, uses),
                max_tokens=REPLY_MAX_TOKENS,
                timeout=READ_TIMEOUT_SECONDS,
                repeat_penalty=REPEAT_PENALTY,
            )
        except ChatError as exc:
            raise TbrReadError("tbr.errors.model_unavailable") from exc
        return parse_markers(reply)
