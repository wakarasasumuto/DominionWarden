"""Offline tests: run with  python -m unittest discover -s tests -v

They cover everything that doesn't need a live Discord connection: duration parsing,
the database/case layer, the permission resolution and that every cog loads and
registers valid slash commands.
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import discord  # noqa: E402

from config import PERMISSION_KEYS, Settings  # noqa: E402
from core.cases import Action, CaseService  # noqa: E402
from core.errors import ModerationError  # noqa: E402
from core.permissions import PermissionManager  # noqa: E402
from database.manager import Database  # noqa: E402
from utils.duration import format_duration, is_permanent, parse_duration  # noqa: E402


def make_settings(tmp: Path, **overrides) -> Settings:
    base = dict(
        token="x", client_id=1, dev_guild_ids=frozenset(), owner_id=999, log_channel_id=None,
        database_path=tmp / "t.db", timezone=ZoneInfo("UTC"), log_level="INFO", sync_commands=False,
        guild_owner_bypass=True, public_replies=True, evidence_dir=tmp / 'evidence',
        tier_roles={
            "head_admin": frozenset({10}), "administrator": frozenset({20}), "senior_moderator": frozenset({25}),
            "moderator": frozenset({30}), "trial_moderator": frozenset({40}),
        },
    )
    base.update(overrides)
    return Settings(**base)


def fake_member(user_id: int, role_ids: list[int], guild_id: int = 1, owner_id: int = 5):
    m = SimpleNamespace(id=user_id, roles=[SimpleNamespace(id=r) for r in role_ids],
                        guild=SimpleNamespace(id=guild_id, owner_id=owner_id))
    return m


class DurationTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_duration("10s"), 10)
        self.assertEqual(parse_duration("5m"), 300)
        self.assertEqual(parse_duration("1d12h"), 129600)
        self.assertEqual(parse_duration("28d"), 28 * 86400)
        self.assertEqual(parse_duration("0s", allow_zero=True), 0)

    def test_invalid(self):
        for bad in ("", "abc", "10", "5x", "-5m", "1h30", "m5"):
            with self.assertRaises(ModerationError, msg=bad):
                parse_duration(bad)
        with self.assertRaises(ModerationError):
            parse_duration("0s")

    def test_stack_mute(self):
        from utils.duration import stack_mute
        cap = 28 * 86400
        now = 1_000_000
        self.assertEqual(stack_mute(now, now + 600, 300, max_seconds=cap), (900, 300))  # 10m left + 5m = 15m
        self.assertEqual(stack_mute(now, None, 300, max_seconds=cap), (300, 0))  # nothing running
        self.assertEqual(stack_mute(now, now - 5, 300, max_seconds=cap), (300, 0))  # already ended
        with self.assertRaises(ModerationError):
            stack_mute(now, now + 27 * 86400, 2 * 86400, max_seconds=cap)

    def test_helpers(self):
        self.assertTrue(is_permanent("Permanent"))
        self.assertFalse(is_permanent("1d"))
        self.assertEqual(format_duration(93784), "1 day, 2 hours, 3 minutes, 4 seconds")


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        await self.db.connect()
        self.cases = CaseService(self.db)

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def test_sequential_ids_per_guild(self):
        a = await self.cases.create(guild_id=1, action=Action.WARN, moderator_id=1, target_id=2, reason="a")
        b = await self.cases.create(guild_id=1, action=Action.KICK, moderator_id=1, target_id=2, reason="b")
        c = await self.cases.create(guild_id=2, action=Action.WARN, moderator_id=1, target_id=2, reason="c")
        self.assertEqual((a.case_id, b.case_id, c.case_id), (1, 2, 1))

    async def test_concurrent_creation_has_no_duplicates(self):
        made = await asyncio.gather(*[
            self.cases.create(guild_id=1, action=Action.WARN, moderator_id=1, target_id=2, reason=str(i))
            for i in range(40)
        ])
        self.assertEqual(sorted(c.case_id for c in made), list(range(1, 41)))

    async def test_ids_not_reused_after_delete(self):
        a = await self.cases.create(guild_id=1, action=Action.KICK, moderator_id=1, target_id=2, reason="a")
        await self.cases.delete(1, a.case_id, actor_id=9)
        b = await self.cases.create(guild_id=1, action=Action.KICK, moderator_id=1, target_id=2, reason="b")
        self.assertEqual(b.case_id, 2)
        audit = await self.db.fetchall("SELECT action FROM case_audit WHERE guild_id = 1")
        self.assertEqual([r["action"] for r in audit], ["delete"])

    async def test_persistence_across_restart(self):
        await self.cases.create(guild_id=1, action=Action.BAN, moderator_id=1, target_id=2, reason="x", metadata={"k": 1})
        await self.db.close()
        db2 = Database(Path(self.tmp.name) / "t.db")
        await db2.connect()
        got = await CaseService(db2).get(1, 1)
        self.assertEqual((got.reason, got.metadata), ("x", {"k": 1}))
        await db2.close()
        self.db = Database(Path(self.tmp.name) / "t.db")
        await self.db.connect()

    async def test_transaction_rolls_back(self):
        with self.assertRaises(RuntimeError):
            async with self.db.transaction() as tx:
                await self.cases._create(tx, guild_id=1, action="warn", moderator_id=1, target_id=2,
                                         reason="r", expires_at=None, metadata=None)
                raise RuntimeError("boom")
        self.assertIsNone(await self.cases.get(1, 1))
        nxt = await self.cases.create(guild_id=1, action=Action.WARN, moderator_id=1, target_id=2, reason="r")
        self.assertEqual(nxt.case_id, 1)  # counter rolled back too

    async def test_mute_lifecycle(self):
        exp = int(time.time()) - 5
        m = await self.cases.record_mute(guild_id=1, target_id=2, moderator_id=3, reason="spam", expires_at=exp)
        self.assertIsNotNone(await self.cases.get_active_mute(1, 2))
        self.assertEqual([x.case_id for x in await self.cases.due_mutes(int(time.time()))], [m.case_id])
        # a newer mute supersedes the old one
        m2 = await self.cases.record_mute(guild_id=1, target_id=2, moderator_id=3, reason="again", expires_at=None)
        self.assertFalse((await self.cases.get(1, m.case_id)).active)
        self.assertEqual(len(await self.cases.permanent_mutes()), 1)
        # scheduler-style unmute only applies to the mute it saw
        self.assertIsNone(await self.cases.record_unmute(guild_id=1, target_id=2, moderator_id=0, reason="auto", only_if_case=m.case_id))
        u = await self.cases.record_unmute(guild_id=1, target_id=2, moderator_id=0, reason="auto", only_if_case=m2.case_id)
        self.assertEqual(u.action, "unmute")
        self.assertIsNone(await self.cases.get_active_mute(1, 2))
        self.assertFalse((await self.cases.get(1, m2.case_id)).active)

    async def test_active_mute_cannot_be_deleted(self):
        m = await self.cases.record_mute(guild_id=1, target_id=2, moderator_id=3, reason="x", expires_at=None)
        with self.assertRaises(ModerationError):
            await self.cases.delete(1, m.case_id, actor_id=9)

    async def test_warning_management(self):
        w1 = await self.cases.create(guild_id=1, action=Action.WARN, moderator_id=1, target_id=2, reason="one")
        await self.cases.create(guild_id=1, action=Action.WARN, moderator_id=1, target_id=2, reason="two")
        await self.cases.create(guild_id=1, action=Action.KICK, moderator_id=1, target_id=2, reason="kick")
        self.assertEqual(await self.cases.count_active_warnings(1, 2), 2)
        await self.cases.set_active(1, w1.case_id, False, actor_id=9)
        self.assertEqual(await self.cases.count_active_warnings(1, 2), 1)
        with self.assertRaises(ModerationError):
            await self.cases.set_active(1, w1.case_id, False, actor_id=9)
        cleared = await self.cases.revoke_all_warnings(1, 2, actor_id=9)
        self.assertEqual(len(cleared), 1)
        self.assertEqual(await self.cases.count_active_warnings(1, 2), 0)
        history = await self.cases.for_target(1, 2)
        self.assertEqual(len(history), 3)  # nothing is lost
        old, case = await self.cases.update_reason(1, w1.case_id, "edited", actor_id=9)
        self.assertEqual((old, case.reason), ("one", "edited"))
        with self.assertRaises(ModerationError):
            await self.cases.set_active(1, 3, True, actor_id=9)  # kick case

    async def test_unban_lifts_ban_cases(self):
        b = await self.cases.create(guild_id=1, action=Action.BAN, moderator_id=1, target_id=2, reason="x")
        await self.cases.record_unban(guild_id=1, target_id=2, moderator_id=1, reason="appeal")
        self.assertFalse((await self.cases.get(1, b.case_id)).active)

    async def test_log_channel_setting(self):
        self.assertIsNone(await self.db.get_log_channel(1))
        await self.db.set_log_channel(1, 123)
        await self.db.set_log_channel(1, 456)
        self.assertEqual(await self.db.get_log_channel(1), 456)

    async def test_permissions(self):
        pm = PermissionManager(self.db, make_settings(Path(self.tmp.name)))
        orig = discord.Member
        # has_permission needs isinstance(member, discord.Member) -> use a tiny subclass shim
        class M(discord.Member):  # type: ignore[misc]
            def __init__(self, ns): self._ns = ns
            id = property(lambda s: s._ns.id)
            roles = property(lambda s: s._ns.roles)
            guild = property(lambda s: s._ns.guild)
        owner = M(fake_member(999, []))
        server_owner = M(fake_member(5, []))
        head, admin, mod, trial, nobody = (M(fake_member(i, [r])) for i, r in ((11, 10), (21, 20), (31, 30), (41, 40), (51, 99)))
        for key in PERMISSION_KEYS:
            self.assertTrue(await pm.has_permission(owner, key))
            self.assertTrue(await pm.has_permission(server_owner, key))
            self.assertTrue(await pm.has_permission(head, key))
            self.assertFalse(await pm.has_permission(nobody, key))
        self.assertTrue(await pm.has_permission(admin, "ban"))
        self.assertFalse(await pm.has_permission(admin, "config"))
        self.assertFalse(await pm.has_permission(mod, "ban"))
        self.assertTrue(await pm.has_permission(mod, "mute"))
        self.assertTrue(await pm.has_permission(trial, "warn"))
        self.assertTrue(await pm.has_permission(trial, "purge"))
        self.assertFalse(await pm.has_permission(trial, "kick"))
        self.assertFalse(await pm.has_permission(trial, "modlogs.delete"))
        # runtime grants
        self.assertFalse(await pm.has_permission(trial, "kick"))
        self.assertTrue(await pm.grant(1, "kick", 40))
        self.assertFalse(await pm.grant(1, "kick", 40))
        self.assertTrue(await pm.has_permission(trial, "kick"))
        self.assertTrue(await pm.revoke(1, "kick", 40))
        self.assertFalse(await pm.has_permission(trial, "kick"))
        with self.assertRaises(ValueError):
            await pm.has_permission(owner, "nonsense")


class EvidenceAndSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        await self.db.connect()

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def test_evidence_roundtrip_and_delete(self):
        from core.evidence import EvidenceService, PendingEvidence, to_files
        svc = EvidenceService(self.db, Path(self.tmp.name) / "evidence")
        items = [PendingEvidence("evidence-1.png", "image/png", b"abc"), PendingEvidence("evidence-2.jpg", "image/jpeg", b"defg")]
        await svc.save(1, 7, items)
        loaded = await svc.load(1, 7)
        self.assertEqual([(e.filename, e.data) for e in loaded], [("evidence-1.png", b"abc"), ("evidence-2.jpg", b"defg")])
        self.assertEqual(len(to_files(loaded)), 2)
        await svc.delete_for_case(1, 7)
        self.assertEqual(await svc.load(1, 7), [])
        self.assertEqual(list((Path(self.tmp.name) / "evidence" / "1").glob("*")), [])

    async def test_evidence_rejects_non_images(self):
        from core.evidence import EvidenceService
        bad = SimpleNamespace(content_type="application/pdf", size=10)
        with self.assertRaises(ModerationError):
            await EvidenceService.collect([bad])
        big = SimpleNamespace(content_type="image/png", size=9 * 1024 * 1024)
        with self.assertRaises(ModerationError):
            await EvidenceService.collect([big])

    async def test_guild_settings(self):
        self.assertIsNone(await self.db.get_setting(1, "log.messages"))
        await self.db.set_setting(1, "log.messages", 55)
        self.assertEqual(await self.db.get_setting(1, "log.messages"), 55)
        await self.db.set_setting(1, "log.messages", None)
        self.assertIsNone(await self.db.get_setting(1, "log.messages"))
        # survives a fresh connection (cache is not the source of truth)
        await self.db.set_setting(2, "log.members", 9)
        await self.db.close()
        db2 = Database(Path(self.tmp.name) / "t.db"); await db2.connect()
        self.assertEqual(await db2.get_setting(2, "log.members"), 9)
        await db2.close()
        self.db = Database(Path(self.tmp.name) / "t.db"); await self.db.connect()

    def test_embeds_with_avatars_and_evidence(self):
        from core.cases import Case
        from utils import embeds
        user = SimpleNamespace(id=42, name="akash", display_name="Akash", display_avatar=SimpleNamespace(url="https://cdn/x.png"))
        mod = SimpleNamespace(id=7, name="riya", display_name="Riya", display_avatar=SimpleNamespace(url="https://cdn/y.png"))
        case = Case(1, 3, 42, 7, "warn", "spam", int(time.time()), None, True, {})
        e = embeds.case_embed(case, target=user, moderator=mod, evidence_url="attachment://evidence-1.png", evidence_count=2)
        self.assertEqual(e.thumbnail.url, "https://cdn/x.png")
        self.assertEqual(e.author.name, "Riya")
        self.assertEqual(e.image.url, "attachment://evidence-1.png")
        r = embeds.action_result_embed(case, target=user, moderator=mod, dm_sent=True, logged=True)
        self.assertIn("Case #3", r.title)
        self.assertTrue(any(f.name == "Member" for f in r.fields))


class CogLoadingTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_extensions_load_and_register_commands(self):
        from bot import EXTENSIONS, ModBot

        with tempfile.TemporaryDirectory() as tmp:
            bot = ModBot(make_settings(Path(tmp)))
            for ext in EXTENSIONS:
                await bot.load_extension(ext)
            names = {c.qualified_name for c in bot.tree.walk_commands()}
            expected = {"ban", "kick", "unban", "mute", "unmute", "softban", "purge", "slowmode", "warn",
                        "warnings", "modlogs", "case", "config punishmentlog", "config grant", "config revoke",
                        "config permissions", "config view", "logs messages", "logs members", "logs status", "logs server", "logs bot",
                        "channel appeals", "ticket panel", "ticket list", "ticket stats", "ticket forceclose",
                        "ticket log", "ticket category", "ticket discord", "ticket ingame", "ticket staffreport", "staff",
                        "feedback setup", "feedback disable", "feedback queue", "feedback view", "feedback info", "feedback list",
                        "feedback queue", "feedback reopen", "feedback reviewlogs", "help"}
            self.assertEqual(expected - names, set())
            # every command must be guild-only and guarded by a permission check
            for cmd in bot.tree.walk_commands():
                if isinstance(cmd, discord.app_commands.Command):
                    self.assertTrue(cmd.checks, f"/{cmd.qualified_name} has no permission check")
            await bot.close()


class AppealTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from core.appeals import AppealService
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        await self.db.connect()
        self.cases = CaseService(self.db)
        self.appeals = AppealService(self.db)

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def _make(self, user_id=2, kind="ban", case_id=1):
        return await self.appeals.create(
            guild_id=1, user_id=user_id, case_id=case_id, kind=kind, answers={"story": "a", "why": "b", "extra": ""}
        )

    async def test_create_and_roundtrip(self):
        a = await self._make()
        got = await self.appeals.get(a.id)
        self.assertEqual((got.status, got.kind, got.answers["why"]), ("pending", "ban", "b"))
        await self.appeals.set_message(a.id, 10, 20)
        got = await self.appeals.get(a.id)
        self.assertEqual((got.channel_id, got.message_id), (10, 20))

    async def test_only_one_pending_appeal(self):
        await self._make()
        with self.assertRaises(ModerationError):
            await self._make()
        await self._make(user_id=3)  # other members are unaffected
        await self._make_other_guild()

    async def _make_other_guild(self):
        await self.appeals.create(guild_id=2, user_id=2, case_id=1, kind="ban", answers={})

    async def test_concurrent_submissions_create_one_appeal(self):
        results = await asyncio.gather(*[self._make() for _ in range(5)], return_exceptions=True)
        self.assertEqual(sum(1 for r in results if not isinstance(r, Exception)), 1)

    async def test_denied_appeal_is_final_for_that_punishment_only(self):
        a = await self._make(case_id=1)
        await self.appeals.decide(a.id, "denied", decided_by=9, note="no")
        with self.assertRaises(ModerationError) as ctx:
            await self._make(case_id=1)
        self.assertIn("can't be appealed again", ctx.exception.message)
        with self.assertRaises(ModerationError):
            await self.appeals.check(1, 2, 1)
        # no waiting period: a newer punishment (new case) can be appealed right away
        await self.appeals.check(1, 2, 7)
        await self._make(case_id=7)

    async def test_denial_does_not_affect_other_members_or_guilds(self):
        a = await self._make(case_id=1)
        await self.appeals.decide(a.id, "denied", decided_by=9, note=None)
        await self._make(user_id=3, case_id=1)
        await self.appeals.create(guild_id=2, user_id=2, case_id=1, kind="ban", answers={})

    async def test_accepted_appeal_has_no_restriction(self):
        a = await self._make()
        await self.appeals.decide(a.id, "accepted", decided_by=9, note=None)
        await self.appeals.check(1, 2, 1)
        await self._make(case_id=5)

    async def test_decide_only_once(self):
        a = await self._make()
        await self.appeals.decide(a.id, "accepted", decided_by=9, note=None)
        with self.assertRaises(ModerationError):
            await self.appeals.decide(a.id, "denied", decided_by=8, note=None)
        with self.assertRaises(ModerationError):
            await self.appeals.decide(999, "denied", decided_by=8, note=None)
        self.assertEqual((await self.appeals.get(a.id)).decided_by, 9)

    async def test_cancel_removes_only_pending(self):
        a = await self._make()
        await self.appeals.cancel(a.id)
        self.assertIsNone(await self.appeals.get(a.id))
        await self._make()  # can try again
        b = await self.appeals.pending(1, 2)
        await self.appeals.decide(b.id, "denied", decided_by=9, note=None)
        await self.appeals.cancel(b.id)  # decided appeals are history, never deleted
        self.assertIsNotNone(await self.appeals.get(b.id))

    async def test_overdue_lists_only_old_pending_appeals(self):
        from core.appeals import AppealService
        svc = AppealService(self.db, auto_deny_seconds=12 * 3600)
        old, fresh, answered = await self._make(2), await self._make(3), await self._make(4)
        await svc.decide(answered.id, "accepted", decided_by=9, note=None)
        long_ago = int(time.time()) - 13 * 3600
        for a in (old, answered):
            await self.db.execute("UPDATE appeals SET created_at = ? WHERE id = ?", (long_ago, a.id))
        await self.db.execute("UPDATE appeals SET created_at = ? WHERE id = ?", (int(time.time()) - 11 * 3600, fresh.id))
        self.assertEqual([a.id for a in await svc.overdue()], [old.id])  # not the fresh one, not the answered one

    async def test_find_punishment(self):
        from core.appeal_ui import find_punishment
        bot = SimpleNamespace(cases=self.cases)
        banned = {"yes": True}

        async def fetch_ban(obj):
            if not banned["yes"]:
                raise discord.NotFound(SimpleNamespace(status=404, reason="x"), "Unknown Ban")
            return SimpleNamespace()

        guild = SimpleNamespace(id=1, fetch_ban=fetch_ban)
        with self.assertRaises(ModerationError):  # no record at all
            await find_punishment(bot, guild, 2, "ban")
        ban = await self.cases.create(guild_id=1, action=Action.BAN, moderator_id=7, target_id=2, reason="x")
        self.assertEqual((await find_punishment(bot, guild, 2, "ban")).case_id, ban.case_id)
        banned["yes"] = False  # unbanned outside the bot
        with self.assertRaises(ModerationError):
            await find_punishment(bot, guild, 2, "ban")

        with self.assertRaises(ModerationError):
            await find_punishment(bot, guild, 2, "mute")
        mute = await self.cases.record_mute(guild_id=1, target_id=2, moderator_id=7, reason="m", expires_at=int(time.time()) + 600)
        self.assertEqual((await find_punishment(bot, guild, 2, "mute")).case_id, mute.case_id)
        await self.cases.record_mute(guild_id=1, target_id=3, moderator_id=7, reason="old", expires_at=int(time.time()) - 5)
        with self.assertRaises(ModerationError):  # expired
            await find_punishment(bot, guild, 3, "mute")

    def test_button_custom_ids_round_trip(self):
        from core.appeal_ui import AppealReviewButton, AppealStartButton
        start = AppealStartButton(123456789012345678, "mute")
        m = AppealStartButton.__discord_ui_compiled_template__.fullmatch(start.item.custom_id)
        self.assertEqual((m["guild"], m["kind"]), ("123456789012345678", "mute"))
        for action in ("accept", "deny", "log"):
            btn = AppealReviewButton(action, 42)
            m = AppealReviewButton.__discord_ui_compiled_template__.fullmatch(btn.item.custom_id)
            self.assertEqual((m["action"], m["id"]), (action, "42"))
            self.assertLessEqual(len(btn.item.custom_id), 100)
        self.assertIsNone(AppealStartButton.__discord_ui_compiled_template__.fullmatch("appeal:start:1:kick"))

    def test_review_view_disables_decision_buttons_after_decision(self):
        from core.appeal_ui import review_view
        pending = {b.item.custom_id.split(":")[2]: b.item.disabled for b in review_view(1).children}
        decided = {b.item.custom_id.split(":")[2]: b.item.disabled for b in review_view(1, decided=True).children}
        self.assertEqual(pending, {"accept": False, "deny": False, "log": False})
        self.assertEqual(decided, {"accept": True, "deny": True, "log": False})

    def test_embeds(self):
        from core.appeals import Appeal
        from core.cases import Case
        from utils import embeds
        user = SimpleNamespace(id=2, name="u", display_name="U", display_avatar=SimpleNamespace(url="https://cdn/u.png"))
        case = Case(1, 8, 2, 7, "mute", "spam " * 100, int(time.time()), int(time.time()) + 3600, True, {})
        long = "x" * 1000
        appeal = Appeal(5, 1, 2, 8, "mute", {"story": long, "why": long, "extra": "y" * 500}, "pending", None, None, int(time.time()))
        e = embeds.appeal_embed(appeal, case, user=user)
        self.assertIn("Appeal #5", e.title)
        self.assertLess(len(e), 6000)
        self.assertEqual(e.thumbnail.url, "https://cdn/u.png")
        self.assertTrue(any(f.name == "Duration" for f in e.fields))
        appeal.status, appeal.decided_by, appeal.decided_at, appeal.decision_note = "denied", 9, int(time.time()), "not yet"
        e = embeds.appeal_embed(appeal, None, user=None)  # punishment case deleted, user unknown
        self.assertTrue(any(f.name == "Staff note" for f in e.fields))
        self.assertLess(len(e), 6000)
        guild = SimpleNamespace(name="G", icon=None)
        dm = embeds.appeal_result_dm(guild, appeal, accepted=False, note="not yet")
        self.assertTrue(any(f.name == "Appealing again" for f in dm.fields))
        dm = embeds.appeal_result_dm(guild, appeal, accepted=True, note=None)
        self.assertFalse(any(f.name == "Appealing again" for f in dm.fields))
        self.assertIn("accepted", dm.title)

    def test_dm_footer_points_to_button(self):
        from utils import embeds
        guild = SimpleNamespace(name="G", icon=None)
        with_btn = embeds.dm_embed(guild, "ban", "r", appealable=True)
        without = embeds.dm_embed(guild, "ban", "r")
        self.assertIn("Appeal button", with_btn.footer.text)
        self.assertNotIn("Appeal button", without.footer.text or "")

    async def test_appeals_permission_tiers(self):
        pm = PermissionManager(self.db, make_settings(Path(self.tmp.name)))

        class M(discord.Member):  # type: ignore[misc]
            def __init__(self, ns): self._ns = ns
            id = property(lambda s: s._ns.id)
            roles = property(lambda s: s._ns.roles)
            guild = property(lambda s: s._ns.guild)
        admin, mod, trial = (M(fake_member(i, [r])) for i, r in ((21, 20), (31, 30), (41, 40)))
        self.assertTrue(await pm.has_permission(admin, "appeals"))
        self.assertTrue(await pm.has_permission(mod, "appeals"))
        self.assertFalse(await pm.has_permission(trial, "appeals"))
        # moderators may answer mute appeals but not accept ban appeals (no "unban")
        self.assertTrue(await pm.has_permission(mod, "unmute"))
        self.assertFalse(await pm.has_permission(mod, "unban"))

    async def test_dynamic_items_registered_on_load(self):
        from bot import ModBot
        with tempfile.TemporaryDirectory() as tmp:
            bot = ModBot(make_settings(Path(tmp)))
            await bot.load_extension("cogs.appeals")
            self.assertEqual(len(bot._connection._view_store._dynamic_items), 2)
            await bot.close()


class AppealDecisionFlowTests(unittest.IsolatedAsyncioTestCase):
    """execute_decision against fake Discord objects and a real database."""

    async def asyncSetUp(self):
        from unittest.mock import AsyncMock, MagicMock
        from bot import ModBot
        self.AsyncMock, self.MagicMock = AsyncMock, MagicMock
        self.tmp = tempfile.TemporaryDirectory()
        self.bot = ModBot(make_settings(Path(self.tmp.name)))  # owner_id=999 passes every permission check
        await self.bot.db.connect()

        self.edited = []
        partial = SimpleNamespace(edit=AsyncMock(side_effect=lambda **kw: self.edited.append(kw)))
        self.channel = SimpleNamespace(id=50, get_partial_message=lambda mid: partial)
        self.unbanned, self.timeouts = [], []
        banned = {"yes": True}
        self.banned = banned

        async def fetch_ban(obj):
            if not banned["yes"]:
                raise discord.NotFound(SimpleNamespace(status=404, reason="x"), "Unknown Ban")
            return SimpleNamespace(user=SimpleNamespace(id=obj.id))

        async def unban(user, reason=None):
            self.unbanned.append(user.id)
            banned["yes"] = False

        async def timeout(until, reason=None):
            self.timeouts.append(until)

        self.member = SimpleNamespace(id=2, is_timed_out=lambda: True, timeout=timeout)
        perms = SimpleNamespace(ban_members=True, moderate_members=True)
        self.guild = SimpleNamespace(
            id=1, name="G", icon=None, me=SimpleNamespace(id=1000, guild_permissions=perms),
            fetch_ban=fetch_ban, unban=unban, get_member=lambda uid: self.member,
            get_channel_or_thread=lambda cid: self.channel,
        )
        self.reviewer = SimpleNamespace(id=999, name="rev", display_name="Rev", roles=[], guild=self.guild)
        self.interaction = SimpleNamespace(guild=self.guild, user=self.reviewer, extras={})
        self.dms = []
        self.user = SimpleNamespace(id=2, name="u", display_name="U", bot=False,
                                    display_avatar=SimpleNamespace(url="https://cdn/u.png"),
                                    send=AsyncMock(side_effect=lambda **kw: self.dms.append(kw) or SimpleNamespace()))
        self.bot.get_user = lambda uid: self.user if uid == 2 else None

    async def asyncTearDown(self):
        await self.bot.close()
        self.tmp.cleanup()

    async def _appeal(self, kind, case):
        a = await self.bot.appeals.create(guild_id=1, user_id=2, case_id=case.case_id, kind=kind, answers={"story": "s", "why": "w"})
        await self.bot.appeals.set_message(a.id, 50, 60)
        return a

    async def test_accept_ban_unbans_and_records(self):
        from core.appeal_ui import execute_decision
        ban = await self.bot.cases.create(guild_id=1, action=Action.BAN, moderator_id=7, target_id=2, reason="spam")
        a = await self._appeal("ban", ban)
        embed = await execute_decision(self.bot, self.interaction, self.guild, a.id, True, " welcome back ")
        self.assertEqual(self.unbanned, [2])
        self.assertEqual((await self.bot.appeals.get(a.id)).status, "accepted")
        self.assertFalse((await self.bot.cases.get(1, ban.case_id)).active)  # ban case lifted
        history = [c.action for c in await self.bot.cases.for_target(1, 2)]
        self.assertEqual(history, ["unban", "ban"])
        self.assertEqual(len(self.dms), 1)
        self.assertIn("accepted", self.dms[0]["embed"].title)
        self.assertEqual(self.edited[0]["view"].children[0].item.disabled, True)  # Accept greyed out
        self.assertIn("lifted", embed.description)
        with self.assertRaises(ModerationError):  # second click
            await execute_decision(self.bot, self.interaction, self.guild, a.id, False, "")

    async def test_accept_mute_removes_timeout(self):
        from core.appeal_ui import execute_decision
        mute = await self.bot.cases.record_mute(guild_id=1, target_id=2, moderator_id=7, reason="m", expires_at=None)
        a = await self._appeal("mute", mute)
        await execute_decision(self.bot, self.interaction, self.guild, a.id, True, "")
        self.assertEqual(self.timeouts, [None])
        self.assertIsNone(await self.bot.cases.get_active_mute(1, 2))
        self.assertEqual((await self.bot.appeals.get(a.id)).status, "accepted")

    async def test_deny_is_final_and_keeps_punishment(self):
        from core.appeal_ui import execute_decision
        ban = await self.bot.cases.create(guild_id=1, action=Action.BAN, moderator_id=7, target_id=2, reason="spam")
        a = await self._appeal("ban", ban)
        embed = await execute_decision(self.bot, self.interaction, self.guild, a.id, False, "not yet")
        self.assertEqual(self.unbanned, [])
        self.assertTrue((await self.bot.cases.get(1, ban.case_id)).active)
        dm = self.dms[0]["embed"]
        self.assertIn("denied", dm.title)
        self.assertTrue(any(f.name == "Appealing again" for f in dm.fields))
        self.assertIn("can't appeal this ban again", embed.description)
        with self.assertRaises(ModerationError):
            await self.bot.appeals.check(1, 2, ban.case_id)
        await self.bot.appeals.check(1, 2, ban.case_id + 1)  # a newer punishment is fine

    async def test_accept_when_already_unbanned(self):
        from core.appeal_ui import execute_decision
        ban = await self.bot.cases.create(guild_id=1, action=Action.BAN, moderator_id=7, target_id=2, reason="spam")
        a = await self._appeal("ban", ban)
        self.banned["yes"] = False  # a moderator used /unban in the meantime
        embed = await execute_decision(self.bot, self.interaction, self.guild, a.id, True, "")
        self.assertEqual(self.unbanned, [])
        self.assertIn("already", embed.description)
        self.assertEqual((await self.bot.appeals.get(a.id)).status, "accepted")

    async def test_decision_needs_permissions(self):
        from core.appeal_ui import execute_decision
        ban = await self.bot.cases.create(guild_id=1, action=Action.BAN, moderator_id=7, target_id=2, reason="spam")
        a = await self._appeal("ban", ban)

        class M(discord.Member):  # type: ignore[misc]
            def __init__(self): pass
            id = property(lambda s: 31)
            roles = property(lambda s: [SimpleNamespace(id=30)])  # moderator tier
            guild = property(lambda s: SimpleNamespace(id=1, owner_id=5))
        mod_interaction = SimpleNamespace(guild=self.guild, user=M(), extras={})
        with self.assertRaises(ModerationError):  # moderators can't unban, so can't accept a ban appeal
            await execute_decision(self.bot, mod_interaction, self.guild, a.id, True, "")
        self.assertEqual((await self.bot.appeals.get(a.id)).status, "pending")
        await execute_decision(self.bot, mod_interaction, self.guild, a.id, False, "")  # but may deny it
        self.assertEqual((await self.bot.appeals.get(a.id)).status, "denied")


    # ── automatic denial ─────────────────────────────────────────────
    async def _overdue_ban_appeal(self):
        ban = await self.bot.cases.create(guild_id=1, action=Action.BAN, moderator_id=7, target_id=2, reason="spam")
        a = await self._appeal("ban", ban)
        await self.db_execute_backdate(a.id, 13 * 3600)
        self.bot._connection.user = SimpleNamespace(id=1000)  # the bot's own account
        self.bot.get_guild = lambda gid: self.guild if gid == 1 else None
        return ban, a

    async def db_execute_backdate(self, appeal_id, seconds):
        await self.bot.db.execute("UPDATE appeals SET created_at = ? WHERE id = ?", (int(time.time()) - seconds, appeal_id))

    async def test_auto_deny_after_12_hours(self):
        from core.appeal_ui import auto_deny_overdue
        ban = await self.bot.cases.create(guild_id=1, action=Action.BAN, moderator_id=7, target_id=2, reason="spam")
        a = await self._appeal("ban", ban)
        self.bot._connection.user = SimpleNamespace(id=1000)
        self.bot.get_guild = lambda gid: self.guild if gid == 1 else None
        await self.db_execute_backdate(a.id, 11 * 3600)
        self.assertEqual(await auto_deny_overdue(self.bot), 0)  # 11 hours: still waiting
        self.assertEqual((await self.bot.appeals.get(a.id)).status, "pending")
        await self.db_execute_backdate(a.id, 13 * 3600)
        self.assertEqual(await auto_deny_overdue(self.bot), 1)
        got = await self.bot.appeals.get(a.id)
        self.assertEqual((got.status, got.decided_by), ("denied", 1000))
        self.assertIn("12 hours", got.decision_note)
        self.assertEqual(self.unbanned, [])  # the ban stays
        dm = self.dms[0]["embed"]
        self.assertIn("denied", dm.title)
        self.assertIn("automatically", dm.description)
        self.assertTrue(any(f.name == "Appealing again" for f in dm.fields))
        self.assertTrue(self.edited[0]["view"].children[0].item.disabled)  # Accept greyed out on the staff message
        with self.assertRaises(ModerationError):  # an automatic denial is final for that ban too
            await self.bot.appeals.check(1, 2, ban.case_id)
        self.assertEqual(await auto_deny_overdue(self.bot), 0)  # only once

    async def test_auto_deny_waits_for_a_reviewer_who_is_acting(self):
        from core.appeal_ui import auto_deny_overdue
        _, a = await self._overdue_ban_appeal()
        async with self.bot.guard.acquire(1, 2):  # a reviewer is lifting the punishment right now
            self.assertEqual(await auto_deny_overdue(self.bot), 0)
        self.assertEqual((await self.bot.appeals.get(a.id)).status, "pending")
        self.assertEqual(await auto_deny_overdue(self.bot), 1)

    async def test_auto_deny_never_overrides_a_staff_decision(self):
        from core.appeal_ui import auto_deny_overdue, execute_decision
        _, a = await self._overdue_ban_appeal()
        await execute_decision(self.bot, self.interaction, self.guild, a.id, True, "")
        self.assertEqual(await auto_deny_overdue(self.bot), 0)
        self.assertEqual((await self.bot.appeals.get(a.id)).status, "accepted")

    # ── who may answer: not below the moderator who issued the punishment ──
    async def test_only_equal_or_higher_tier_may_answer(self):
        from core.appeal_ui import _require_review
        from core.appeals import Appeal
        pm = PermissionManager(self.bot.db, make_settings(Path(self.tmp.name)))

        class M(discord.Member):  # type: ignore[misc]
            def __init__(self, ns): self._ns = ns
            id = property(lambda s: s._ns.id)
            roles = property(lambda s: s._ns.roles)
            guild = property(lambda s: s._ns.guild)
        head, admin, senior, mod, owner = (M(fake_member(i, r)) for i, r in (
            (11, [10]), (21, [20]), (26, [25]), (31, [30]), (999, [])))  # 999 = OWNER_ID of make_settings
        members = {26: senior, 31: mod}

        async def fetch_member(uid):
            raise discord.NotFound(SimpleNamespace(status=404, reason="x"), "unknown")
        guild = SimpleNamespace(id=1, get_member=members.get, fetch_member=fetch_member)
        bot = SimpleNamespace(permissions=pm, cases=self.bot.cases)

        def appeal_for(case):
            return Appeal(1, 1, 2, case.case_id, case.action, {}, "pending", None, None, int(time.time()))

        by_senior = await self.bot.cases.record_mute(guild_id=1, target_id=2, moderator_id=26, reason="m", expires_at=None)
        for accept in (True, False):
            with self.assertRaises(ModerationError) as ctx:  # a Moderator may not touch a Senior Moderator's mute
                await _require_review(bot, mod, appeal_for(by_senior), accept, guild)
            self.assertIn("Senior Moderator", ctx.exception.message)
            for reviewer in (senior, admin, head, owner):  # same tier and above may
                await _require_review(bot, reviewer, appeal_for(by_senior), accept, guild)

        by_mod = await self.bot.cases.record_mute(guild_id=1, target_id=3, moderator_id=31, reason="m", expires_at=None)
        for reviewer in (mod, senior, admin):  # a Moderator's mute: Moderators and above
            await _require_review(bot, reviewer, appeal_for(by_mod), True, guild)

        by_left = await self.bot.cases.record_mute(guild_id=1, target_id=4, moderator_id=77, reason="m", expires_at=None)
        await _require_review(bot, mod, appeal_for(by_left), True, guild)  # issuer left: normal permissions only

        with self.assertRaises(ModerationError):  # normal permissions still apply first
            await _require_review(bot, M(fake_member(41, [40])), appeal_for(by_mod), False, guild)


class TicketTests(unittest.IsolatedAsyncioTestCase):
    """Ticket storage, buttons, opening and closing (Discord objects are faked)."""

    async def asyncSetUp(self):
        from unittest.mock import AsyncMock
        from core.tickets import TicketService
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        await self.db.connect()
        self.tickets = TicketService(self.db)
        settings = make_settings(Path(self.tmp.name))
        self.bot = SimpleNamespace(
            db=self.db, tickets=self.tickets, permissions=PermissionManager(self.db, settings), settings=settings,
            modlog=SimpleNamespace(send=AsyncMock(return_value=True)), get_user=lambda uid: self.users.get(uid),
        )
        self.users = {}

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def _new(self, user=2, kind="support", **kw):
        return await self.tickets.create(guild_id=1, user_id=user, type=kind, answers={"subject": "s", "details": "d"}, max_open=kw.get("max_open", 3))

    # ── storage ──────────────────────────────────────────────────────
    async def test_numbers_are_sequential_per_server_and_unique_under_concurrency(self):
        made = await asyncio.gather(*[self._new(user=100 + i, max_open=1) for i in range(30)])
        self.assertEqual(sorted(t.number for t in made), list(range(1, 31)))
        other = await self.tickets.create(guild_id=2, user_id=2, type="report", answers={}, max_open=3)
        self.assertEqual(other.number, 1)

    async def test_open_ticket_limit(self):
        for _ in range(3):
            await self._new()
        with self.assertRaises(ModerationError):
            await self._new()
        self.assertEqual(await self.tickets.open_count(1, 2), 3)
        await self._new(user=3)  # other members are unaffected

    async def test_limit_is_enforced_atomically(self):
        results = await asyncio.gather(*[self._new(max_open=1) for _ in range(5)], return_exceptions=True)
        self.assertEqual(sum(1 for r in results if not isinstance(r, Exception)), 1)

    async def test_claim_and_close_work_only_once(self):
        t = await self._new()
        self.assertTrue(await self.tickets.claim(t.id, 9))
        self.assertFalse(await self.tickets.claim(t.id, 8))
        self.assertEqual((await self.tickets.get(t.id)).claimed_by, 9)
        self.assertTrue(await self.tickets.close(t.id, 9, "done"))
        self.assertFalse(await self.tickets.close(t.id, 9, "again"))
        self.assertFalse(await self.tickets.claim(t.id, 7))  # closed tickets can't be claimed
        got = await self.tickets.get(t.id)
        self.assertEqual((got.status, got.closed_by, got.close_reason), ("closed", 9, "done"))
        self.assertEqual(await self.tickets.open_count(1, 2), 0)  # frees a slot

    async def test_lookup_list_discard_and_stats(self):
        a = await self._new(); await self.tickets.attach_channel(a.id, 555)
        b = await self._new(user=3, kind="report"); await self.tickets.attach_channel(b.id, 556)
        self.assertEqual((await self.tickets.by_channel(555)).number, a.number)
        self.assertEqual((await self.tickets.by_number(1, b.number)).type, "report")
        self.assertIsNone(await self.tickets.by_number(2, 1))
        await self.tickets.claim(a.id, 9); await self.tickets.close(a.id, 9, None)
        self.assertEqual([t.number for t in await self.tickets.list(1, status="open")], [b.number])
        self.assertEqual([t.number for t in await self.tickets.list(1, status="closed")], [a.number])
        self.assertEqual(len(await self.tickets.list(1)), 2)
        self.assertEqual([t.number for t in await self.tickets.list(1, user_id=3)], [b.number])
        c = await self._new(user=4)
        await self.tickets.discard(c.id)  # no channel yet -> removed
        await self.tickets.discard(a.id)  # has a channel -> kept
        self.assertIsNone(await self.tickets.get(c.id)); self.assertIsNotNone(await self.tickets.get(a.id))
        stats = await self.tickets.stats(1)
        self.assertEqual((stats["open"], stats["closed"], stats["week"]), (1, 1, 2))
        self.assertEqual(stats["by_type"], {"support": 1, "report": 1})
        self.assertEqual(stats["claimers"], [(9, 1)])
        self.assertIsNotNone(stats["avg_seconds"])

    async def test_answers_follow_the_form_order(self):
        t = await self.tickets.create(guild_id=1, user_id=2, type="report", answers={"what": "w", "player": "p"}, max_open=3)
        self.assertEqual([label for label, _ in t.answer_pairs()], ["Ingame name or ID", "What do you need help with?"])
        self.assertEqual(t.code, "#0001")

    def test_form_labels_fit_discords_limits(self):
        from core.tickets import TICKET_TYPES
        for known in TICKET_TYPES.values():
            self.assertLessEqual(len(f"{known.label} ticket"), 45)
            self.assertLessEqual(len(known.questions), 5)
            for q in known.questions:
                self.assertLessEqual(len(q.label), 45, q.label)

    # ── buttons ──────────────────────────────────────────────────────
    def test_button_custom_ids_round_trip(self):
        from core.ticket_ui import ClaimButton, CloseButton, OpenButton, panel_view, ticket_view
        for item, groups in ((OpenButton("partner"), {"type": "partner"}), (ClaimButton(42), {"id": "42"}), (CloseButton(42), {"id": "42"})):
            m = type(item).__discord_ui_compiled_template__.fullmatch(item.item.custom_id)
            self.assertIsNotNone(m, item.item.custom_id)
            for key, value in groups.items():
                self.assertEqual(m[key], value)
        self.assertEqual([b.item.label for b in panel_view().children], ["Discord Support", "Ingame Support", "Report a staff"])
        view = ticket_view(7, claimed=True)
        self.assertEqual([(b.item.label, b.item.disabled) for b in view.children], [("Claimed", True), ("Close", False)])
        self.assertTrue(all(b.timeout is None for b in [view]) and view.timeout is None)

    def test_embeds(self):
        from core.tickets import Ticket
        from utils import embeds
        t = Ticket(1, 1, 42, 2, "support", 9, "open", None, int(time.time()), answers={"subject": "Hi", "details": "Help"})
        e = embeds.ticket_embed(t, None)
        self.assertEqual(e.title, "Discord Support · Ticket #0042")
        self.assertEqual([f.name for f in e.fields], ["Opened by", "Status", "Subject", "How can we help?"])
        self.assertIn("Waiting", e.fields[1].value)
        self.assertIn("Claimed by <@9>", embeds.ticket_embed(t, None, claimed_by=9).fields[1].value)
        closed = embeds.ticket_closed_embed(t, None, closed_by=9, reason=None, messages=12)
        self.assertIn("No reason given", [f.value for f in closed.fields])
        panel = embeds.ticket_panel_embed("T", "D", list(__import__("core.tickets", fromlist=["x"]).TICKET_TYPES.values()))
        self.assertEqual(len(panel.fields), 3)

    # ── staff rules ──────────────────────────────────────────────────
    async def test_is_staff(self):
        from core.ticket_ui import is_staff
        t = await self._new()

        class M(discord.Member):  # type: ignore[misc]
            def __init__(self, uid, roles): self._u, self._r = uid, roles
            id = property(lambda s: s._u)
            roles = property(lambda s: [SimpleNamespace(id=r) for r in s._r])
            guild = property(lambda s: SimpleNamespace(id=1, owner_id=5))
        self.assertTrue(await is_staff(self.bot, M(31, [30]), t))  # moderator tier has "ticket"
        self.assertFalse(await is_staff(self.bot, M(41, [40]), t))  # trial moderator doesn't
        self.assertFalse(await is_staff(self.bot, M(2, []), t))  # the owner of the ticket isn't staff
        await self.db.set_setting(1, "ticket.support.role", 777)
        self.assertTrue(await is_staff(self.bot, M(41, [777]), t))  # the type's own role is
        self.assertFalse(await is_staff(self.bot, M(41, [777]), await self._new(kind="report")))  # ...but only for that type
        self.assertTrue(await is_staff(self.bot, M(999, []), t))  # bot owner

    # ── opening and closing with fake Discord objects ────────────────
    def _fakes(self):
        from unittest.mock import AsyncMock
        test = self

        class Msg:
            def __init__(s): s.pinned = False; s.jump_url = "https://x"
            async def pin(s): s.pinned = True

        class Chan(discord.TextChannel):  # type: ignore[misc]
            def __init__(s, cid, name="chan", messages=()):
                s.id, s.name, s._messages, s.sent, s.deleted = cid, name, list(messages), [], False
            async def send(s, **kw): s.sent.append(kw); return Msg()
            async def delete(s, reason=None): s.deleted = True
            overwrites = {}
            async def edit(s, **kw): s.locked = kw
            async def history(s, limit=None, oldest_first=False, before=None):
                for m in s._messages:
                    yield m

        class Member:
            def __init__(s, uid): s.id = uid; s.mention = f"<@{uid}>"; s.name = f"user{uid}"; s.display_name = f"User{uid}"; s.display_avatar = SimpleNamespace(url="https://cdn/a.png")
            def __str__(s): return s.name
            def __hash__(s): return s.id
            async def send(s, **kw): test.dms.append((s.id, kw)); return Msg()

        class Role:
            def __init__(s, rid): s.id = rid; s.mention = f"<@&{rid}>"
            def __hash__(s): return s.id

        class Me:
            id = 99
            def __init__(s): s.guild_permissions = discord.Permissions.all()
            def __hash__(s): return 99

        class Guild:
            id, name, icon = 1, "Sample", None
            def __init__(s):
                s.default_role = Role(1); s.me = Me()
                s.roles = {30: Role(30), 777: Role(777)}; s.created = []; s.chans = {}
            def get_role(s, rid): return s.roles.get(rid)
            def get_channel(s, cid): return s.chans.get(cid)
            async def create_text_channel(s, **kw):
                s.created.append(kw); ch = Chan(500 + len(s.created), kw["name"]); s.chans[ch.id] = ch; return ch
        self.dms = []
        return Guild(), Member, Chan

    async def test_open_ticket_creates_a_private_channel(self):
        from core.ticket_ui import open_ticket
        guild, Member, _ = self._fakes()
        await self.db.set_setting(1, "ticket.support.role", 777)
        await self.db.set_setting(1, "ticket.log", 888)
        member = Member(2)
        channel = await open_ticket(self.bot, guild, member, "support", {"subject": "Hi", "details": "Help"})
        kw = guild.created[0]
        self.assertEqual(kw["name"], "discord-support-0001")
        ov = kw["overwrites"]
        self.assertFalse(ov[guild.default_role].view_channel)  # hidden from everybody else
        self.assertTrue(ov[member].view_channel and ov[member].send_messages)
        self.assertTrue(ov[guild.roles[777]].view_channel)  # the type's staff role
        self.assertTrue(ov[guild.roles[30]].view_channel)  # moderator tier holds the "ticket" permission
        self.assertTrue(ov[guild.me].manage_channels)
        t = await self.tickets.by_channel(channel.id)
        self.assertEqual((t.number, t.status), (1, "open"))
        first = channel.sent[0]
        self.assertIn("<@&777>", first["content"]) and self.assertIn("<@2>", first["content"])
        self.assertEqual(len(first["view"].children), 2)
        self.bot.modlog.send.assert_awaited()  # ticket log entry
        self.assertEqual(self.bot.modlog.send.await_args.kwargs["channel_id"], 888)
        self.assertEqual(self.tickets.opening, set())

    async def test_open_ticket_failure_leaves_nothing_behind(self):
        from core.ticket_ui import open_ticket
        guild, Member, _ = self._fakes()

        async def boom(**kw): raise discord.HTTPException(SimpleNamespace(status=400, reason="x"), "category full")
        guild.create_text_channel = boom
        with self.assertRaises(ModerationError):
            await open_ticket(self.bot, guild, Member(2), "support", {})
        self.assertEqual(await self.tickets.open_count(1, 2), 0)
        self.assertEqual(self.tickets.opening, set())
        guild.me.guild_permissions = discord.Permissions(view_channel=True)
        with self.assertRaises(ModerationError):  # missing bot permissions are explained
            await open_ticket(self.bot, guild, Member(2), "support", {})

    async def test_close_ticket_logs_transcript_dms_and_locks_the_channel(self):
        from core.ticket_ui import close_ticket
        guild, Member, Chan = self._fakes()
        opener, staff = Member(2), Member(9)
        self.users[2] = opener
        author = SimpleNamespace(id=2, __str__=lambda s: "user2")
        msgs = [SimpleNamespace(created_at=discord.utils.utcnow(), author=opener, clean_content="my problem",
                                system_content="", attachments=[SimpleNamespace(filename="a.png", url="https://cdn/a.png")], embeds=[])]
        chan = Chan(500, "support-0001", msgs); guild.chans[500] = chan
        await self.db.set_setting(1, "ticket.log", 888)
        t = await self._new(); await self.tickets.attach_channel(t.id, 500); t.channel_id = 500
        await close_ticket(self.bot, guild, t, staff, "solved")
        self.assertFalse(getattr(chan, "deleted", False))  # closing no longer deletes
        self.assertIn("overwrites", chan.locked)
        self.assertEqual((await self.tickets.get(t.id)).status, "closed")
        call = self.bot.modlog.send.await_args
        self.assertEqual(call.kwargs["channel_id"], 888)
        file = call.args[2] if len(call.args) > 2 else call.kwargs["files"][0]
        file = file[0] if isinstance(file, list) else file
        text = file.fp.read().decode()
        self.assertIn("my problem", text); self.assertIn("a.png", text); self.assertIn("Transcript of Discord Support ticket #0001", text)
        uid, dm = self.dms[0]
        self.assertEqual(uid, 2); self.assertIn("file", dm); self.assertEqual(dm["embed"].author.name, "Sample")
        with self.assertRaises(ModerationError):  # second close attempt
            await close_ticket(self.bot, guild, t, staff, None)

    async def test_close_ticket_survives_a_missing_channel_and_closed_dms(self):
        from core.ticket_ui import close_ticket
        guild, Member, _ = self._fakes()
        opener = Member(2); self.users[2] = opener

        async def closed_dms(**kw): raise discord.Forbidden(SimpleNamespace(status=403, reason="x"), "closed")
        opener.send = closed_dms
        t = await self._new()  # never got a channel
        await close_ticket(self.bot, guild, t, Member(9), None)
        self.assertEqual((await self.tickets.get(t.id)).status, "closed")


class TierAndStaffTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        await self.db.connect()
        self.pm = PermissionManager(self.db, make_settings(Path(self.tmp.name)))

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    def _member(self, uid, role):
        class M(discord.Member):  # type: ignore[misc]
            id = property(lambda s: uid)
            roles = property(lambda s: [SimpleNamespace(id=role)])
            guild = property(lambda s: SimpleNamespace(id=1, owner_id=5))
            def __init__(s): pass
        return M()

    async def test_five_tiers_are_ordered_and_divided(self):
        from config import TIER_ORDER, TIER_PERMISSIONS
        self.assertEqual(TIER_ORDER, ("developer", "head_admin", "administrator", "senior_moderator", "moderator", "trial_moderator"))
        perms = TIER_PERMISSIONS
        # every tier is a strict subset of the one above it (except where noted)
        self.assertTrue(perms["trial_moderator"] < perms["moderator"] < perms["senior_moderator"] < perms["administrator"] < perms["head_admin"])
        self.assertEqual(perms["developer"], perms["head_admin"])
        senior_extra = perms["senior_moderator"] - perms["moderator"]
        self.assertEqual(senior_extra, {"softban", "warnings.clear", "modlogs.edit", "feedback.high"})
        for admin_only in ("ban", "unban"):
            self.assertNotIn(admin_only, perms["senior_moderator"])
            self.assertIn(admin_only, perms["administrator"])
        self.assertNotIn("config", perms["administrator"])

    async def test_senior_moderator_resolution(self):
        admin, senior, mod, trial = (self._member(i, r) for i, r in ((21, 20), (26, 25), (31, 30), (41, 40)))
        for key, who, expected in (
            ("softban", senior, True), ("softban", mod, False), ("softban", admin, True),
            ("warnings.clear", senior, True), ("warnings.clear", mod, False),
            ("modlogs.edit", senior, True), ("modlogs.edit", mod, False),
            ("kick", senior, True), ("mute", senior, True), ("appeals", senior, True), ("ticket", senior, True),
            ("ban", senior, False), ("unban", senior, False), ("ban", admin, True),
            ("modlogs.delete", senior, False), ("config", senior, False),
            ("warn", trial, True), ("kick", trial, False),
        ):
            self.assertEqual(await self.pm.has_permission(who, key), expected, (key, expected))

    def _guild(self, known=(10, 20, 25, 30, 40)):
        return SimpleNamespace(name="Sample", icon=None, get_role=lambda rid: SimpleNamespace(id=rid) if rid in known else None)

    def test_staff_lineup_lists_each_member_once_under_the_highest_tier(self):
        from cogs.staff import build_lineup, staff_embed

        def m(uid, name, roles, bot=False):
            return SimpleNamespace(id=uid, display_name=name, mention=f"<@{uid}>", bot=bot, roles=[SimpleNamespace(id=r) for r in roles])
        roles = {"head_admin": frozenset({10}), "administrator": frozenset({20}), "senior_moderator": frozenset({25}),
                 "moderator": frozenset({30}), "trial_moderator": frozenset()}
        members = [m(1, "Zed", [30]), m(2, "amy", [30, 25]), m(3, "Boss", [10, 20, 30]), m(4, "Bot", [10], bot=True),
                   m(5, "Sen", [25]), m(6, "nobody", [99])]
        lineup = build_lineup(members, roles)
        self.assertEqual([x.id for x in lineup["head_admin"]], [3])
        self.assertEqual(lineup["administrator"], [])
        self.assertEqual([x.id for x in lineup["senior_moderator"]], [2, 5])  # sorted by name; amy has two roles
        self.assertEqual([x.id for x in lineup["moderator"]], [1])
        embed = staff_embed(self._guild(), lineup, roles)
        self.assertEqual(embed.title, "Staff team")
        self.assertEqual(
            embed.description,
            "**Developer** - 0\n*No role configured*\n\n"
            "<@&10> - 1\n<@3>\n\n"
            "<@&20> - 0\n*Nobody yet*\n\n"
            "<@&25> - 2\n<@2>, <@5>\n\n"
            "<@&30> - 1\n<@1>\n\n"
            "**Trial Moderator** - 0\n*No role configured*",
        )
        self.assertEqual(embed.footer.text, "4 staff members")

    def test_staff_embed_skips_deleted_roles(self):
        from cogs.staff import build_lineup, staff_embed
        roles = {"head_admin": frozenset({10, 11}), "administrator": frozenset({20}), "senior_moderator": frozenset(),
                 "moderator": frozenset(), "trial_moderator": frozenset()}
        embed = staff_embed(self._guild(known={10}), build_lineup([], roles), roles)
        lines = embed.description.split("\n\n")
        self.assertEqual(lines[1], "<@&10> - 0\n*Nobody yet*")  # role 11 no longer exists
        self.assertEqual(lines[2], "**Administrator** - 0\n*No role configured*")  # role 20 is gone

    def test_staff_embed_shortens_only_huge_teams(self):
        from cogs.staff import build_lineup, staff_embed
        roles = {"head_admin": frozenset({10}), "administrator": frozenset(), "senior_moderator": frozenset(),
                 "moderator": frozenset({30}), "trial_moderator": frozenset({40})}
        members = ([SimpleNamespace(id=10**17 + i, display_name=f"a{i:04d}", mention=f"<@{10**17 + i}>", bot=False, roles=[SimpleNamespace(id=30)]) for i in range(300)]
                   + [SimpleNamespace(id=7, display_name="boss", mention="<@7>", bot=False, roles=[SimpleNamespace(id=10)]),
                      SimpleNamespace(id=8, display_name="trial", mention="<@8>", bot=False, roles=[SimpleNamespace(id=40)])])
        embed = staff_embed(self._guild(), build_lineup(members, roles), roles)
        self.assertLessEqual(len(embed.description), 4096)
        self.assertLessEqual(len(embed), 6000)
        sections = embed.description.split("\n\n")
        self.assertEqual(sections[1], "<@&10> - 1\n<@7>")  # small tiers are never cut
        self.assertIn("<@8>", embed.description)
        moderators = next(sec for sec in sections if sec.startswith("<@&30> - 300"))
        shown = moderators.split("\n", 1)[1]
        self.assertIn(" … and ", shown)
        listed = shown.split(" … and ")[0].count("<@")
        self.assertEqual(int(shown.rsplit("and ", 1)[1].split()[0]), 300 - listed)  # the "N more" count is exact


class FeedbackServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from core.feedback import FeedbackService
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "t.db")
        await self.db.connect()
        self.fb = FeedbackService(self.db)

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def _new(self, kind="suggestion", thread_id=None, guild_id=1, author_id=2, title="T"):
        thread_id = thread_id or (100 + len(await self.fb.list(guild_id)) + (0 if guild_id == 1 else 50))
        return await self.fb.create(guild_id=guild_id, kind=kind, thread_id=thread_id, author_id=author_id, title=title, content="body")

    async def test_numbers_are_per_server_and_kind(self):
        a, b, c = await self._new(), await self._new(), await self._new("bug")
        d = await self._new(guild_id=2)
        self.assertEqual([a.code, b.code, c.code, d.code], ["S-0001", "S-0002", "B-0001", "S-0001"])
        self.assertEqual(a.status, "pending")
        with self.assertRaises(ModerationError):  # the same forum post twice
            await self.fb.create(guild_id=1, kind="suggestion", thread_id=a.thread_id, author_id=2, title="x", content="")

    async def test_only_allowed_transitions_and_only_once(self):
        sub = await self._new()
        with self.assertRaises(ModerationError):  # can't approve before high staff saw it
            await self.fb.transition(sub.id, "queued", actor_id=9, rating=3)
        await self.fb.transition(sub.id, "high_review", actor_id=9, note="internal", clear_claim=True)
        queued = await self.fb.transition(sub.id, "queued", actor_id=8, rating=4)
        self.assertEqual((queued.status, queued.rating), ("queued", 4))
        self.assertIsNone(queued.note)  # the internal note for high staff doesn't follow the post to the author
        with self.assertRaises(ModerationError):  # a second, racing decision loses
            await self.fb.transition(sub.id, "declined", actor_id=7)
        with self.assertRaises(ModerationError):
            await self.fb.transition(sub.id, "cannot_reproduce", actor_id=7)
        await self.fb.transition(sub.id, "done", actor_id=6)
        self.assertEqual([e["action"] for e in await self.fb.events(sub.id)][:2], ["done", "queued"])

    async def test_reopen_and_reply_go_back_to_pending(self):
        sub = await self._new()
        await self.fb.transition(sub.id, "needs_info", actor_id=9, note="logs?")
        back = await self.fb.transition(sub.id, "pending", actor_id=2, note=None)
        self.assertEqual(back.status, "pending")
        await self.fb.transition(sub.id, "invalid", actor_id=9)
        again = await self.fb.transition(sub.id, "pending", actor_id=8, rating=None, clear_claim=True)
        self.assertEqual(again.status, "pending")
        with self.assertRaises(ModerationError):  # reopening a post that is already pending
            await self.fb.transition(sub.id, "pending", actor_id=8)

    async def test_claim_release_and_takeover(self):
        sub = await self._new()
        s, claimed = await self.fb.claim(sub.id, 5)
        self.assertTrue(claimed)
        with self.assertRaises(ModerationError):
            await self.fb.claim(sub.id, 6)
        s, claimed = await self.fb.claim(sub.id, 6, override=True)
        self.assertEqual((s.claimed_by, claimed), (6, True))
        s, claimed = await self.fb.claim(sub.id, 6)  # pressing it again releases
        self.assertEqual((s.claimed_by, claimed), (None, False))
        await self.fb.claim(sub.id, 5)
        forwarded = await self.fb.transition(sub.id, "high_review", actor_id=5, clear_claim=True)
        self.assertIsNone(forwarded.claimed_by)
        with self.assertRaises(ModerationError):
            await self.fb.claim(sub.id, 5)

    async def test_votes_toggle_and_change(self):
        sub = await self._new()
        self.assertEqual(await self.fb.vote(sub.id, 5, 1), (1, 0))
        self.assertEqual(await self.fb.vote(sub.id, 6, -1), (1, 1))
        self.assertEqual(await self.fb.vote(sub.id, 6, 1), (2, 0))  # changed their mind
        self.assertEqual(await self.fb.vote(sub.id, 5, 1), (1, 0))  # same button again takes it back
        self.assertEqual(await self.fb.votes(sub.id), (1, 0))

    async def test_find_by_code_link_and_thread_id(self):
        s, b = await self._new(thread_id=111111111111111111), await self._new("bug", thread_id=222222222222222222)
        self.assertEqual((await self.fb.find(1, "S-0001")).id, s.id)
        self.assertEqual((await self.fb.find(1, "b1")).id, b.id)
        self.assertEqual((await self.fb.find(1, "#0001", "bug")).id, b.id)
        self.assertEqual((await self.fb.find(1, "https://discord.com/channels/1/111111111111111111")).id, s.id)
        self.assertEqual((await self.fb.find(1, "222222222222222222")).id, b.id)
        self.assertIsNone(await self.fb.find(1, "1"))  # S-0001 and B-0001 both exist: too vague
        self.assertIsNone(await self.fb.find(2, "S-0001"))  # another server
        self.assertIsNone(await self.fb.find(1, "nonsense"))

    async def test_queue_is_sorted_by_priority_with_deferred_last(self):
        subs = [await self._new() for _ in range(4)]
        for sub, rating in zip(subs, (2, 5, 3, 5)):
            await self.fb.transition(sub.id, "high_review", actor_id=1)
            await self.fb.transition(sub.id, "queued", actor_id=1, rating=rating)
        await self.fb.transition(subs[3].id, "deferred", actor_id=1)
        await self.fb.transition(subs[0].id, "in_progress", actor_id=1)
        order = [(s.code, s.rating, s.status) for s in await self.fb.queue(1)]
        self.assertEqual([c for c, _, _ in order], ["S-0002", "S-0003", "S-0001", "S-0004"])

    async def test_waiting_and_expiry_queries(self):
        old, fresh = await self._new(), await self._new()
        long_ago = int(time.time()) - 8 * 86400
        await self.db.execute("UPDATE feedback SET status_changed_at = ? WHERE id = ?", (long_ago, old.id))
        self.assertEqual([s.id for s in await self.fb.waiting(1, "pending", int(time.time()) - 86400)], [old.id])
        await self.fb.transition(old.id, "needs_info", actor_id=1)
        await self.db.execute("UPDATE feedback SET status_changed_at = ? WHERE id = ?", (long_ago, old.id))
        self.assertEqual([s.id for s in await self.fb.expired_needs_info(int(time.time()) - 7 * 86400)], [old.id])

    async def test_tag_names_fit_discord_limits(self):
        from core.feedback import required_tags
        for kind in ("suggestion", "bug"):
            tags = required_tags(kind)
            self.assertLessEqual(len(tags), 20)
            self.assertTrue(all(len(name) <= 20 for name, _ in tags), kind)
            self.assertEqual(len({name for name, _ in tags}), len(tags))


class FeedbackFlowTests(unittest.IsolatedAsyncioTestCase):
    """The whole review flow against fake Discord objects and a real database."""

    STAFF, HIGH, DEV, FORUM, BUGS = 11, 12, 13, 10, 14

    async def asyncSetUp(self):
        import itertools
        from unittest.mock import AsyncMock, MagicMock
        from bot import ModBot
        from core.feedback import required_tags
        self.AsyncMock, self.MagicMock = AsyncMock, MagicMock
        self.tmp = tempfile.TemporaryDirectory()
        self.bot = ModBot(make_settings(Path(self.tmp.name)))
        await self.bot.db.connect()
        self.sent, self.edits, self.replies = {}, [], []
        self.channels = {}

        def text_channel(cid):
            ch = MagicMock(spec=discord.TextChannel)
            ch.id, ch.mention = cid, f"<#{cid}>"
            ids = itertools.count(cid * 1000)

            async def send(**kw):
                self.sent.setdefault(cid, []).append(kw)
                return SimpleNamespace(id=next(ids))
            ch.send = AsyncMock(side_effect=send)

            def partial(mid):
                p = MagicMock()
                async def edit(**kw):
                    self.edits.append((cid, mid, kw))
                async def reply(*a, **kw):
                    self.replies.append((cid, mid, a))
                p.edit, p.reply = AsyncMock(side_effect=edit), AsyncMock(side_effect=reply)
                return p
            ch.get_partial_message = partial
            return ch

        for cid in (self.STAFF, self.HIGH, self.DEV):
            self.channels[cid] = text_channel(cid)
        self.guild = SimpleNamespace(
            id=1, name="G", icon=None, owner_id=5, get_channel_or_thread=lambda cid: self.channels.get(cid),
            me=SimpleNamespace(id=1000),
        )
        for kind, fid in (("suggestion", self.FORUM), ("bug", self.BUGS)):
            forum = MagicMock(spec=discord.ForumChannel)
            forum.id, forum.mention = fid, f"<#{fid}>"
            forum.available_tags = [SimpleNamespace(name=n) for n, _ in required_tags(kind)]
            self.channels[fid] = forum
        for key, cid in (("feedback.suggestions", self.FORUM), ("feedback.bugs", self.BUGS), ("feedback.staff", self.STAFF),
                         ("feedback.high", self.HIGH), ("feedback.dev", self.DEV)):
            await self.bot.db.set_setting(1, key, cid)

        self.dms = []
        self.dm_fails = False

        async def dm(**kw):
            if self.dm_fails:
                raise discord.Forbidden(SimpleNamespace(status=403, reason="x"), "closed")
            self.dms.append(kw)
        self.author = SimpleNamespace(id=2, name="author", bot=False, display_name="Author", send=AsyncMock(side_effect=dm))
        self.bot.get_user = lambda uid: self.author if uid == 2 else None
        self.owner = SimpleNamespace(id=999, name="boss", display_name="Boss", display_avatar=SimpleNamespace(url="https://x/y.png"))
        self.thread_edits, self.thread_sent, self.thread_partial_edits = [], [], []

    async def asyncTearDown(self):
        await self.bot.close()
        self.tmp.cleanup()

    async def test_feedback_logs_go_to_review_logs_when_set_else_modlog(self):
        from core import feedback_ui
        from core.feedback import SETTING_LOG
        review = self.MagicMock(spec=discord.TextChannel)
        review.id = 20
        review.send = self.AsyncMock()
        review.permissions_for = lambda me: SimpleNamespace(view_channel=True, send_messages=True, embed_links=True, attach_files=True)
        self.channels[20] = review
        self.bot.modlog.log_bot = self.AsyncMock(return_value=True)

        # not set: falls back to the bot log
        await feedback_ui.log_feedback_event(self.bot, self.guild, title="x")
        self.bot.modlog.log_bot.assert_awaited_once()
        review.send.assert_not_awaited()

        # set: goes to #review-logs only
        self.bot.modlog.log_bot.reset_mock()
        await self.bot.db.set_setting(1, SETTING_LOG, 20)
        self.assertTrue(await feedback_ui.log_feedback_event(self.bot, self.guild, title="y"))
        review.send.assert_awaited_once()
        self.bot.modlog.log_bot.assert_not_awaited()

    def _thread(self, tid=500, name="More ranks", parent=None, kind="suggestion"):
        t = self.MagicMock(spec=discord.Thread)
        t.id, t.name, t.owner_id, t.parent_id, t.guild = tid, name, 2, parent or (self.FORUM if kind == "suggestion" else self.BUGS), self.guild
        t.applied_tags, t.archived, t.locked = [], False, False

        async def edit(**kw):
            self.thread_edits.append(kw)
        async def send(**kw):
            self.thread_sent.append(kw)
            return SimpleNamespace(id=7000 + len(self.thread_sent), pinned=False, pin=self.pin)
        self.pin = self.AsyncMock()
        t.edit, t.send = self.AsyncMock(side_effect=edit), self.AsyncMock(side_effect=send)
        t.fetch_message = self.AsyncMock(return_value=SimpleNamespace(content="Please add more ranks", attachments=[], author=SimpleNamespace(id=2)))

        def partial(mid):
            p = self.MagicMock()
            async def pedit(**kw):
                self.thread_partial_edits.append((mid, kw))
                return SimpleNamespace(id=mid, pinned=True, pin=self.pin)
            p.edit = self.AsyncMock(side_effect=pedit)
            return p
        t.get_partial_message = partial
        self.channels[tid] = t
        return t

    async def _intake(self, kind="suggestion", **kw):
        from core.feedback_ui import intake
        return await intake(self.bot, self._thread(kind=kind, **kw), kind)

    def _member(self, uid, role):
        class M(discord.Member):  # type: ignore[misc]
            id = property(lambda s: uid)
            roles = property(lambda s: [SimpleNamespace(id=role)])
            guild = property(lambda s: SimpleNamespace(id=1, owner_id=5))
            def __init__(s): pass
        return M()

    def _tag_names(self, edit):
        return [t.name for t in edit.get("applied_tags", [])]

    # ── intake ───────────────────────────────────────────────────────
    async def test_new_post_gets_id_tag_status_message_and_staff_card(self):
        sub = await self._intake()
        self.assertEqual((sub.code, sub.status, sub.author_id), ("S-0001", "pending", 2))
        first_edit = self.thread_edits[0]
        self.assertEqual(first_edit["name"], "[S-0001] More ranks")
        self.assertEqual(self._tag_names(first_edit), ["Pending Review"])
        status = self.thread_sent[0]
        self.assertIn("S-0001", status["embed"].title)
        self.assertEqual([c.item.custom_id for c in status["view"].children], [f"fb:up:{sub.id}", f"fb:down:{sub.id}"])
        self.pin.assert_awaited_once()  # the vote message is pinned
        card = self.sent[self.STAFF][0]
        self.assertIn("Please add more ranks", card["embed"].description)
        self.assertEqual([c.item.custom_id.split(":")[1] for c in card["view"].children], ["claim", "forward", "details", "duplicate", "reject"])
        stored = await self.bot.feedback.get(sub.id)
        self.assertIsNotNone(stored.status_message_id)
        self.assertEqual(stored.staff_channel_id, self.STAFF)
        self.assertIsNone(await self._intake_again(sub))

    async def _intake_again(self, sub):
        from core.feedback_ui import intake
        return await intake(self.bot, self._thread(tid=sub.thread_id), "suggestion")  # same post twice: ignored

    async def test_bug_cards_have_cannot_reproduce_and_me_too(self):
        sub = await self._intake("bug", tid=600, name="Crash")
        self.assertEqual(sub.code, "B-0001")
        self.assertEqual([c.item.custom_id.split(":")[1] for c in self.thread_sent[0]["view"].children], ["me"])
        self.assertIn("norepro", [c.item.custom_id.split(":")[1] for c in self.sent[self.STAFF][0]["view"].children])

    # ── the whole path ───────────────────────────────────────────────
    async def test_suggestion_from_post_to_implemented(self):
        from core.feedback_ui import perform
        sub = await self._intake()
        await perform(self.bot, self.guild, self.owner, sub.id, "claim")
        self.assertEqual((await self.bot.feedback.get(sub.id)).claimed_by, 999)

        await perform(self.bot, self.guild, self.owner, sub.id, "forward", note="looks solid")
        self.assertEqual((await self.bot.feedback.get(sub.id)).status, "high_review")
        high = self.sent[self.HIGH][0]
        self.assertIn("looks solid", [f.value for f in high["embed"].fields if f.name == "Latest note"][0])
        self.assertEqual([c.item.custom_id.split(":")[1] for c in high["view"].children], ["approve", "decline"])
        staff_card_edit = [e for e in self.edits if e[0] == self.STAFF][-1]
        self.assertIsNone(staff_card_edit[2]["view"])  # the staff card loses its buttons

        with self.assertRaises(ModerationError):  # only 1-5
            await perform(self.bot, self.guild, self.owner, sub.id, "approve", rating=9)
        await perform(self.bot, self.guild, self.owner, sub.id, "approve", rating=4, note="great idea")
        got = await self.bot.feedback.get(sub.id)
        self.assertEqual((got.status, got.rating), ("queued", 4))
        dev = self.sent[self.DEV][0]
        self.assertEqual([c.item.custom_id.split(":")[1] for c in dev["view"].children], ["start", "done", "defer", "wontdo"])
        self.assertIn("4/5", [f.value for f in dev["embed"].fields if f.name == "Priority"][0])
        self.assertEqual(self._tag_names(self.thread_edits[-1]), ["Developer Queue", "Priority 4"])
        self.assertIn("approved", self.dms[-1]["embed"].title.lower())
        self.assertIn("great idea", self.dms[-1]["embed"].fields[-1].value)

        await perform(self.bot, self.guild, self.owner, sub.id, "start")
        dev_edit = [e for e in self.edits if e[0] == self.DEV][-1][2]
        self.assertTrue(dev_edit["view"].children[0].item.disabled)  # Start is greyed out now
        self.assertFalse(self.thread_edits[-1].get("locked", False))
        await perform(self.bot, self.guild, self.owner, sub.id, "done")
        self.assertEqual((await self.bot.feedback.get(sub.id)).status, "done")
        self.assertTrue(self.thread_edits[-1]["locked"] and self.thread_edits[-1]["archived"])  # finished: locked
        self.assertIsNone([p for p in self.thread_partial_edits][-1][1]["view"])  # vote buttons removed
        self.assertEqual(len(self.dms), 3)  # approved, started, implemented
        history = [e["action"] for e in await self.bot.feedback.events(sub.id, 20)]
        self.assertEqual(history[:4], ["done", "start", "approve", "forward"])

    async def test_rejecting_twice_only_works_once_and_locks_the_post(self):
        from core.feedback_ui import perform
        sub = await self._intake()
        await perform(self.bot, self.guild, self.owner, sub.id, "reject", note="spam")
        self.assertTrue(self.thread_edits[-1]["locked"])
        self.assertEqual((await self.bot.feedback.get(sub.id)).status, "invalid")
        with self.assertRaises(ModerationError):
            await perform(self.bot, self.guild, self.owner, sub.id, "reject", note="again")
        self.assertEqual(len(self.dms), 1)

    async def test_request_details_pings_author_and_their_reply_returns_it_to_staff(self):
        from core.feedback_ui import author_replied, perform
        sub = await self._intake()
        await perform(self.bot, self.guild, self.owner, sub.id, "details", note="Which map?")
        self.assertEqual((await self.bot.feedback.get(sub.id)).status, "needs_info")
        asked = self.thread_sent[-1]
        self.assertEqual(asked["content"], "<@2>")  # always pinged: this is where they answer
        self.assertIn("Which map?", asked["embed"].fields[-1].value)
        self.assertFalse(self.thread_edits[-1]["locked"])  # still open for the reply
        self.assertTrue(await author_replied(self.bot, self.guild, sub.id))
        self.assertEqual((await self.bot.feedback.get(sub.id)).status, "pending")
        self.assertEqual(self._tag_names(self.thread_edits[-1]), ["Pending Review"])
        self.assertEqual(len(self.replies), 1)  # "the author replied" under the staff card
        self.assertFalse(await author_replied(self.bot, self.guild, sub.id))  # a second message does nothing

    async def test_closed_dms_ping_the_author_in_the_post(self):
        from core.feedback_ui import perform
        sub = await self._intake()
        self.dm_fails = True
        await perform(self.bot, self.guild, self.owner, sub.id, "reject", note="no")
        self.assertEqual(self.thread_sent[-1]["content"], "<@2>")
        self.dm_fails = False

    async def test_duplicate_links_to_the_original(self):
        from core.feedback_ui import perform
        first = await self._intake(tid=500)
        second = await self._intake(tid=501, name="Same thing")
        with self.assertRaises(ModerationError):
            await perform(self.bot, self.guild, self.owner, second.id, "duplicate", original="S-0002")  # itself
        with self.assertRaises(ModerationError):
            await perform(self.bot, self.guild, self.owner, second.id, "duplicate", original="B-0001")  # wrong type
        with self.assertRaises(ModerationError):
            await perform(self.bot, self.guild, self.owner, second.id, "duplicate", original="gibberish")
        await perform(self.bot, self.guild, self.owner, second.id, "duplicate", original="s-1")
        got = await self.bot.feedback.get(second.id)
        self.assertEqual((got.status, got.duplicate_of), ("duplicate", first.id))
        self.assertIn("S-0001", self.dms[-1]["embed"].description)

    async def test_reopen_unlocks_and_returns_to_staff(self):
        from core.feedback_ui import perform, reopen
        sub = await self._intake()
        await perform(self.bot, self.guild, self.owner, sub.id, "forward")
        await perform(self.bot, self.guild, self.owner, sub.id, "approve", rating=5)
        await perform(self.bot, self.guild, self.owner, sub.id, "wontdo", note="no")
        self.assertTrue(self.thread_edits[-1]["locked"])
        back = await reopen(self.bot, self.guild, self.owner, sub.id, "mistake")
        self.assertEqual((back.status, back.rating), ("pending", None))
        self.assertFalse(self.thread_edits[-1]["locked"])
        self.assertEqual(self._tag_names(self.thread_edits[-1]), ["Pending Review"])
        staff_edit = [e for e in self.edits if e[0] == self.STAFF][-1][2]
        self.assertEqual(len(staff_edit["view"].children), 6)  # the old staff card has its buttons again
        self.assertIsNone([e for e in self.edits if e[0] == self.DEV][-1][2]["view"])  # the dev card is closed

    # ── "approved by <name>" on the review cards ─────────────────────
    def _card_edit(self, channel_id):
        return [e for e in self.edits if e[0] == channel_id][-1][2]["embed"]

    async def test_cards_show_who_approved_or_rejected_with_their_picture(self):
        from core.feedback_ui import perform
        mod = SimpleNamespace(id=777, name="riya", display_name="Riya", display_avatar=SimpleNamespace(url="https://x/riya.png"))
        users = {2: self.author, 999: self.owner, 777: mod}
        self.bot.get_user = lambda uid: users.get(uid)
        sub = await self._intake()
        self.assertIsNone(self.sent[self.STAFF][0]["embed"].author.name)  # nobody has decided yet

        await perform(self.bot, self.guild, mod, sub.id, "forward")
        staff = self._card_edit(self.STAFF)
        self.assertEqual(staff.author.name, "Approved by Riya")
        self.assertEqual(staff.author.icon_url, "https://x/riya.png")
        self.assertIsNone(self.sent[self.HIGH][0]["embed"].author.name)  # high staff card still waiting

        await perform(self.bot, self.guild, self.owner, sub.id, "approve", rating=4)
        high = self._card_edit(self.HIGH)
        self.assertEqual((high.author.name, high.author.icon_url), ("Approved by Boss", "https://x/y.png"))
        self.assertEqual(self._card_edit(self.STAFF).author.name, "Approved by Riya")  # earlier stage keeps its own

    async def test_rejected_and_declined_cards_name_the_reviewer(self):
        from core.feedback_ui import perform
        users = {999: self.owner}
        self.bot.get_user = lambda uid: users.get(uid)
        rejected = await self._intake(tid=700, name="Spam")
        await perform(self.bot, self.guild, self.owner, rejected.id, "reject", note="spam")
        self.assertEqual(self._card_edit(self.STAFF).author.name, "Rejected by Boss")

        declined = await self._intake(tid=701, name="Nope")
        await perform(self.bot, self.guild, self.owner, declined.id, "forward")
        await perform(self.bot, self.guild, self.owner, declined.id, "decline")
        self.assertEqual(self._card_edit(self.HIGH).author.name, "Declined by Boss")

    async def test_bug_approval_says_confirmed(self):
        from core.feedback_ui import perform
        self.bot.get_user = lambda uid: self.owner if uid == 999 else None
        sub = await self._intake("bug", tid=710, name="Crash")
        await perform(self.bot, self.guild, self.owner, sub.id, "forward")
        await perform(self.bot, self.guild, self.owner, sub.id, "approve", rating=3)
        self.assertEqual(self._card_edit(self.HIGH).author.name, "Confirmed by Boss")

    async def test_decision_line_disappears_on_reopen(self):
        from core.feedback_ui import perform, reopen
        self.bot.get_user = lambda uid: self.owner if uid == 999 else None
        sub = await self._intake()
        await perform(self.bot, self.guild, self.owner, sub.id, "reject", note="oops")
        self.assertEqual(self._card_edit(self.STAFF).author.name, "Rejected by Boss")
        await reopen(self.bot, self.guild, self.owner, sub.id, "mistake")
        self.assertIsNone(self._card_edit(self.STAFF).author.name)  # back in review: no old decision

    async def test_unknown_reviewer_still_gets_a_line(self):
        from core.feedback_ui import perform
        self.bot.get_user = lambda uid: None
        self.bot.fetch_user = self.AsyncMock(side_effect=discord.NotFound(SimpleNamespace(status=404, reason="x"), "Unknown User"))
        sub = await self._intake()
        await perform(self.bot, self.guild, self.owner, sub.id, "reject", note="x")
        self.assertEqual(self._card_edit(self.STAFF).author.name, "Rejected by unknown user (999)")

    async def test_unanswered_requests_expire(self):
        from core.feedback_ui import expire_needs_info, perform
        sub = await self._intake()
        await perform(self.bot, self.guild, self.owner, sub.id, "details", note="?")
        self.bot.get_guild = lambda gid: self.guild
        self.assertFalse(await self.bot.feedback.expired_needs_info(int(time.time()) - 7 * 86400))
        await self.bot.db.execute("UPDATE feedback SET status_changed_at = ? WHERE id = ?", (int(time.time()) - 8 * 86400, sub.id))
        (old,) = await self.bot.feedback.expired_needs_info(int(time.time()) - 7 * 86400)
        self.assertTrue(await expire_needs_info(self.bot, old, 7))
        got = await self.bot.feedback.get(sub.id)
        self.assertEqual(got.status, "invalid")
        self.assertIn("7 days", got.note)
        self.assertFalse(await expire_needs_info(self.bot, old, 7))  # already closed

    async def test_deleted_card_is_posted_again(self):
        from core.feedback_ui import sync_cards
        sub = await self._intake()
        staff = self.channels[self.STAFF]
        original = staff.get_partial_message

        def gone(mid):
            p = original(mid)
            p.edit = self.AsyncMock(side_effect=discord.NotFound(SimpleNamespace(status=404, reason="x"), "Unknown Message"))
            return p
        staff.get_partial_message = gone
        await sync_cards(self.bot, self.guild, await self.bot.feedback.get(sub.id))
        self.assertEqual(len(self.sent[self.STAFF]), 2)

    async def test_foreign_tags_are_kept_and_five_is_the_limit(self):
        from core.feedback_ui import _wanted_tags
        sub = await self._intake()
        forum = self.channels[self.FORUM]
        thread = self._thread(tid=900)
        thread.applied_tags = [SimpleNamespace(name=f"mine{i}") for i in range(5)] + [SimpleNamespace(name="Pending Review")]
        await self.bot.feedback.transition(sub.id, "high_review", actor_id=1)
        await self.bot.feedback.transition(sub.id, "queued", actor_id=1, rating=3)
        tags = _wanted_tags(forum, thread, await self.bot.feedback.get(sub.id))
        self.assertEqual([t.name for t in tags], ["mine0", "mine1", "mine2", "Developer Queue", "Priority 3"])

    async def test_ensure_tags_creates_missing_and_refuses_overflow(self):
        from core.feedback_ui import ensure_tags
        forum = self.MagicMock(spec=discord.ForumChannel)
        forum.mention, forum.available_tags, forum.edit = "<#1>", [], self.AsyncMock()
        self.assertEqual(await ensure_tags(forum, "suggestion"), 16)
        tags = forum.edit.call_args.kwargs["available_tags"]
        self.assertTrue(all(t.moderated for t in tags))
        self.assertEqual(await ensure_tags(self.channels[self.FORUM], "suggestion"), 0)  # already there
        crowded = self.MagicMock(spec=discord.ForumChannel)
        crowded.mention, crowded.available_tags = "<#2>", [SimpleNamespace(name=f"t{i}") for i in range(10)]
        with self.assertRaises(ModerationError):
            await ensure_tags(crowded, "suggestion")

    async def test_creating_tags_needs_manage_channels_but_existing_tags_do_not(self):
        from core.feedback_ui import ensure_tags
        forum = self.MagicMock(spec=discord.ForumChannel)
        forum.mention, forum.available_tags, forum.edit = "<#1>", [], self.AsyncMock()
        forum.permissions_for = lambda m: SimpleNamespace(manage_channels=False)
        with self.assertRaises(ModerationError) as ctx:
            await ensure_tags(forum, "suggestion", me=object())
        self.assertIn("Manage Channels", ctx.exception.message)
        self.assertIn("`Pending Review`", ctx.exception.message)  # the names to create by hand
        forum.edit.assert_not_called()
        forum.permissions_for = lambda m: SimpleNamespace(manage_channels=True)
        self.assertEqual(await ensure_tags(forum, "suggestion", me=object()), 16)
        self.assertEqual(await ensure_tags(self.channels[self.FORUM], "suggestion", me=object()), 0)  # nothing to add: no permission needed

    # ── who may press what ───────────────────────────────────────────
    async def test_authorization(self):
        from core.feedback_ui import authorize
        sub = await self._intake()
        trial, mod, senior, admin = (self._member(i, r) for i, r in ((41, 40), (31, 30), (26, 25), (21, 20)))
        await self.bot.permissions.grant(1, "feedback.dev", 77)
        developer = self._member(78, 77)

        async def allowed(member, action, s=sub):
            try:
                await authorize(self.bot, member, s, action)
                return True
            except ModerationError:
                return False

        self.assertFalse(await allowed(trial, "refresh"))
        self.assertTrue(await allowed(mod, "refresh") and await allowed(senior, "refresh") and await allowed(developer, "refresh"))
        self.assertFalse(await allowed(trial, "claim"))
        self.assertTrue(await allowed(mod, "claim") and await allowed(mod, "reject"))
        self.assertFalse(await allowed(mod, "approve"))  # high staff only
        self.assertTrue(await allowed(senior, "approve") and await allowed(admin, "decline"))
        self.assertFalse(await allowed(senior, "start"))  # the developer's buttons
        self.assertTrue(await allowed(developer, "start") and await allowed(developer, "wontdo"))
        self.assertFalse(await allowed(developer, "reject"))
        self.assertTrue(await allowed(self.owner, "start") and await allowed(self.owner, "approve"))
        author_as_mod = self._member(2, 30)  # staff can't review their own post
        self.assertFalse(await allowed(author_as_mod, "forward"))
        claimed, _ = await self.bot.feedback.claim(sub.id, 31)
        self.assertFalse(await allowed(self._member(32, 30), "forward", claimed))  # someone else's claim
        self.assertTrue(await allowed(self._member(32, 30), "claim", claimed))  # (the claim itself is refused later)
        self.assertTrue(await allowed(senior, "forward", claimed))  # high staff may override
        self.assertTrue(await allowed(mod, "forward", claimed))  # the claimer

    async def test_vote_buttons(self):
        from core.feedback_ui import FeedbackButton
        sub = await self._intake()
        responded = []

        def interaction(uid):
            async def edit_message(**kw):
                responded.append(("edit", kw))
            async def send_message(**kw):
                responded.append(("msg", kw))
            return SimpleNamespace(
                client=self.bot, guild=self.guild, user=SimpleNamespace(id=uid), extras={},
                response=SimpleNamespace(edit_message=edit_message, send_message=send_message, is_done=lambda: False),
            )
        await FeedbackButton("up", sub.id).callback(interaction(5))
        await FeedbackButton("down", sub.id).callback(interaction(6))
        kind, payload = responded[-1]
        self.assertEqual(kind, "edit")
        self.assertIn("👍 1  ·  👎 1", [f.value for f in payload["embed"].fields if f.name == "Votes"][0])
        await FeedbackButton("up", sub.id).callback(interaction(2))  # the author can't vote
        self.assertEqual(responded[-1][0], "msg")
        self.assertIn("own post", responded[-1][1]["embed"].description)

    async def test_refresh_votes_on_the_staff_card(self):
        from core.feedback_ui import FeedbackButton, perform
        sub = await self._intake()
        await self.bot.feedback.vote(sub.id, 5, 1)
        await self.bot.feedback.vote(sub.id, 6, 1)
        await self.bot.feedback.vote(sub.id, 7, -1)  # after the staff card was posted
        shown = []

        def press(message_id, user=None):
            async def edit_message(**kw):
                shown.append(kw)
            async def send_message(**kw):
                shown.append({"error": kw})
            return SimpleNamespace(
                client=self.bot, guild=self.guild, user=user or self.owner, extras={}, message=SimpleNamespace(id=message_id),
                response=SimpleNamespace(edit_message=edit_message, send_message=send_message, is_done=lambda: False),
            )

        def votes(kw):
            return [f.value for f in kw["embed"].fields if f.name == "Votes"][0]

        staff_msg = (await self.bot.feedback.get(sub.id)).staff_message_id
        await FeedbackButton("refresh", sub.id).callback(press(staff_msg))
        self.assertEqual(votes(shown[-1]), "👍 2  ·  👎 1")
        self.assertEqual(len(shown[-1]["view"].children), 5)  # the staff buttons; no refresh button any more
        await FeedbackButton("refresh", sub.id).callback(press(staff_msg, user=self._member(41, 40)))  # trial moderator
        self.assertIn("error", shown[-1])

        await perform(self.bot, self.guild, self.owner, sub.id, "forward")
        high_msg = (await self.bot.feedback.get(sub.id)).high_message_id
        await self.bot.feedback.vote(sub.id, 8, -1)
        await FeedbackButton("refresh", sub.id).callback(press(high_msg))  # an older high staff card that still has the button
        self.assertEqual(votes(shown[-1]), "👍 2  ·  👎 2")
        self.assertEqual([c.item.custom_id.split(":")[1] for c in shown[-1]["view"].children], ["approve", "decline"])
        await FeedbackButton("refresh", sub.id).callback(press(staff_msg))  # a stale staff card: closed, no buttons
        self.assertIsNone(shown[-1]["view"])

        await perform(self.bot, self.guild, self.owner, sub.id, "approve", rating=3)
        self.assertEqual(len((await self.bot.feedback.get(sub.id)).dev_message_id and self.sent[self.DEV][0]["view"].children), 4)  # no refresh on the developer card

    async def test_buttons_survive_a_restart(self):
        from core.feedback_ui import FeedbackButton
        for custom_id in ("fb:up:3", "fb:me:3", "fb:claim:12", "fb:forward:1", "fb:details:1", "fb:duplicate:1", "fb:reject:1",
                          "fb:norepro:1", "fb:approve:1", "fb:decline:1", "fb:refresh:1", "fb:start:1", "fb:done:1",
                          "fb:defer:1", "fb:wontdo:1", "fb:down:9"):
            match = FeedbackButton.__discord_ui_compiled_template__.fullmatch(custom_id)
            self.assertIsNotNone(match, custom_id)
            item = await FeedbackButton.from_custom_id(None, None, match)
            self.assertEqual(item.item.custom_id, custom_id)

    # ── reminders ────────────────────────────────────────────────────
    async def test_reminder_lists_overdue_posts_once_a_day(self):
        from unittest.mock import PropertyMock, patch
        from bot import ModBot
        from cogs.feedback import FeedbackCog
        sub = await self._intake()
        self.bot.permissions.settings.tier_roles["senior_moderator"] = (30,)
        cog = FeedbackCog(self.bot)
        with patch.object(ModBot, "guilds", new_callable=PropertyMock, return_value=[self.guild]):
            await cog._remind()
            self.assertNotIn("content", [k for kw in self.sent[self.STAFF][1:] for k in kw])  # nothing: it isn't overdue yet
            self.assertEqual(len(self.sent[self.STAFF]), 1)
            await self.bot.db.execute("UPDATE feedback SET status_changed_at = ? WHERE id = ?", (int(time.time()) - 5 * 86400 - 60, sub.id))
            await cog._remind()
            await cog._remind()  # the same day: no second reminder
        self.assertEqual(len(self.sent[self.STAFF]), 2)
        reminder = self.sent[self.STAFF][1]
        self.assertIn("<@&30>", reminder["content"])
        self.assertIn("S-0001", reminder["embed"].description)
        self.assertIn("- 5 days", reminder["embed"].description)
        self.assertEqual(len(self.sent.get(self.HIGH, [])), 0)

    async def test_setup_and_reopen_work_on_an_already_acknowledged_interaction(self):
        """Slash commands are deferred by the command tree before they run; deferring again raises InteractionResponded."""
        from cogs.feedback import FeedbackCog
        from core.feedback_ui import perform
        cog = FeedbackCog(self.bot)
        replies = []

        async def followup(**kw):
            replies.append(kw)

        async def defer(**kw):
            raise discord.InteractionResponded(SimpleNamespace(response=None))
        interaction = SimpleNamespace(
            guild=self.guild, user=self.owner, client=self.bot, extras={},
            response=SimpleNamespace(defer=defer, send_message=defer, is_done=lambda: True),
            followup=SimpleNamespace(send=followup),
        )
        forums = {}
        for cid in (self.FORUM, self.BUGS):
            forums[cid] = self.channels[cid]
            forums[cid].flags = SimpleNamespace(require_tag=False)
        await FeedbackCog.setup_channels.callback(
            cog, interaction, forums[self.FORUM], forums[self.BUGS], self.channels[self.STAFF], self.channels[self.HIGH], self.channels[self.DEV]
        )
        self.assertEqual(replies[-1]["embed"].title, "Feedback system")
        await FeedbackCog.view.callback(cog, interaction)
        sub = await self._intake()
        await perform(self.bot, self.guild, self.owner, sub.id, "reject", note="x")
        await FeedbackCog.reopen.callback(cog, interaction, post="S-0001", note=None)
        self.assertIn("back in staff review", replies[-1]["embed"].description)
        self.assertEqual((await self.bot.feedback.get(sub.id)).status, "pending")

    async def test_posts_are_ignored_until_all_review_channels_exist(self):
        from cogs.feedback import FeedbackCog
        cog = FeedbackCog(self.bot)
        self.assertTrue(await cog._ready(1))
        await self.bot.db.set_setting(1, "feedback.dev", None)
        self.assertFalse(await cog._ready(1))


class HelpTests(unittest.IsolatedAsyncioTestCase):
    """/help: every command is documented, and what it shows follows the member's roles."""

    async def asyncSetUp(self):
        from bot import EXTENSIONS, ModBot
        self.tmp = tempfile.TemporaryDirectory()
        self.bot = ModBot(make_settings(Path(self.tmp.name)))
        await self.bot.db.connect()
        for ext in EXTENSIONS:
            await self.bot.load_extension(ext)
        from discord.ext import tasks
        for cog in self.bot.cogs.values():  # the background loops need a live connection
            for name in dir(cog):
                loop = getattr(cog, name, None)
                if isinstance(loop, tasks.Loop):
                    loop.cancel()
        self.guild = SimpleNamespace(id=1, owner_id=5)

    async def asyncTearDown(self):
        await self.bot.close()
        self.tmp.cleanup()

    def _member(self, uid, role):
        class M(discord.Member):  # type: ignore[misc]
            id = property(lambda s: uid)
            roles = property(lambda s: [SimpleNamespace(id=role)])
            guild = property(lambda s: SimpleNamespace(id=1, owner_id=5))
            def __init__(s): pass
        return M()

    def test_every_command_has_a_help_entry_and_known_keys(self):
        from core import help as h
        commands = {c.qualified_name for c in self.bot.tree.walk_commands() if isinstance(c, discord.app_commands.Command)}
        documented = {t.name for t in h.TOPICS if not t.guide}
        self.assertEqual(commands - documented, set(), "commands without a help entry")
        self.assertEqual(documented - commands, set(), "help entries for commands that don't exist")
        self.assertEqual(len(h.TOPICS), len(h.TOPIC_BY_NAME), "duplicate help names")
        for t in h.TOPICS:
            for key in t.keys + tuple(k for a in t.abilities for k in a.keys):
                self.assertIn(key, PERMISSION_KEYS, t.name)

    async def test_access_follows_the_rank(self):
        from core import help as h
        admin, senior, mod, trial, nobody = (self._member(i, r) for i, r in ((1, 20), (2, 25), (3, 30), (4, 40), (6, 99)))
        held = {n: await h.held_keys(self.bot, m) for n, m in
                (("admin", admin), ("senior", senior), ("mod", mod), ("trial", trial), ("nobody", nobody))}
        topic = h.TOPIC_BY_NAME
        for name, who, expected in (
            ("ban", "admin", True), ("ban", "senior", False), ("softban", "senior", True), ("softban", "mod", False),
            ("warn", "trial", True), ("kick", "trial", False), ("config grant", "admin", False),
            ("feedback reopen", "senior", True), ("feedback reopen", "mod", False), ("feedback info", "mod", True),
            ("help", "nobody", True), ("staff", "nobody", True), ("warn", "nobody", False), ("appeals", "nobody", True),
        ):
            self.assertEqual(h.topic_open(topic[name], held[who]), expected, (name, who))

    async def test_abilities_match_the_appeal_rules(self):
        from core import help as h
        mod = await h.held_keys(self.bot, self._member(3, 30))
        senior = await h.held_keys(self.bot, self._member(2, 25))
        admin = await h.held_keys(self.bot, self._member(1, 20))
        by_label = {a.label.split(" (")[0]: a for a in h.TOPIC_BY_NAME["appeals"].abilities}
        deny, ban, mute = by_label["Deny any appeal"], by_label["Accept a ban appeal"], by_label["Accept a mute appeal"]
        self.assertEqual([h.ability_open(a, mod) for a in (deny, ban, mute)], [True, False, True])
        self.assertEqual([h.ability_open(a, senior) for a in (deny, ban, mute)], [True, False, True])
        self.assertEqual([h.ability_open(a, admin) for a in (deny, ban, mute)], [True, True, True])

    async def test_embeds_fit_discord_limits_for_every_topic_and_rank(self):
        from core import help as h
        tree = h.tree_commands(self.bot)
        for uid, role in ((1, 10), (2, 20), (3, 25), (4, 30), (5, 40), (6, 99)):
            member = self._member(uid, role)
            held = await h.held_keys(self.bot, member)
            for topic in h.TOPICS:
                embed = await h.detail_embed(self.bot, self.guild, member, topic, tree.get(topic.name), held)
                self.assertLessEqual(len(embed), 6000, topic.name)
                self.assertTrue(all(len(f.value) <= 1024 for f in embed.fields), topic.name)
            pages = await h.overview_pages(self.bot, self.guild, member, tree, held)
            for page in pages:
                self.assertLessEqual(len(page), 6000)
                self.assertLessEqual(len(page.description or ""), 4096)

    async def test_overview_only_lists_what_you_can_use_and_locks_the_rest(self):
        from core import help as h
        tree = h.tree_commands(self.bot)
        member = self._member(6, 99)  # no staff rank
        pages = await h.overview_pages(self.bot, self.guild, member, tree)
        text = "\n".join(p.description or "" for p in pages if "Locked" not in (p.title or ""))
        locked = "\n".join(p.description or "" for p in pages if "Locked" in (p.title or ""))
        self.assertIn("`/staff`", text)
        self.assertNotIn("`/ban`", text)
        self.assertIn("`/ban`", locked)
        self.assertIn("Administrator", locked)
        head = await h.overview_pages(self.bot, self.guild, self._member(7, 10), tree)
        self.assertFalse(any("Locked" in (p.title or "") for p in head if "`/ban`" in (p.description or "") and "needs" in p.description))

    def test_unknown_names_suggest_close_matches(self):
        from core import help as h
        self.assertEqual(h.find_topic("/Config  Grant").name, "config grant")
        with self.assertRaises(ModerationError) as ctx:
            h.find_topic("bann")
        self.assertIn("`ban`", ctx.exception.message)

    def test_autocomplete_lists_usable_commands_first(self):
        from core import help as h
        names = h.autocomplete_names("", {"warn"})
        self.assertLessEqual(len(names), 25)
        labels = [label for label, _ in names]
        locked = [i for i, label in enumerate(labels) if label.endswith("🔒")]
        usable = [i for i, label in enumerate(labels) if not label.endswith("🔒")]
        self.assertIn("warn", [v for _, v in names])
        self.assertLess(max(usable), min(locked))
        self.assertEqual([v for _, v in h.autocomplete_names("config g", set())], ["config grant"])


