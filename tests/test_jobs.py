from __future__ import annotations

import ast
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from bot import jobs, texts
from bot.texts import t

ROOT = Path(__file__).resolve().parent.parent


class JobGuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.embeds = []

        async def send(*, embed) -> None:
            self.embeds.append(embed)

        async def resolve(client, guild):
            return SimpleNamespace(send=send)

        patcher = mock.patch.object(jobs, "resolve_updates_channel", resolve)
        patcher.start()
        self.addCleanup(patcher.stop)
        client = SimpleNamespace(
            get_guild=lambda guild_id: object(), default_embed_color=None
        )
        self.guard = jobs.JobGuard(client, 1)

    async def _fail(self) -> None:
        raise ValueError("boom https://example.com/upload?key=secret")

    async def test_failures_are_contained_and_reported_once_a_day(self) -> None:
        with self.assertLogs("bh2", "ERROR"):
            await self.guard.run("job", self._fail)
            await self.guard.run("job", self._fail)

        self.assertEqual(len(self.embeds), 1)
        self.assertEqual(self.embeds[0].title, t("jobs.failed_title"))
        self.assertIn("boom", self.embeds[0].description)
        self.assertNotIn("secret", self.embeds[0].description)

        later = jobs.utcnow() + jobs.NOTICE_INTERVAL + timedelta(minutes=1)
        with mock.patch.object(jobs, "utcnow", lambda: later):
            with self.assertLogs("bh2", "ERROR"):
                await self.guard.run("job", self._fail)
        self.assertEqual(len(self.embeds), 2)

    async def test_a_failing_notice_does_not_escape(self) -> None:
        async def broken(client, guild):
            raise RuntimeError("no channel")

        with mock.patch.object(jobs, "resolve_updates_channel", broken):
            with self.assertLogs("bh2", "ERROR"):
                await self.guard.run("job", self._fail)


class TextReferenceTests(unittest.TestCase):
    def test_every_literal_text_key_exists(self) -> None:
        keys = texts._load_texts()
        namespaces = {key.split(".")[0] for key in keys}
        missing = []
        for path in (ROOT / "bot").rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                    continue
                parts = node.value.split(".")
                if (
                    len(parts) > 1
                    and parts[0] in namespaces
                    and all(part.isidentifier() for part in parts)
                    # A trailing underscore marks a prefix completed at runtime.
                    and not node.value.endswith("_")
                    and node.value not in keys
                ):
                    missing.append(f"{path.relative_to(ROOT)}: {node.value}")
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
