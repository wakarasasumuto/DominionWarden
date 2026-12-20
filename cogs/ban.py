"""/ban"""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands

from core.appeal_ui import appeal_dm_view
from core.actions import api_action, audit_reason, discard_dm, finish_action, notify_target, persist, prepare_target
from core.cases import Action
from core.checks import require_permission
from core.errors import ModerationError
from utils import embeds
from utils.embeds import DEFAULT_REASON

if TYPE_CHECKING:
    from bot import ModBot


class BanCog(commands.Cog):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    @app_commands.command(name="ban", description="Permanently ban a user from the server")
    @app_commands.describe(
        user="The user to ban (they don't have to be in the server)",
        reason="Why they are being banned",
        delete_days="Also delete their messages from the last N days (0-7)",
    )
    @app_commands.guild_only()
    @app_commands.describe(
        evidence="Image proof (PNG, JPG, GIF or WEBP)", evidence_2="More proof (optional)", evidence_3="More proof (optional)"
    )
    @require_permission("ban")
    async def ban(
        self,
        interaction: discord.Interaction,
        user: discord.User,
        reason: app_commands.Range[str, 1, 512] = DEFAULT_REASON,
        delete_days: app_commands.Range[int, 0, 7] = 0,
        evidence: Optional[discord.Attachment] = None,
        evidence_2: Optional[discord.Attachment] = None,
        evidence_3: Optional[discord.Attachment] = None,
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        moderator, target = await prepare_target(
            interaction, user, action="ban", bot_perms=("ban_members",), require_member=False
        )

        pending = await self.bot.evidence.collect([evidence, evidence_2, evidence_3])

        async with self.bot.guard.acquire(guild.id, user.id):
            async with api_action(self.bot, interaction, "ban", user.id):
                try:
                    await guild.fetch_ban(user)
                    already_banned = True
                except discord.NotFound:
                    already_banned = False
            if already_banned:
                raise ModerationError("That user is already banned.")

            # DM first (afterwards they share no server with the bot), undo it if the ban fails.
            dm_message = None
            if isinstance(target, discord.Member):
                appeal_view = await appeal_dm_view(self.bot, guild, "ban")
                dm_message = await notify_target(
                    target, embeds.dm_embed(guild, "ban", reason, appealable=appeal_view is not None), view=appeal_view
                )
            try:
                async with api_action(self.bot, interaction, "ban", user.id):
                    await guild.ban(
                        user, reason=audit_reason(moderator, reason), delete_message_seconds=delete_days * 86400
                    )
            except ModerationError:
                await discard_dm(dm_message)
                raise

            case = await persist(
                self.bot.cases.create(
                    guild_id=guild.id,
                    action=Action.BAN,
                    moderator_id=moderator.id,
                    target_id=user.id,
                    reason=reason,
                    metadata={"delete_days": delete_days},
                )
            )
        dm_sent = (dm_message is not None) if isinstance(target, discord.Member) else None
        await finish_action(self.bot, interaction, case, target=user, moderator=moderator, dm_sent=dm_sent, evidence=pending)


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(BanCog(bot))
