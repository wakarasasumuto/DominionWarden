"""/softban - ban + immediate unban to wipe a user's recent messages."""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands

from core.actions import api_action, audit_reason, discard_dm, finish_action, notify_target, persist, prepare_target
from core.cases import Action
from core.checks import require_permission
from core.errors import ModerationError
from utils import embeds
from utils.embeds import DEFAULT_REASON

if TYPE_CHECKING:
    from bot import ModBot

log = logging.getLogger(__name__)
UNBAN_ATTEMPTS = 3


class SoftbanCog(commands.Cog):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    @app_commands.command(name="softban", description="Ban and immediately unban a member to delete their recent messages")
    @app_commands.describe(
        user="The member to softban",
        reason="Why they are being softbanned",
        delete_days="Delete their messages from the last N days (1-7, default 1)",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        evidence="Image proof (PNG, JPG, GIF or WEBP)", evidence_2="More proof (optional)", evidence_3="More proof (optional)"
    )
    @require_permission("softban")
    async def softban(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        reason: app_commands.Range[str, 1, 512] = DEFAULT_REASON,
        delete_days: app_commands.Range[int, 1, 7] = 1,
        evidence: Optional[discord.Attachment] = None,
        evidence_2: Optional[discord.Attachment] = None,
        evidence_3: Optional[discord.Attachment] = None,
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        moderator, target = await prepare_target(interaction, user, action="softban", bot_perms=("ban_members",))
        assert isinstance(target, discord.Member)

        pending = await self.bot.evidence.collect([evidence, evidence_2, evidence_3])

        async with self.bot.guard.acquire(guild.id, target.id):
            dm_message = await notify_target(
                target,
                embeds.dm_embed(
                    guild, "softban", reason,
                    note="You were removed from the server and your recent messages were deleted. You may rejoin with a new invite.",
                ),
            )
            reason_text = audit_reason(moderator, f"[softban] {reason}")
            try:
                async with api_action(self.bot, interaction, "softban", target.id):
                    await guild.ban(target, reason=reason_text, delete_message_seconds=delete_days * 86400)
            except ModerationError:
                await discard_dm(dm_message)
                raise

            # The user is banned now - the unban MUST succeed, so retry before giving up.
            unbanned = False
            for attempt in range(1, UNBAN_ATTEMPTS + 1):
                try:
                    await guild.unban(target, reason=reason_text)
                    unbanned = True
                    break
                except discord.NotFound:
                    unbanned = True  # somebody already lifted it
                    break
                except discord.HTTPException as exc:
                    log.warning("Softban unban attempt %s/%s failed for %s: %s", attempt, UNBAN_ATTEMPTS, target.id, exc)
                    await asyncio.sleep(attempt)

            case = await persist(
                self.bot.cases.create(
                    guild_id=guild.id, action=Action.SOFTBAN, moderator_id=moderator.id, target_id=target.id,
                    reason=reason, metadata={"delete_days": delete_days, "unban_failed": not unbanned},
                )
            )

        extra = []
        if not unbanned:
            log.error("Softban of %s in guild %s left the user BANNED", target.id, guild.id)
            await self.bot.modlog.log_failure(
                guild, action="softban", moderator=moderator, target_id=target.id,
                error="The user was banned but the automatic unban failed - run /unban manually.",
            )
            extra.append(("Unban failed", f"{target} is still **banned**. Run `/unban {target.id}` to finish the softban.", False))
        await finish_action(
            self.bot, interaction, case, target=target, moderator=moderator,
            dm_sent=dm_message is not None, extra_fields=extra, evidence=pending,
        )


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(SoftbanCog(bot))
