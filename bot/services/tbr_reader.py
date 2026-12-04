"""Turns a free-form TBR list into books and statuses with the utility model.

Members use their own emojis and layouts, so the model infers what they mean;
it only extracts, and scoring stays in code.
"""

from __future__ import annotations

import json

from ..texts import t
from .chat import ChatError, ChatService
from .settings import BotSettingsService
from .tbr import STATUS_TBR, STATUSES, Book

REPLY_MAX_TOKENS = 2000


class TbrReadError(Exception):
    """A list could not be read; ``key`` names the reason shown to admins."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


def parse_books(reply: str) -> list[Book]:
    """The books in a model reply; unknown statuses count as untouched."""
    start, end = reply.find("{"), reply.rfind("}")
    try:
        data = json.loads(reply[start : end + 1]) if 0 <= start < end else None
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get("books"), list):
        raise TbrReadError("tbr.errors.unreadable_reply")
    books = []
    for item in data["books"]:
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


class TbrReader:
    def __init__(self, chat: ChatService, settings: BotSettingsService) -> None:
        self._chat = chat
        self._settings = settings

    async def read(self, content: str) -> list[Book]:
        if not self._settings.chat_enabled:
            raise TbrReadError("tbr.errors.chatbot_off")
        try:
            reply = await self._chat.complete_json(
                t("tbr.reader.prompt"), content, max_tokens=REPLY_MAX_TOKENS
            )
        except ChatError as exc:
            raise TbrReadError("tbr.errors.model_unavailable") from exc
        return parse_books(reply)