class PublicReplyTests(unittest.IsolatedAsyncioTestCase):
    """Which commands acknowledge publicly (everyone sees the reply) and which privately."""

    async def _ephemeral(self, qualified, **settings):
        from bot import ModBot
        with tempfile.TemporaryDirectory() as tmp:
            bot = ModBot(make_settings(Path(tmp), **settings))
        calls = []

        async def defer(**kw):
            calls.append(kw)
        interaction = SimpleNamespace(
            type=discord.InteractionType.application_command, guild=SimpleNamespace(id=1), client=bot, extras={},
            data={"name": qualified.split()[0]}, command=SimpleNamespace(qualified_name=qualified),
            response=SimpleNamespace(defer=defer),
        )
        self.assertTrue(await bot.tree.interaction_check(interaction))
        self.assertEqual(interaction.extras["public_defer"], not calls[0]["ephemeral"])
        return calls[0]["ephemeral"]

    async def test_config_changes_are_public_but_lookups_stay_private(self):
        for name in ("ban", "staff", "config grant", "config revoke", "config punishmentlog", "channel appeals",
                     "feedback setup", "feedback disable", "ticket log", "ticket discord"):
            self.assertFalse(await self._ephemeral(name), name)
        for name in ("config view", "config permissions", "feedback view", "feedback list",
                     "feedback info", "feedback reopen", "modlogs", "ticket list"):
            self.assertTrue(await self._ephemeral(name), name)

    async def test_public_replies_can_be_switched_off(self):
        self.assertTrue(await self._ephemeral("config grant", public_replies=False))
        self.assertTrue(await self._ephemeral("ban", public_replies=False))


if __name__ == "__main__":
    unittest.main()
