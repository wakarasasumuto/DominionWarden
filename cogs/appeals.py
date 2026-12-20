"""Registers the appeal buttons so they keep working after a restart (the logic is in core/appeal_ui.py)."""
from __future__ import annotations

from typing import TYPE_CHECKING

from discord.ext import commands

from core.appeal_ui import AppealReviewButton, AppealStartButton

if TYPE_CHECKING:
    from bot import ModBot


class AppealsCog(commands.Cog):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(AppealStartButton, AppealReviewButton)

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(AppealStartButton, AppealReviewButton)


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(AppealsCog(bot))
