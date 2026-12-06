"""Turns a free-form TBR list into books and statuses with the utility model.

Members use their own emojis and layouts, so the model infers what they mean;
it only extracts, and scoring stays in code.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace

from ..texts import t
from .chat import ChatError, ChatService
from .settings import BotSettingsService
from .tbr import (
    STATUS_DNF,
    STATUS_READ,
    STATUS_TBR,
    STATUSES,
    Book,
    shorten_emojis,
)

REPLY_MAX_TOKENS = 2000
# Long lists take minutes on a CPU-only server, and nobody is waiting on them.
READ_TIMEOUT_SECONDS = 300
LEGEND_MAX_TOKENS = 600
LEGEND_MAX_PAIRS = 20
LEGEND_SYMBOL_LENGTH = 40
# Headings, bullets and numbering are layout, never a reader's symbol.
_MARKDOWN_MARKER_RE = re.compile(r"#{1,3}|-#|[-*+>•]|\d+[.)]")
# A legend tells states apart; one lone state is more likely a title.
LEGEND_MIN_STATUSES = 2
# What separates the entries of a legend written on one line.
_ENTRY_SPLIT_RE = re.compile(r"[|;,\u2022\u00b7]| / ")
_EMOJI_NAME_RE = re.compile(r":\w+:")
_NEGATED_RE = re.compile(
    r"\b(?:(?:did not|didn't|not) finish(?:ed)?|not (?:yet )?(?:read|started)"
    r"|to (?:be )?read|unread)\b"
)
_STATUS_WORDS = {
    "read": re.compile(r"\b(?:read|finished|done|completed?)\b"),
    "dnf": re.compile(
        r"\b(?:dnf(?:s|ed|'d)?|did not finish|didn't finish|abandon\w*"
        r"|gave up|dropped)\b"
    ),
    "reading": re.compile(r"\b(?:reading|current\w*|in progress|started)\b"),
    "tbr": re.compile(r"\b(?:tbr|not (?:yet )?(?:read|started)|to (?:be )?read|unread)\b"),
}


# A symbol, then what it means, as in "<emoji> - `FINISHED`".
_DEFINITION_RE = re.compile(
    r"\s*(?P<symbol>:\w+:|[^\w\s`*~#<>:|=\-\u2013\u2014]+)\s*[=:\-\u2013\u2014]*\s*"
    r"(?P<label>[^\d<>]+)"
)
# A label made of anything else is more likely a book title or a note.
_LABEL_WORDS = frozenset(
    "read reads reading finished finish done complete completed dnf dnfs dnfed"
    " did didn't not abandoned gave up dropped current currently in progress"
    " started tbr yet to be unread and new favorite favorited favourite favourited"
    " loved book books".split()
)
LABEL_MAX_WORDS = 5
_VARIATION_SELECTOR = "\ufe0f"


# Star emojis, as characters or as shortened custom emoji names.
_STAR_RE = re.compile(
    "[\u2b50\u2605\U0001f31f]|:\\d*star(?:s?\\d*|_?full|_?half):", re.IGNORECASE
)


class TbrReadError(Exception):
    """A list could not be read; ``key`` names the reason shown to admins."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


@dataclass(frozen=True)
class Legend:
    """What a post's legend says, and the lines of the post saying it."""

    pairs: list[dict]
    lines: list[str]


def _reply_list(reply: str, key: str) -> list:
    start, end = reply.find("{"), reply.rfind("}")
    try:
        data = json.loads(reply[start : end + 1]) if 0 <= start < end else None
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        raise TbrReadError("tbr.errors.unreadable_reply")
    return data[key]


def model_view(content: str) -> str:
    """A post as the model should see it.

    Emoji ids are shortened and purely decorative lines dropped, as the model
    otherwise lists rows of emojis as books.
    """
    return "\n".join(
        line
        for line in shorten_emojis(content).splitlines()
        if not line.strip()
        or any(char.isalnum() for char in _EMOJI_NAME_RE.sub("", line))
    )


def _explains(line: str, symbol: str, status: str) -> bool:
    """Whether ``line`` puts ``symbol`` next to words meaning ``status``."""
    return any(
        symbol in entry and _means(entry.replace(symbol, " ", 1), status)
        for entry in _ENTRY_SPLIT_RE.split(line)
    )


