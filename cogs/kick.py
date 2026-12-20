"""/kick"""
from __future__ import annotations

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


class KickCog(commands.Cog):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    @app_commands.command(name="kick", description="Kick a member from the server")
    @app_commands.describe(user="The member to kick", reason="Why they are being kicked")
    @app_commands.guild_only()
    @app_commands.describe(
        evidence="Image proof (PNG, JPG, GIF or WEBP)", evidence_2="More proof (optional)", evidence_3="More proof (optional)"
    )
    @require_permission("kick")
    async def kick(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        reason: app_commands.Range[str, 1, 512] = DEFAULT_REASON,
        evidence: Optional[discord.Attachment] = None,
        evidence_2: Optional[discord.Attachment] = None,
        evidence_3: Optional[discord.Attachment] = None,
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        moderator, target = await prepare_target(interaction, user, action="kick", bot_perms=("kick_members",))
        assert isinstance(target, discord.Member)

        pending = await self.bot.evidence.collect([evidence, evidence_2, evidence_3])

        async with self.bot.guard.acquire(guild.id, target.id):
            dm_message = await notify_target(target, embeds.dm_embed(guild, "kick", reason))
            try:
                async with api_action(self.bot, interaction, "kick", target.id):
                    await target.kick(reason=audit_reason(moderator, reason))
            except ModerationError:
                await discard_dm(dm_message)
                raise
            case = await persist(
                self.bot.cases.create(
                    guild_id=guild.id, action=Action.KICK, moderator_id=moderator.id, target_id=target.id, reason=reason
                )
            )
        await finish_action(
            self.bot, interaction, case, target=target, moderator=moderator, dm_sent=dm_message is not None,
            evidence=pending,
        )


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(KickCog(bot))
