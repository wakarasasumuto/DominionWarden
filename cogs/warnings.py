"""/warn and /warnings"""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands

from core.actions import finish_action, notify_target, persist, prepare_target
from core.case_ui import CaseBrowser
from core.cases import Action
from core.checks import require_permission
from utils import embeds

if TYPE_CHECKING:
    from bot import ModBot


class WarningsCog(commands.Cog):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    @app_commands.command(name="warn", description="Issue a warning to a member")
    @app_commands.describe(user="The member to warn", reason="Why they are being warned")
    @app_commands.guild_only()
    @app_commands.describe(
        evidence="Image proof (PNG, JPG, GIF or WEBP)", evidence_2="More proof (optional)", evidence_3="More proof (optional)"
    )
    @require_permission("warn")
    async def warn(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        reason: app_commands.Range[str, 1, 512],
        evidence: Optional[discord.Attachment] = None,
        evidence_2: Optional[discord.Attachment] = None,
        evidence_3: Optional[discord.Attachment] = None,
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        moderator, target = await prepare_target(interaction, user, action="warn", bot_hierarchy=False)
        assert isinstance(target, discord.Member)

        pending = await self.bot.evidence.collect([evidence, evidence_2, evidence_3])

        async with self.bot.guard.acquire(guild.id, target.id):
            case = await persist(
                self.bot.cases.create(
                    guild_id=guild.id, action=Action.WARN, moderator_id=moderator.id, target_id=target.id, reason=reason
                )
            )
        total = await self.bot.cases.count_active_warnings(guild.id, target.id)
        dm = await notify_target(
            target,
            embeds.dm_embed(guild, "warn", reason, case_id=case.case_id, note=f"You now have {total} active warning(s)."),
        )
        await finish_action(
            self.bot, interaction, case, target=target, moderator=moderator, dm_sent=dm is not None,
            extra_fields=[("Active warnings", str(total), True)], evidence=pending,
        )

    @app_commands.command(name="warnings", description="View (and manage) a member's warnings")
    @app_commands.describe(user="The user whose warnings to show")
    @app_commands.guild_only()
    @require_permission("warnings")
    async def warnings(self, interaction: discord.Interaction, user: discord.User) -> None:
        guild = interaction.guild
        assert guild is not None
        browser = CaseBrowser(
            self.bot, owner_id=interaction.user.id, guild=guild, kind="warnings",
            target_id=user.id, target_label=f"{user.name} ({user.id})",
        )
        await browser.start(interaction)


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(WarningsCog(bot))