def _means(text: str, status: str) -> bool:
    words = _EMOJI_NAME_RE.sub(" ", text).lower()
    if status in ("read", "reading"):
        words = _NEGATED_RE.sub(" ", words)
    return bool(_STATUS_WORDS[status].search(words))


def _legend_item(item: dict) -> tuple[str, str]:
    """A symbol and its status from one reply item.

    Models sometimes answer ``{symbol: meaning}`` instead.
    """
    if "symbol" in item or len(item) != 1:
        symbol = str(item.get("symbol") or "").strip()
        return symbol, str(item.get("status") or "").strip().lower()
    [(symbol, meaning)] = item.items()
    status = next(
        (status for status in _STATUS_WORDS if _means(str(meaning), status)), ""
    )
    return str(symbol).strip(), status


def parse_legend(reply: str, content: str) -> Legend:
    """The legend in a model reply, keeping only what the post really says.

    Small models invent legends for posts that have none.
    """
    items = _reply_list(reply, "legend")
    pairs: list[dict] = []
    lines: list[str] = []
    for item in items[:LEGEND_MAX_PAIRS]:
        if not isinstance(item, dict):
            continue
        symbol, status = _legend_item(item)
        symbol = symbol[:LEGEND_SYMBOL_LENGTH]
        if (
            not symbol
            or _MARKDOWN_MARKER_RE.fullmatch(symbol)
            or status not in STATUSES
        ):
            continue
        found = next(
            (
                line.strip()
                for line in content.splitlines()
                if _explains(line, symbol, status)
            ),
            None,
        )
        if found is None:
            continue
        pairs.append({"symbol": symbol, "status": status})
        if found not in lines:
            lines.append(found)
    if len({pair["status"] for pair in pairs}) < LEGEND_MIN_STATUSES:
        return Legend([], [])
    return Legend(pairs, lines)


def _is_symbol(symbol: str) -> bool:
    """Whether ``symbol`` is an emoji, which code can safely look for in lines."""
    return bool(_EMOJI_NAME_RE.fullmatch(symbol)) or (
        bool(symbol) and not symbol.isascii() and symbol != "\u2022"
    )


@dataclass(frozen=True)
class _Definition:
    """One "symbol means status" entry of a plainly written legend."""

    symbol: str
    status: str
    label: str
    entry: str
    line: str


def _definitions(content: str) -> list[_Definition]:
    found = []
    for line in content.splitlines():
        for entry in _ENTRY_SPLIT_RE.split(line):
            match = _DEFINITION_RE.fullmatch(entry)
            if match is None or not _is_symbol(match["symbol"]):
                continue
            label = re.sub(r"[`*_~]", "", match["label"]).lower()
            words = re.findall(r"[a-z']+", label)
            if not 0 < len(words) <= LABEL_MAX_WORDS or set(words) - _LABEL_WORDS:
                continue
            statuses = [status for status in _STATUS_WORDS if _means(label, status)]
            if len(statuses) != 1:
                continue
            found.append(
                _Definition(match["symbol"], statuses[0], label, entry, line.strip())
            )
    return found


def scan_legend(content: str) -> Legend:
    """A legend written plainly as symbols and status words, found without a model."""
    definitions = _definitions(content)
    found = {item.symbol: item.status for item in definitions}
    if len(set(found.values())) < LEGEND_MIN_STATUSES:
        return Legend([], [])
    pairs = [{"symbol": symbol, "status": status} for symbol, status in found.items()]
    return Legend(
        pairs[:LEGEND_MAX_PAIRS], list(dict.fromkeys(i.line for i in definitions))
    )


def drop_definitions(books: Sequence[Book], content: str) -> list[Book]:
    """Remove legend entries and status headings that were listed as books.

    Models name them by their words, their emoji or both.
    """
    keys = {
        _title_key(text)
        for item in _definitions(content)
        for text in (item.label, item.entry, item.symbol)
    }
    return [
        book
        for book in books
        if _title_key(book.title) not in keys
        and not _EMOJI_NAME_RE.fullmatch(book.title.strip())
    ]


def parse_books(reply: str) -> list[Book]:
    """The books in a model reply; unknown statuses count as untouched."""
    items = _reply_list(reply, "books")
    books = []
    for item in items:
        if not isinstance(item, dict):
            raise TbrReadError("tbr.errors.unreadable_reply")
        status = str(item.get("status") or "").strip().lower()
        books.append(
            Book(
                title=str(item.get("title") or "").strip(),
                status=status if status in STATUSES else STATUS_TBR,
            )
        )
    return books


