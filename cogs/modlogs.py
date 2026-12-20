"""/modlogs and /case"""
from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from core.case_ui import CaseBrowser
from core.checks import require_permission

if TYPE_CHECKING:
    from bot import ModBot


class ModlogsCog(commands.Cog):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    @app_commands.command(name="modlogs", description="View (and manage) a user's moderation history")
    @app_commands.describe(user="The user whose history to show")
    @app_commands.guild_only()
    @require_permission("modlogs")
    async def modlogs(self, interaction: discord.Interaction, user: discord.User) -> None:
        guild = interaction.guild
        assert guild is not None
        browser = CaseBrowser(
            self.bot, owner_id=interaction.user.id, guild=guild, kind="modlogs",
            target_id=user.id, target_label=f"{user.name} ({user.id})",
        )
        await browser.start(interaction)

    @app_commands.command(name="case", description="Open a single case by its number")
    @app_commands.describe(case_id="The case number, e.g. 42")
    @app_commands.guild_only()
    @require_permission("modlogs")
    async def case(self, interaction: discord.Interaction, case_id: app_commands.Range[int, 1, 2_000_000_000]) -> None:
        guild = interaction.guild
        assert guild is not None
        browser = CaseBrowser(
            self.bot, owner_id=interaction.user.id, guild=guild, kind="modlogs", single_case_id=case_id
        )
        await browser.start(interaction)


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(ModlogsCog(bot))
