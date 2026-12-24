"""/backup - send the bot owner a snapshot of the database, in DMs only."""
from __future__ import annotations

import asyncio
import gzip
import io
import logging
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from core.errors import ModerationError
from utils.responses import respond

if TYPE_CHECKING:
    from bot import ModBot

log = logging.getLogger(__name__)

MAX_BYTES = 10 * 1024 * 1024  # Discord's upload limit for bots in DMs


def snapshot(path: Path) -> bytes:
    """A consistent, gzipped copy of the database, safe to take while the bot is writing."""
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "backup.db"
        source, target = sqlite3.connect(path), sqlite3.connect(copy)
        try:
            source.backup(target)
        finally:
            source.close()
            target.close()
        return gzip.compress(copy.read_bytes())


def owner_only(interaction: discord.Interaction) -> bool:
    if interaction.user.id != interaction.client.settings.owner_id:  # type: ignore[attr-defined]
        raise ModerationError("Only the bot owner can use this.")
    return True


class BackupCog(commands.Cog):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    @app_commands.command(name="backup", description="Get a copy of the database (bot owner only)")
    @app_commands.allowed_installs(guilds=True, users=False)
    @app_commands.allowed_contexts(guilds=False, dms=True, private_channels=False)
    @app_commands.check(owner_only)
    async def backup(self, interaction: discord.Interaction) -> None:
        data = await asyncio.to_thread(snapshot, self.bot.settings.database_path)
        if len(data) > MAX_BYTES:
            raise ModerationError("The backup is over Discord's 10 MB limit. Use the Railway CLI to download it.")
        name = f"moderation-{datetime.now(timezone.utc):%Y-%m-%d-%H%M}.db.gz"
        await interaction.followup.send("Here is your backup.", file=discord.File(io.BytesIO(data), filename=name))
        log.info("Database backup sent to the owner")


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(BackupCog(bot))
