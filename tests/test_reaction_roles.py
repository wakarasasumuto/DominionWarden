"""Reaction roles: validation, storage and what happens when a member clicks a button."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import discord  # noqa: E402

from core.errors import ModerationError  # noqa: E402
from core.permissions import PermissionManager  # noqa: E402
from core.reaction_role_ui import Builder, panel_view, toggle_role  # noqa: E402
from core.reaction_roles import (  # noqa: E402
    Panel, ReactionRoleStore, RoleButton, parse_color, parse_emoji, parse_message_id,
)
from database.manager import Database  # noqa: E402
from tests.test_core import make_settings  # noqa: E402


class Role:
    managed = False

    def __init__(self, rid, guild=None, position=1, **perms):
        self.id, self.guild, self.position, self.mention = rid, guild, position, f"<@&{rid}>"
        self.permissions = discord.Permissions(**perms)

    def is_default(self):
        return False

    def __ge__(self, other):
        return self.position >= other.position


class ParsingTests(unittest.TestCase):
    def test_inputs(self):
        self.assertEqual(parse_color("#ff0000"), 0xFF0000)
        self.assertEqual(parse_emoji("🎮"), "🎮")
        self.assertEqual(parse_message_id("https://discord.com/channels/1/2/123456789012345678"), 123456789012345678)
        for func, bad in ((parse_color, "red"), (parse_emoji, ":smile:"), (parse_message_id, "hello")):
            with self.assertRaises(ModerationError):
                func(bad)


class ClickTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        await self.db.connect()
        settings = make_settings(Path(self.tmp.name))
        self.bot = SimpleNamespace(db=self.db, permissions=PermissionManager(self.db, settings))
        self.guild = SimpleNamespace(id=1, me=SimpleNamespace(top_role=Role(999, position=10)))
        self.roles = {i: Role(i, self.guild) for i in (100, 101)}
        self.roles[30] = Role(30, self.guild)  # the moderator rank
        self.roles[102] = Role(102, self.guild, ban_members=True)
        self.guild.get_role = self.roles.get

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def click(self, role_id, mode="toggle", owned=()):
        panel = Panel(mode=mode, buttons=[RoleButton(i, str(i)) for i in (100, 101, 102, 30)])
        await ReactionRoleStore(self.db).save(555, 1, 2, panel, 9)

        class Member(discord.Member):  # type: ignore[misc]
            id = property(lambda s: 7)
            roles = property(lambda s: [self.roles[i] for i in owned])

            def __init__(s):
                s.add_roles, s.remove_roles = AsyncMock(), AsyncMock()

            def get_role(s, rid):
                return self.roles[rid] if rid in owned else None

        member = Member()
        self.guild.fetch_member = AsyncMock(return_value=member)
        interaction = SimpleNamespace(guild=self.guild, user=member, message=SimpleNamespace(id=555))
        return await toggle_role(self.bot, interaction, role_id), member

    async def test_modes(self):
        _, m = await self.click(100)
        m.add_roles.assert_awaited_once()
        _, m = await self.click(100, owned=(100,))
        m.remove_roles.assert_awaited_once()
        _, m = await self.click(100, mode="add", owned=(100,))
        m.remove_roles.assert_not_awaited()
        _, m = await self.click(101, mode="single", owned=(100,))
        self.assertEqual(m.remove_roles.await_args.args, (self.roles[100],))

    async def test_staff_and_dangerous_roles_are_refused(self):
        for role_id in (30, 102):
            with self.assertRaises(ModerationError):
                await self.click(role_id)


class BuilderTests(unittest.IsolatedAsyncioTestCase):
    async def test_layout_fits_discord_limits(self):
        panels = [Panel(buttons=[RoleButton(i, "x" * 80) for i in range(1, 26)]) for _ in range(3)]
        builder = Builder(SimpleNamespace(), 1, SimpleNamespace(id=2), panels)
        self.assertLessEqual(len(builder.to_components()), 5)
        self.assertLessEqual(len(builder.content()), 2000)
        self.assertEqual(len(panel_view(panels[0]).children), 25)
        self.assertEqual(Panel.from_json(panels[0].to_json()), panels[0])


if __name__ == "__main__":
    unittest.main()
