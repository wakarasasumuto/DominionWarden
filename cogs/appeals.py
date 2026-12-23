"""Registers the appeal buttons so they keep working after a restart (the logic is in core/appeal_ui.py),
and denies appeals nobody answered in time (every 5 minutes, and once on start-up)."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from discord.ext import commands, tasks

from core.appeal_ui import AppealReviewButton, AppealStartButton, auto_deny_overdue

if TYPE_CHECKING:
    from bot import ModBot

log = logging.getLogger(__name__)


class AppealsCog(commands.Cog):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(AppealStartButton, AppealReviewButton)
        self.expire_overdue.start()

    async def cog_unload(self) -> None:
        self.expire_overdue.cancel()
        self.bot.remove_dynamic_items(AppealStartButton, AppealReviewButton)

    @tasks.loop(minutes=5)
    async def expire_overdue(self) -> None:
        # Never let one bad iteration kill the loop.
        try:
            await auto_deny_overdue(self.bot)
        except Exception:
            log.exception("Auto-deny of overdue appeals failed")

    @expire_overdue.before_loop
    async def _before_expire(self) -> None:
        await self.bot.wait_until_ready()


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(AppealsCog(bot))
