"""Tests for keeping a member to a single level reward role."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from bot.services.level_rewards import LevelRewardService, sync_member_roles


class FakeMember:
    def __init__(self, user_id: int, roles: list[SimpleNamespace]) -> None:
        self.id = user_id
        self.roles = roles
        self.removed: list[int] = []
        self.added: list[int] = []

    async def remove_roles(self, *roles, atomic=True, reason=None) -> None:
        self.removed.extend(role.id for role in roles)

    async def add_roles(self, *roles, atomic=True, reason=None) -> None:
        self.added.extend(role.id for role in roles)


class FakeGuild:
    def __init__(self, roles: dict[int, SimpleNamespace], fresh: FakeMember) -> None:
        self._roles = roles
        self._fresh = fresh

    def get_role(self, role_id: int) -> SimpleNamespace | None:
        return self._roles.get(role_id)

    async def fetch_member(self, user_id: int) -> FakeMember:
        return self._fresh


class SyncMemberRolesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.roles = {
            10: SimpleNamespace(id=10),
            20: SimpleNamespace(id=20),
            30: SimpleNamespace(id=30),
        }
        self.service = LevelRewardService(guild_id=1)
        self.service._rewards = {1: 10, 5: 20, 10: 30}

    async def test_previous_reward_removed_even_when_member_snapshot_is_stale(self) -> None:
        # The cached member has no reward roles, but Discord says they hold 10.
        stale = FakeMember(7, roles=[])
        fresh = FakeMember(7, roles=[self.roles[10]])
        guild = FakeGuild(self.roles, fresh)

        ok = await sync_member_roles(guild, stale, 5, self.service)

        self.assertTrue(ok)
        self.assertEqual(stale.removed, [10])
        self.assertEqual(stale.added, [20])

    async def test_no_change_when_member_already_has_target_role(self) -> None:
        member = FakeMember(7, roles=[self.roles[20]])
        fresh = FakeMember(7, roles=[self.roles[20]])
        guild = FakeGuild(self.roles, fresh)

        ok = await sync_member_roles(guild, member, 5, self.service)

        self.assertTrue(ok)
        self.assertEqual(member.removed, [])
        self.assertEqual(member.added, [])


if __name__ == "__main__":
    unittest.main()
