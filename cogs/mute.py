"""/mute, /unmute and the listeners that keep timeouts consistent."""
from __future__ import annotations

import contextlib
import logging
import time
from datetime import timedelta
from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands

from config import MAX_TIMEOUT_SECONDS
from core.actions import api_action, audit_reason, finish_action, notify_target, persist, prepare_target
from core.appeal_ui import appeal_dm_view
from core.checks import require_permission
from core.errors import ModerationError
from core.scheduler import PERMANENT_CHUNK
from utils import embeds
from utils.duration import format_duration, is_permanent, parse_duration, stack_mute
from utils.embeds import DEFAULT_REASON

if TYPE_CHECKING:
    from bot import ModBot

log = logging.getLogger(__name__)
DURATION_SUGGESTIONS = ("10s", "5m", "30m", "1h", "12h", "1d", "7d", "28d", "permanent")


class MuteCog(commands.Cog):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    # ── /mute ────────────────────────────────────────────────────────
    @app_commands.command(name="mute", description="Time out a member (temporary or permanent)")
    @app_commands.describe(
        user="The member to mute",
        duration="e.g. 10s, 5m, 1h, 1d, 28d - or 'permanent'",
        reason="Why they are being muted",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        evidence="Image proof (PNG, JPG, GIF or WEBP)", evidence_2="More proof (optional)", evidence_3="More proof (optional)"
    )
    @require_permission("mute")
    async def mute(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        duration: app_commands.Range[str, 1, 32],
        reason: app_commands.Range[str, 1, 512] = DEFAULT_REASON,
        evidence: Optional[discord.Attachment] = None,
        evidence_2: Optional[discord.Attachment] = None,
        evidence_3: Optional[discord.Attachment] = None,
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        moderator, target = await prepare_target(interaction, user, action="mute", bot_perms=("moderate_members",))
        assert isinstance(target, discord.Member)
        if target.guild_permissions.administrator:
            raise ModerationError("Members with the Administrator permission can't be timed out by Discord.")

        permanent = is_permanent(duration)
        seconds = 0
        if not permanent:
            seconds = parse_duration(duration)
            if seconds > MAX_TIMEOUT_SECONDS:
                raise ModerationError(
                    f"Discord limits timeouts to 28 days (you asked for {format_duration(seconds)}). "
                    "Use `permanent` for a mute that lasts until you remove it."
                )

        pending = await self.bot.evidence.collect([evidence, evidence_2, evidence_3])

        async with self.bot.guard.acquire(guild.id, target.id):
            # A temporary mute on someone who is already muted adds to the time they have left
            # (10m left + /mute 5m = 15m). A permanent new mute simply replaces the old one.
            now = int(time.time())
            added = 0
            extended_from: int | None = None
            if not permanent:
                active = await self.bot.cases.get_active_mute(guild.id, target.id)
                if active is not None and active.expires_at is None:
                    raise ModerationError(
                        f"{target.mention} is already muted permanently. Use `/unmute` first if you want to give a timed mute instead."
                    )
                if active is not None and active.expires_at > now and target.is_timed_out():
                    seconds, added = stack_mute(now, active.expires_at, seconds, max_seconds=MAX_TIMEOUT_SECONDS)
                    extended_from = active.case_id
            expires_at = None if permanent else now + seconds
            timeout_for = PERMANENT_CHUNK if permanent else timedelta(seconds=seconds)
            metadata: dict = {"permanent": permanent, "seconds": seconds or None}
            if extended_from is not None:
                metadata.update(extended_from=extended_from, added_seconds=added)

            async with api_action(self.bot, interaction, "mute", target.id):
                await target.timeout(timeout_for, reason=audit_reason(moderator, reason))
            try:
                case = await persist(
                    self.bot.cases.record_mute(
                        guild_id=guild.id, target_id=target.id, moderator_id=moderator.id, reason=reason,
                        expires_at=expires_at, metadata=metadata,
                    )
                )
            except ModerationError:
                # Don't leave an untracked timeout behind.
                self.bot.suppress_timeout_event(guild.id, target.id)
                with contextlib.suppress(discord.HTTPException):
                    await target.timeout(None, reason="Rolled back: the mute could not be recorded")
                raise

        appeal_view = await appeal_dm_view(self.bot, guild, "mute")
        dm = await notify_target(
            target,
            embeds.dm_embed(
                guild, "mute", reason, expires_at=expires_at, duration=seconds, permanent=permanent,
                case_id=case.case_id, appealable=appeal_view is not None,
            ),
            view=appeal_view,
        )
        await finish_action(
            self.bot, interaction, case, target=target, moderator=moderator, dm_sent=dm is not None, evidence=pending
        )

    @mute.autocomplete("duration")
    async def _duration_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        current = current.lower()
        return [app_commands.Choice(name=s, value=s) for s in DURATION_SUGGESTIONS if current in s][:25]

    # ── /unmute ──────────────────────────────────────────────────────
    @app_commands.command(name="unmute", description="Remove a member's timeout")
    @app_commands.describe(user="The member to unmute", reason="Why they are being unmuted")
    @app_commands.guild_only()
    @require_permission("unmute")
    async def unmute(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        reason: app_commands.Range[str, 1, 512] = DEFAULT_REASON,
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        moderator, target = await prepare_target(interaction, user, action="unmute", bot_perms=("moderate_members",))
        assert isinstance(target, discord.Member)

        record = await self.bot.cases.get_active_mute(guild.id, target.id)
        if not target.is_timed_out() and record is None:
            raise ModerationError(f"{target.mention} is not currently muted.")

        async with self.bot.guard.acquire(guild.id, target.id):
            if target.is_timed_out():
                self.bot.suppress_timeout_event(guild.id, target.id)
                async with api_action(self.bot, interaction, "unmute", target.id):
                    await target.timeout(None, reason=audit_reason(moderator, reason))
            case = await persist(
                self.bot.cases.record_unmute(
                    guild_id=guild.id, target_id=target.id, moderator_id=moderator.id, reason=reason
                )
            )
        assert case is not None
        await finish_action(self.bot, interaction, case, target=target, moderator=moderator)

    # ── listeners ────────────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        """Timeouts are lost when a member leaves - re-apply an active mute if they come back."""
        try:
            mute = await self.bot.cases.get_active_mute(member.guild.id, member.id)
            if mute is None:
                return
            now = int(time.time())
            if mute.expires_at is not None and mute.expires_at <= now:
                return  # the scheduler will close it
            until = PERMANENT_CHUNK if mute.expires_at is None else timedelta(seconds=min(mute.expires_at - now, MAX_TIMEOUT_SECONDS))
            await member.timeout(until, reason="Re-applying active mute after rejoin")
            await self.bot.modlog.log_event(
                member.guild,
                title="Mute re-applied on rejoin",
                color=embeds.COLORS["mute"],
                fields=[("Target", embeds.user_line(member.id, member.name), True), ("Mute case", f"#{mute.case_id}", True)],
            )
        except discord.HTTPException:
            log.warning("Could not re-apply mute to %s in %s", member.id, member.guild.id, exc_info=True)
        except Exception:
            log.exception("Error while re-applying a mute on join")

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        """Someone removed a timeout through Discord's UI - close the record so it isn't re-applied."""
        try:
            if not before.is_timed_out() or after.is_timed_out():
                return
            if (after.guild.id, after.id) in self.bot.suppressed_timeout_events:
                return
            mute = await self.bot.cases.get_active_mute(after.guild.id, after.id)
            if mute is None:
                return
            if mute.expires_at is not None and mute.expires_at <= int(time.time()) + 5:
                return  # natural expiry
            case_id = await self.bot.cases.end_mute_record(after.guild.id, after.id)
            if case_id is None:
                return
            await self.bot.modlog.log_event(
                after.guild,
                title="Mute removed outside the bot",
                color=embeds.COLORS["unmute"],
                description="The timeout was removed through Discord directly (for example the member menu).",
                fields=[("Target", embeds.user_line(after.id, after.name), True), ("Mute case", f"#{case_id}", True)],
            )
        except Exception:
            log.exception("Error while handling a member timeout update")


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(MuteCog(bot))
