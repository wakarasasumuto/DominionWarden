"""Background maintenance of timeouts.

Every 30 seconds (and once immediately on start-up, which also catches mutes that
expired while the bot was offline) the scheduler:

* ends mutes whose ``expires_at`` has passed (removes the timeout, closes the case
  and records an automatic *unmute* case), and
* renews permanent mutes (checked hourly) - Discord caps a timeout at 28 days, so a permanent mute
  is stored as a rolling 27-day timeout that is topped up when < 3 days remain.
"""
from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import TYPE_CHECKING

import discord
from discord.ext import tasks

from core.cases import ActiveMute
from core.checks import resolve_member

if TYPE_CHECKING:
    from bot import ModBot

log = logging.getLogger(__name__)

PERMANENT_CHUNK = timedelta(days=27)
RENEW_THRESHOLD = timedelta(days=3)
RENEW_CHECK_SECONDS = 3600


class MuteScheduler:
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot
        self._next_renew_check = 0.0

    def start(self) -> None:
        if not self.tick.is_running():
            self.tick.start()

    def stop(self) -> None:
        self.tick.cancel()

    @tasks.loop(seconds=30)
    async def tick(self) -> None:
        # Never let one bad iteration kill the loop.
        try:
            now = int(time.time())
            for mute in await self.bot.cases.due_mutes(now):
                try:
                    await self._expire(mute)
                except Exception:
                    log.exception("Failed to expire mute %s/%s", mute.guild_id, mute.user_id)
            if time.monotonic() >= self._next_renew_check:
                for mute in await self.bot.cases.permanent_mutes():
                    try:
                        await self._renew(mute)
                    except Exception:
                        log.exception("Failed to renew mute %s/%s", mute.guild_id, mute.user_id)
                self._next_renew_check = time.monotonic() + RENEW_CHECK_SECONDS
        except Exception:
            log.exception("Mute scheduler iteration failed")

    @tick.before_loop
    async def _before_tick(self) -> None:
        await self.bot.wait_until_ready()
        log.info("Mute scheduler started")

    async def _expire(self, mute: ActiveMute) -> None:
        guild = self.bot.get_guild(mute.guild_id)
        if guild is None:
            return  # not cached right now (outage / bot removed); retry on the next tick
        member = await resolve_member(guild, discord.Object(id=mute.user_id))  # type: ignore[arg-type]
        if member is not None and member.is_timed_out():
            self.bot.suppress_timeout_event(guild.id, member.id)
            try:
                await member.timeout(None, reason="Mute expired")
            except discord.HTTPException as exc:
                # The timeout ends on Discord's side at the same moment anyway.
                log.warning("Could not clear timeout of %s in %s: %s", mute.user_id, guild.id, exc)

        case = await self.bot.cases.record_unmute(
            guild_id=guild.id,
            target_id=mute.user_id,
            moderator_id=self.bot.user.id,  # type: ignore[union-attr]
            reason="Mute expired automatically",
            metadata={"automatic": True, "mute_case": mute.case_id},
            only_if_case=mute.case_id,
        )
        if case is None:
            return  # somebody unmuted them in the meantime
        await self.bot.modlog.log_case(guild, case, target=member, moderator=self.bot.user)
        log.info("Mute %s expired for %s in guild %s", mute.case_id, mute.user_id, guild.id)

    async def _renew(self, mute: ActiveMute) -> None:
        guild = self.bot.get_guild(mute.guild_id)
        if guild is None:
            return
        member = guild.get_member(mute.user_id)
        if member is None:
            return  # re-applied by the join listener if they come back
        until = member.timed_out_until
        if until is not None and until - discord.utils.utcnow() > RENEW_THRESHOLD:
            return
        try:
            await member.timeout(PERMANENT_CHUNK, reason="Renewing permanent mute")
        except discord.HTTPException as exc:
            log.warning("Could not renew permanent mute of %s in %s: %s", mute.user_id, guild.id, exc)
