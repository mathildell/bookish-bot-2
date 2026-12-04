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
    r"|to read|unread)\b"
)
_STATUS_WORDS = {
    "read": re.compile(r"\b(?:read|finished|done|completed?)\b"),
    "dnf": re.compile(
        r"\b(?:dnf(?:s|ed|'d)?|did not finish|didn't finish|abandon\w*"
        r"|gave up|dropped)\b"
    ),
    "reading": re.compile(r"\b(?:reading|current\w*|in progress|started)\b"),
    "tbr": re.compile(r"\b(?:tbr|not (?:yet )?(?:read|started)|to read|unread)\b"),
}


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


def apply_ratings(books: Sequence[Book], content: str) -> list[Book]:
    """Count star-rated books as read, whatever the model made of them.

    Only a finished book gets a rating, yet small models often call rated
    books unfinished. A DNF may be rated too and stays a DNF.
    """
    lines = content.splitlines()
    rated = []
    for book in books:
        key = _title_key(book.title)
        index = next(
            (i for i, line in enumerate(lines) if key and key in _title_key(line)),
            None,
        )
        if index is not None:
            line, lines[index] = lines[index], ""
            if book.status != STATUS_DNF and _is_rated(line):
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
        books = parse_books(reply)
        # An older note may give stars a meaning of the member's own.
        if any(_STAR_RE.search(shorten_emojis(hint["symbol"])) for hint in hints):
            return books
        return apply_ratings(books, view)

    async def read_legend(self, content: str) -> Legend:
        content = model_view(content)
        if not content.strip():
            return Legend([], [])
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