def _title_key(text: str) -> str:
    return "".join(char for char in text.casefold() if char.isalnum())


def _is_rated(line: str) -> bool:
    """Whether stars follow the line's text; leading ones are mere bullets."""
    text = _EMOJI_NAME_RE.sub(lambda match: " " * len(match[0]), line)
    start = next((i for i, char in enumerate(text) if char.isalnum()), None)
    return start is not None and bool(_STAR_RE.search(line, start))


def _with_lines(
    books: Sequence[Book], content: str
) -> list[tuple[Book, str | None]]:
    """Each book with the line that lists it, if one can be found."""
    legend = {item.line for item in _definitions(content)}
    lines = ["" if line.strip() in legend else line for line in content.splitlines()]
    paired = []
    for book in books:
        key = _title_key(book.title)
        index = next(
            (i for i, line in enumerate(lines) if key and key in _title_key(line)),
            None,
        )
        line = None
        if index is not None:
            line, lines[index] = lines[index], ""
        paired.append((book, line))
    return paired


def apply_legend(
    books: Sequence[Book], content: str, pairs: Sequence[dict]
) -> list[Book]:
    """Give each book the status of the legend symbol on its line.

    Lines with no symbol, or with symbols that disagree, keep the model's answer.
    """
    legend = {
        shorten_emojis(pair["symbol"]).replace(_VARIATION_SELECTOR, ""): pair["status"]
        for pair in pairs
    }
    marked = []
    for book, line in _with_lines(books, content):
        text = (line or "").replace(_VARIATION_SELECTOR, "")
        statuses = {
            status
            for symbol, status in legend.items()
            if _is_symbol(symbol) and symbol in text
        }
        if len(statuses) == 1:
            book = replace(book, status=statuses.pop())
        marked.append(book)
    return marked


def apply_ratings(books: Sequence[Book], content: str) -> list[Book]:
    """Count star-rated books as read, whatever the model made of them.

    Only a finished book gets a rating, yet small models often call rated
    books unfinished. A DNF may be rated too and stays a DNF.
    """
    rated = []
    for book, line in _with_lines(books, content):
        if line is not None and book.status != STATUS_DNF and _is_rated(line):
            book = replace(book, status=STATUS_READ)
        rated.append(book)
    return rated


def legend_text(pairs: Sequence[dict]) -> str:
    return ", ".join(
        f"{shorten_emojis(pair['symbol'])} = {pair['status']}" for pair in pairs
    )


class TbrReader:
    def __init__(self, chat: ChatService, settings: BotSettingsService) -> None:
        self._chat = chat
        self._settings = settings

    async def read(
        self, content: str, hints: Sequence[dict] = ()
    ) -> list[Book]:
        """The books of a list; ``hints`` are an older legend of its owner."""
        prompt = t("tbr.reader.prompt")
        if hints:
            prompt += "\n" + t("tbr.reader.hints", legend=legend_text(hints))
        view = model_view(content)
        reply = await self._complete(prompt, view, REPLY_MAX_TOKENS)
        # The list's own legend overrides the older one.
        legend = [*hints, *scan_legend(view).pairs]
        books = apply_legend(drop_definitions(parse_books(reply), view), view, legend)
        # A legend may give stars a meaning of the member's own.
        if any(_STAR_RE.search(shorten_emojis(pair["symbol"])) for pair in legend):
            return books
        return apply_ratings(books, view)

    async def read_legend(self, content: str) -> Legend:
        content = model_view(content)
        if not content.strip():
            return Legend([], [])
        plain = scan_legend(content)
        if plain.pairs:
            return plain
        reply = await self._complete(
            t("tbr.reader.legend_prompt"), content, LEGEND_MAX_TOKENS
        )
        return parse_legend(reply, content)

    async def _complete(self, prompt: str, content: str, max_tokens: int) -> str:
        if not self._settings.chat_enabled:
            raise TbrReadError("tbr.errors.chatbot_off")
        try:
            return await self._chat.complete_json(
                prompt,
                content,
                max_tokens=max_tokens,
                timeout=READ_TIMEOUT_SECONDS,
            )
        except ChatError as exc:
            raise TbrReadError("tbr.errors.model_unavailable") from exc
