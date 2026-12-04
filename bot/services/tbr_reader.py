"""Turns a free-form TBR list into books and statuses with the utility model.

Members use their own emojis and layouts, so the model infers what they mean;
it only extracts, and scoring stays in code.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass

from ..texts import t
from .chat import ChatError, ChatService
from .settings import BotSettingsService
from .tbr import STATUS_TBR, STATUSES, Book

REPLY_MAX_TOKENS = 2000
LEGEND_MAX_TOKENS = 600
LEGEND_MAX_PAIRS = 20
LEGEND_SYMBOL_LENGTH = 40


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


def _reply_list(reply: str, key: str) -> tuple[dict, list]:
    start, end = reply.find("{"), reply.rfind("}")
    try:
        data = json.loads(reply[start : end + 1]) if 0 <= start < end else None
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get(key), list):
        raise TbrReadError("tbr.errors.unreadable_reply")
    return data, data[key]


def parse_legend(reply: str, content: str) -> Legend:
    """The legend in a model reply, checked against the post it came from."""
    data, items = _reply_list(reply, "legend")
    pairs = []
    for item in items[:LEGEND_MAX_PAIRS]:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol") or "").strip()[:LEGEND_SYMBOL_LENGTH]
        status = str(item.get("status") or "").strip().lower()
        if symbol and status in STATUSES:
            pairs.append({"symbol": symbol, "status": status})
    quoted = data.get("lines")
    lines = [
        line.strip()
        for value in (quoted if isinstance(quoted, list) else [])
        for line in str(value).splitlines()
        if line.strip()
    ]
    # A misquoted line could never be checked, so trust none of them.
    if not pairs or any(line not in content for line in lines):
        lines = []
    return Legend(pairs, lines)


def parse_books(reply: str) -> list[Book]:
    """The books in a model reply; unknown statuses count as untouched."""
    _, items = _reply_list(reply, "books")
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


def legend_text(pairs: Sequence[dict]) -> str:
    return ", ".join(f"{pair['symbol']} = {pair['status']}" for pair in pairs)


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
        return parse_books(await self._complete(prompt, content, REPLY_MAX_TOKENS))

    async def read_legend(self, content: str) -> Legend:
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
                prompt, content, max_tokens=max_tokens
            )
        except ChatError as exc:
            raise TbrReadError("tbr.errors.model_unavailable") from exc
