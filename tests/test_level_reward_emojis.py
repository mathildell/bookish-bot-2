"""Tests for mirroring level reward role icons as application emojis."""

from __future__ import annotations

import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

from bot.commands.level_rewards import RewardListRefreshView
from bot.services import level_rewards
from bot.texts import t
from bot.services.level_rewards import LevelRewardService, emoji_name


class FakeIcon:
    def __init__(self, key: str) -> None:
        self.key = key

    async def read(self) -> bytes:
        return self.key.encode()


def _role(role_id: int, key: str | None = None, unicode: str | None = None):
    return SimpleNamespace(
        id=role_id,
        icon=FakeIcon(key) if key else None,
        unicode_emoji=unicode,
    )


class FakeEmoji:
    def __init__(self, client: "FakeClient", emoji_id: int, name: str) -> None:
        self.client = client
        self.id = emoji_id
        self.name = name

    async def delete(self) -> None:
        self.client.emojis.pop(self.id)
        self.client.deleted.append(self.name)

    def __str__(self) -> str:
        return f"<:{self.name}:{self.id}>"


class FakeClient:
    def __init__(self) -> None:
        self.emojis: dict[int, FakeEmoji] = {}
        self.deleted: list[str] = []
        self.next_id = 10**17

    def add(self, name: str) -> FakeEmoji:
        self.next_id += 1
        emoji = FakeEmoji(self, self.next_id, name)
        self.emojis[emoji.id] = emoji
        return emoji

    async def fetch_application_emojis(self) -> list[FakeEmoji]:
        return list(self.emojis.values())

    async def create_application_emoji(self, *, name: str, image: bytes):
        assert all(e.name != name for e in self.emojis.values()), name
        return self.add(name)


class LevelRewardEmojiTests(unittest.IsolatedAsyncioTestCase):
    async def _sync(self, rows, roles, client) -> LevelRewardService:
        class Result:
            def scalars(self):
                return self

            def all(self):
                return rows

        class Session:
            async def execute(self, statement):
                return Result()

            async def commit(self):
                pass

        @asynccontextmanager
        async def session_scope():
            yield Session()

        guild = SimpleNamespace(get_role=lambda role_id: roles.get(role_id))
        service = LevelRewardService(1)
        with patch.object(level_rewards, "session_scope", new=session_scope):
            await service.sync_emojis(client, guild)
        return service

    @staticmethod
    def _row(level: int, role_id: int, emoji=None, icon_key=None):
        return SimpleNamespace(
            level=level, role_id=role_id, emoji=emoji, icon_key=icon_key
        )

    async def test_uploads_missing_icon(self) -> None:
        client = FakeClient()
        row = self._row(5, 1)
        service = await self._sync([row], {1: _role(1, "a")}, client)
        self.assertEqual(row.icon_key, "a")
        self.assertEqual(row.emoji, str(next(iter(client.emojis.values()))))
        self.assertEqual(service.badge(5, None), row.emoji)

    async def test_replaces_changed_icon(self) -> None:
        client = FakeClient()
        old = client.add(emoji_name(5))
        row = self._row(5, 1, str(old), "a")
        await self._sync([row], {1: _role(1, "b")}, client)
        self.assertEqual(client.deleted, [emoji_name(5)])
        self.assertEqual(row.icon_key, "b")
        self.assertNotEqual(row.emoji, str(old))

    async def test_keeps_unchanged_icon(self) -> None:
        client = FakeClient()
        old = client.add(emoji_name(5))
        row = self._row(5, 1, str(old), "a")
        await self._sync([row], {1: _role(1, "a")}, client)
        self.assertEqual(client.deleted, [])
        self.assertEqual(row.emoji, str(old))

    async def test_reuploads_emoji_deleted_by_hand(self) -> None:
        client = FakeClient()
        row = self._row(5, 1, "<:level_reward_5:123456789012345678>", "a")
        await self._sync([row], {1: _role(1, "a")}, client)
        self.assertEqual(len(client.emojis), 1)
        self.assertNotEqual(row.emoji, "<:level_reward_5:123456789012345678>")

    async def test_removed_reward_and_icon_are_deleted(self) -> None:
        client = FakeClient()
        client.add(emoji_name(10))
        kept_role_emoji = client.add(emoji_name(5))
        other = client.add("booster_someone")
        row = self._row(5, 1, str(kept_role_emoji), "a")
        service = await self._sync([row], {1: _role(1)}, client)
        self.assertEqual(
            sorted(client.deleted), sorted([emoji_name(5), emoji_name(10)])
        )
        self.assertIn(other.id, client.emojis)
        self.assertIsNone(row.emoji)
        self.assertIsNone(row.icon_key)
        self.assertEqual(service.badge(5, None), "")

    async def test_badge_falls_back_to_unicode_icon(self) -> None:
        service = LevelRewardService(1)
        self.assertEqual(service.badge(5, _role(1, unicode="⭐")), "⭐")


class RewardListTests(unittest.IsolatedAsyncioTestCase):
    async def test_long_list_respects_embed_limits(self) -> None:
        from bot.commands import level as level_cmds

        service = LevelRewardService(1)
        service._rewards = {level: 1000 + level for level in range(60)}
        sent: list = []

        async def send(*, embeds=None, view=None, **kwargs):
            sent.extend(embeds)
            self.assertIsInstance(view, RewardListRefreshView)

        interaction = SimpleNamespace(
            client=SimpleNamespace(
                level_rewards=service,
                default_embed_color=None,
                transparent_embed_image=None,
            ),
            guild=SimpleNamespace(get_role=lambda role_id: None),
            response=SimpleNamespace(send_message=send),
        )
        rewards = next(
            c for c in level_cmds.xp_group.commands if c.name == "rewards"
        )
        command = next(c for c in rewards.commands if c.name == "list")
        with patch(
            "bot.commands.level_rewards.require_admin", new=_allow
        ), patch("bot.commands.level_rewards.bot_of", lambda i: i.client):
            await command.callback(interaction)
        self.assertEqual(len(sent), 2)
        self.assertEqual(sum(len(embed.fields) for embed in sent), 0)
        self.assertLessEqual(sum(len(embed) for embed in sent), 6000)
        self.assertIn("**`59`** \u30fb 1059", sent[1].description)
        self.assertIsNone(sent[0].footer.text)
        self.assertTrue(sent[0].description.startswith("**`\u20070`** \u30fb"))
        self.assertEqual(sent[1].footer.text, t("level.rewards.list.footer"))


async def _allow(interaction) -> bool:
    return True


if __name__ == "__main__":
    unittest.main()
