"""Tests for keeping a member to a single level reward role."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

import discord

from bot.services.level_rewards import LevelRewardService, sync_member_roles


class FakeMember:
    def __init__(self, user_id: int, roles: list[SimpleNamespace]) -> None:
        self.id = user_id
        self.roles = roles
        self.removed: list[int] = []
        self.added: list[int] = []

    async def remove_roles(self, *roles, reason=None) -> None:
        self.removed.extend(role.id for role in roles)

    async def add_roles(self, *roles, reason=None) -> None:
        self.added.extend(role.id for role in roles)


class FakeGuild:
    def __init__(self, roles: dict[int, SimpleNamespace], fresh: FakeMember) -> None:
        self._roles = roles
        self._fresh = fresh

    def get_role(self, role_id: int) -> SimpleNamespace | None:
        return self._roles.get(role_id)

    async def fetch_member(self, user_id: int) -> FakeMember:
        return self._fresh


class CachedMember:
    """discord.py's real role methods over a cache that does not update itself."""

    add_roles = discord.Member.add_roles
    remove_roles = discord.Member.remove_roles

    def __init__(self, role_ids: set[int]) -> None:
        self.id = 7
        self.guild = SimpleNamespace(id=1)
        # The first entry stands for @everyone.
        self.roles = [SimpleNamespace(id=i) for i in (1, *sorted(role_ids))]
        self.server = set(role_ids)
        self._state = SimpleNamespace(http=self)

    async def add_role(self, guild_id, user_id, role_id, reason=None) -> None:
        self.server.add(role_id)

    async def remove_role(self, guild_id, user_id, role_id, reason=None) -> None:
        self.server.discard(role_id)

    async def edit(self, *, roles, reason=None) -> None:
        self.server = {role.id for role in roles}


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

    async def test_level_up_swaps_the_old_reward_for_the_new_one(self) -> None:
        member = CachedMember({10, 99})
        guild = FakeGuild(self.roles, FakeMember(7, roles=[self.roles[10]]))

        await sync_member_roles(guild, member, 5, self.service)

        self.assertEqual(member.server, {20, 99})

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
