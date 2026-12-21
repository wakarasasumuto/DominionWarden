"""Tests for the live staff board (cogs/staff.py)."""
from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

import discord

from cogs.staff import BOARD_CHANNEL_KEY, BOARD_MESSAGE_KEY, StaffCog

BOARD_CHANNEL_ID = 500


class FakeDB:
    """Just the two settings methods the board uses."""

    def __init__(self) -> None:
        self.values: dict[tuple[int, str], int | None] = {}

    async def get_setting(self, guild_id: int, key: str) -> int | None:
        return self.values.get((guild_id, key))

    async def set_setting(self, guild_id: int, key: str, value: int | None) -> None:
        self.values[(guild_id, key)] = value


class FakePartial:
    def __init__(self, channel: "FakeChannel", message_id: int) -> None:
        self.channel, self.message_id = channel, message_id

    async def edit(self, embed: object = None) -> None:
        if self.channel.board_deleted:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown Message")
        self.channel.edits.append((self.message_id, embed))

    async def delete(self) -> None:
        self.channel.deleted.append(self.message_id)


class FakeChannel(discord.TextChannel):  # type: ignore[misc]
    id = property(lambda s: BOARD_CHANNEL_ID)
    name = property(lambda s: "staff-list")

    def __init__(self) -> None:  # no discord state needed
        self.sent: list[object] = []
        self.edits: list[tuple[int, object]] = []
        self.deleted: list[int] = []
        self.board_deleted = False
        self._next_id = 1000

    def permissions_for(self, member: object) -> SimpleNamespace:
        return SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)

    def get_partial_message(self, message_id: int) -> FakePartial:
        return FakePartial(self, message_id)

    async def send(self, embed: object = None) -> SimpleNamespace:
        self._next_id += 1
        self.sent.append(embed)
        return SimpleNamespace(id=self._next_id)


def member(uid: int, name: str, role_ids: list[int]) -> SimpleNamespace:
    return SimpleNamespace(id=uid, display_name=name, mention=f"<@{uid}>", bot=False, roles=[SimpleNamespace(id=r) for r in role_ids])


class StaffBoardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.channel = FakeChannel()
        self.members = [member(1, "Amy", [30])]
        self.guild = SimpleNamespace(
            id=1, name="Guild", icon=None, me=object(), chunked=True, members=self.members,
            get_role=lambda rid: SimpleNamespace(id=rid),
            get_channel=lambda cid: self.channel if cid == BOARD_CHANNEL_ID else None,
        )
        self.bot = SimpleNamespace(
            db=FakeDB(),
            settings=SimpleNamespace(tier_roles={"senior_moderator": frozenset({25}), "moderator": frozenset({30})}),
            get_guild=lambda gid: self.guild,
        )
        self.cog = StaffCog(self.bot)  # type: ignore[arg-type]

    async def _message_id(self) -> int | None:
        return await self.bot.db.get_setting(1, BOARD_MESSAGE_KEY)

    async def test_posts_once_then_edits_only_when_the_lineup_changes(self) -> None:
        self.assertTrue(await self.cog.set_board_channel(self.guild, self.channel))  # type: ignore[arg-type]
        self.assertEqual(len(self.channel.sent), 1)
        self.assertEqual(await self._message_id(), 1001)

        await self.cog.refresh_board(self.guild)  # type: ignore[arg-type]
        self.assertEqual(self.channel.edits, [])  # nothing changed -> no API call

        self.members.append(member(2, "Bob", [25]))  # Bob gets promoted into the team
        await self.cog.refresh_board(self.guild)  # type: ignore[arg-type]
        self.assertEqual(len(self.channel.edits), 1)
        message_id, embed = self.channel.edits[0]
        self.assertEqual(message_id, 1001)
        self.assertIn("<@2>", embed.description)  # type: ignore[attr-defined]
        self.assertEqual(len(self.channel.sent), 1)  # still the same single message

        self.members[1] = member(2, "Bob", [30])  # demotion: moves under Moderator
        await self.cog.refresh_board(self.guild)  # type: ignore[arg-type]
        self.assertEqual(len(self.channel.edits), 2)

    async def test_reposts_when_the_board_message_was_deleted(self) -> None:
        await self.cog.set_board_channel(self.guild, self.channel)  # type: ignore[arg-type]
        self.channel.board_deleted = True
        self.members.append(member(2, "Bob", [25]))
        self.assertTrue(await self.cog.refresh_board(self.guild))  # type: ignore[arg-type]
        self.assertEqual(len(self.channel.sent), 2)
        self.assertEqual(await self._message_id(), 1002)

    async def test_board_turns_itself_off_when_the_channel_is_gone(self) -> None:
        await self.cog.set_board_channel(self.guild, self.channel)  # type: ignore[arg-type]
        self.guild.get_channel = lambda cid: None
        self.assertFalse(await self.cog.refresh_board(self.guild))  # type: ignore[arg-type]
        self.assertIsNone(await self.bot.db.get_setting(1, BOARD_CHANNEL_KEY))
        self.assertIsNone(await self._message_id())

    async def test_turning_the_board_off_removes_its_message(self) -> None:
        await self.cog.set_board_channel(self.guild, self.channel)  # type: ignore[arg-type]
        self.assertTrue(await self.cog.set_board_channel(self.guild, None))  # type: ignore[arg-type]
        self.assertEqual(self.channel.deleted, [1001])
        self.assertIsNone(await self.bot.db.get_setting(1, BOARD_CHANNEL_KEY))
        self.assertIsNone(await self._message_id())
        self.assertFalse(await self.cog.refresh_board(self.guild))  # type: ignore[arg-type]

    async def test_a_burst_of_changes_is_one_refresh(self) -> None:
        calls: list[int] = []

        async def fake_refresh(guild: object, *, force: bool = False) -> bool:
            calls.append(1)
            return True

        self.cog.refresh_board = fake_refresh  # type: ignore[method-assign]
        for _ in range(5):
            self.cog.schedule_refresh(1, delay=0.01)
        await asyncio.sleep(0.1)
        self.assertEqual(len(calls), 1)
        self.cog.schedule_refresh(1, delay=0.01)  # a later change gets its own refresh
        await asyncio.sleep(0.1)
        self.assertEqual(len(calls), 2)

    async def test_only_staff_relevant_member_updates_trigger_a_refresh(self) -> None:
        scheduled: list[int] = []
        self.cog.schedule_refresh = lambda gid, delay=0: scheduled.append(gid)  # type: ignore[method-assign]
        guild = SimpleNamespace(id=1)

        async def update(roles_before: list[int], roles_after: list[int], name_before: str = "x", name_after: str = "x") -> None:
            before = SimpleNamespace(roles=[SimpleNamespace(id=r) for r in roles_before], display_name=name_before, guild=guild)
            after = SimpleNamespace(roles=[SimpleNamespace(id=r) for r in roles_after], display_name=name_after, guild=guild)
            await self.cog.on_member_update(before, after)  # type: ignore[arg-type]

        await update([99], [99, 98])  # unrelated role
        self.assertEqual(scheduled, [])
        await update([99], [99, 30])  # becomes a moderator
        self.assertEqual(scheduled, [1])
        await update([30], [25])  # promotion
        self.assertEqual(scheduled, [1, 1])
        await update([99], [99], "old", "new")  # a non-staff nickname change
        self.assertEqual(scheduled, [1, 1])
        await update([30], [30], "old", "new")  # a staff rename changes the sort order
        self.assertEqual(scheduled, [1, 1, 1])

    async def test_deleting_the_board_message_triggers_a_repost(self) -> None:
        scheduled: list[int] = []
        self.cog.schedule_refresh = lambda gid, delay=0: scheduled.append(gid)  # type: ignore[method-assign]
        await self.cog.set_board_channel(self.guild, self.channel)  # type: ignore[arg-type]
        await self.cog._board_message_deleted(1, {4242})  # some other message
        self.assertEqual(scheduled, [])
        await self.cog._board_message_deleted(1, {4242, 1001})  # e.g. a /purge that included the board
        self.assertEqual(scheduled, [1])
        self.assertIsNone(await self._message_id())


if __name__ == "__main__":
    unittest.main()
