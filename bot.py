"""Entry point: python bot.py"""
from __future__ import annotations

import asyncio
import logging
import logging.handlers
import sys
import uuid
from datetime import datetime
from typing import cast

import discord
from discord import app_commands
from discord.ext import commands

from config import BASE_DIR, ConfigError, Settings, load_settings
from core.appeals import AppealService
from core.feedback import FeedbackService
from core.cases import CaseService
from core.checks import ActionGuard
from core.errors import ModerationError, PermissionDenied
from core.evidence import EvidenceService
from core.modlog import ModLogger
from core.permissions import PermissionManager
from core.scheduler import MuteScheduler
from core.tickets import TicketService
from database.manager import Database
from utils import embeds
from utils.responses import respond, respond_error

log = logging.getLogger("modbot")

# Commands whose confirmation is posted publicly in the channel (everything else is private).
PUBLIC_COMMANDS = frozenset({"ban", "unban", "kick", "softban", "mute", "unmute", "warn", "purge", "slowmode", "staff"})
PUBLIC_SUBCOMMANDS = frozenset({"feedback queue"})  # full command names that are also public
DM_COMMANDS = frozenset({"backup"})  # work in the bot's DMs instead of in a server
MESSAGE_CACHE_SIZE = 10_000  # needed to show the old text of edited / deleted messages

EXTENSIONS: tuple[str, ...] = (
    "cogs.ban",
    "cogs.kick",
    "cogs.unban",
    "cogs.softban",
    "cogs.mute",
    "cogs.purge",
    "cogs.slowmode",
    "cogs.warnings",
    "cogs.modlogs",
    "cogs.settings",
    "cogs.eventlogs",
    "cogs.appeals",
    "cogs.channels",
    "cogs.tickets",
    "cogs.feedback",
    "cogs.staff",
    "cogs.info",
    "cogs.reaction_roles",
    "cogs.help",
    "cogs.chat",
    "cogs.backup",
    # Future: "automod.<module>" extensions plug in here - see README "Extending".
)


def setup_logging(settings: Settings) -> None:
    logs_dir = BASE_DIR / "logs"
    logs_dir.mkdir(exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)-8s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    formatter.converter = lambda ts: datetime.fromtimestamp(ts, settings.timezone).timetuple()  # type: ignore[assignment]
    root = logging.getLogger()
    root.setLevel(settings.log_level)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    file = logging.handlers.RotatingFileHandler(
        logs_dir / "bot.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8"
    )
    file.setFormatter(formatter)
    root.handlers[:] = [console, file]
    logging.getLogger("discord.http").setLevel(logging.WARNING)


class ModTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.type is not discord.InteractionType.application_command:
            return True  # autocomplete etc. cannot be deferred
        if interaction.guild is None and str(interaction.data.get("name", "")) not in DM_COMMANDS:  # type: ignore[union-attr]
            await respond(interaction, embed=embeds.error_embed("Moderation commands only work inside a server."))
            return False
        # Acknowledge immediately: Discord gives only 3 seconds for the first response.
        bot = cast("ModBot", interaction.client)
        public = bot.settings.public_replies and str(interaction.data.get("name", "")) in PUBLIC_COMMANDS  # type: ignore[union-attr]
        if bot.settings.public_replies and getattr(interaction.command, "qualified_name", "") in PUBLIC_SUBCOMMANDS:
            public = True
        if interaction.guild is None:
            public = True  # keep the reply (and the backup file) in the DM history
        interaction.extras["public_defer"] = public
        try:
            await interaction.response.defer(ephemeral=not public, thinking=True)
        except discord.HTTPException as exc:
            if exc.code == 40060:
                log.warning(
                    "Interaction %s was already acknowledged by another process - is a second copy of the bot "
                    "running with the same token (for example locally AND on your host)?", interaction.id,
                )
            else:
                log.warning(
                    "Could not acknowledge interaction %s (Discord error %s): the bot answered later than 3 seconds "
                    "(slow host or network) or the interaction expired.", interaction.id, exc.code,
                )
            return False
        return True

    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        bot = cast("ModBot", interaction.client)
        original = error.original if isinstance(error, app_commands.CommandInvokeError) else error
        command = interaction.command.qualified_name if interaction.command else "unknown"
        reference: str | None = None

        if isinstance(error, PermissionDenied):
            log.info("Denied /%s for %s (%s): needs %s", command, interaction.user, interaction.user.id, error.permission)
            message = f"You don't have permission to use `/{command}`."
        elif isinstance(error, app_commands.NoPrivateMessage):
            message = "Moderation commands only work inside a server."
        elif isinstance(error, app_commands.CommandNotFound):
            message = "That command is no longer available."
        elif isinstance(error, app_commands.CommandOnCooldown):
            message = f"Please wait {int(error.retry_after) + 1} seconds before using `/{command}` again."
        elif isinstance(error, app_commands.CheckFailure):
            message = "You can't use this command."
        elif isinstance(error, app_commands.TransformerError):
            message = "One of the values you entered is invalid."
        elif isinstance(original, ModerationError):
            message = original.message
        elif isinstance(original, discord.Forbidden):
            message = "Discord refused the request - I'm missing a permission or the role hierarchy blocks it."
        elif isinstance(original, discord.NotFound):
            message = "Discord couldn't find that user, channel or message."
        elif isinstance(original, discord.HTTPException):
            message = "Discord rejected the request. Please try again in a moment."
            log.warning("Discord HTTP error in /%s: %s", command, original)
        else:
            reference = uuid.uuid4().hex[:8].upper()
            log.error("Unhandled error in /%s (ref %s)", command, reference, exc_info=original)
            message = f"An unexpected error occurred. Reference: `{reference}`"
            if interaction.guild is not None:
                await bot.modlog.log_bot(
                    interaction.guild,
                    title="Unexpected bot error",
                    color=embeds.COLORS["failure"],
                    fields=[
                        ("Command", f"`/{command}`", True),
                        ("User", embeds.user_line(interaction.user.id, interaction.user.name), True),
                        ("Reference", f"`{reference}` (see logs/bot.log)", True),
                    ],
                )
        await respond_error(interaction, embed=embeds.error_embed(message))


class ModBot(commands.Bot):
    def __init__(self, settings: Settings) -> None:
        intents = discord.Intents.default()
        intents.members = True  # privileged: enable "Server Members Intent" in the developer portal
        intents.message_content = True  # privileged: enable "Message Content Intent" (message edit/delete logs)
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            tree_cls=ModTree,
            application_id=settings.client_id,
            allowed_mentions=discord.AllowedMentions.none(),
            help_command=None,
            max_messages=MESSAGE_CACHE_SIZE,
        )
        self.settings = settings
        self.db = Database(settings.database_path)
        self.cases = CaseService(self.db)
        self.appeals = AppealService(self.db)
        self.tickets = TicketService(self.db)
        self.feedback = FeedbackService(self.db)
        self.evidence = EvidenceService(self.db, settings.evidence_dir)
        self.permissions = PermissionManager(self.db, settings)
        self.modlog = ModLogger(self)
        self.guard = ActionGuard()
        self.scheduler = MuteScheduler(self)
        self.suppressed_timeout_events: set[tuple[int, int]] = set()

    def suppress_timeout_event(self, guild_id: int, user_id: int, ttl: float = 15.0) -> None:
        """Mark a timeout change as bot-initiated so on_member_update ignores it."""
        key = (guild_id, user_id)
        self.suppressed_timeout_events.add(key)
        asyncio.get_running_loop().call_later(ttl, self.suppressed_timeout_events.discard, key)

    async def setup_hook(self) -> None:
        await self.db.connect()
        for extension in EXTENSIONS:
            await self.load_extension(extension)
            log.info("Loaded %s", extension)
        self.scheduler.start()
        if self.settings.sync_commands:
            await self._sync_commands()

    async def _sync_commands(self) -> None:
        if self.settings.dev_guild_ids:
            # DM commands only work when registered globally, so they are kept out of the server copies.
            dm_commands = [c for c in map(self.tree.get_command, DM_COMMANDS) if c is not None]
            for guild_id in self.settings.dev_guild_ids:
                guild = discord.Object(id=guild_id)
                try:
                    self.tree.copy_global_to(guild=guild)
                    for command in dm_commands:
                        self.tree.remove_command(command.name, guild=guild)
                    synced = await self.tree.sync(guild=guild)
                    log.info("Synced %d commands to guild %s", len(synced), guild_id)
                except discord.Forbidden:
                    log.error("Can't sync to guild %s - the bot isn't in that server (or was invited without the applications.commands scope).", guild_id)
                except discord.HTTPException:
                    log.exception("Command sync failed for guild %s", guild_id)
            # Commands registered globally earlier (e.g. by running once without DEV_GUILD_ID) would show up
            # next to the per-server ones. Remove them so every command appears only once.
            try:
                self.tree.clear_commands(guild=None)
                for command in dm_commands:
                    self.tree.add_command(command)
                await self.tree.sync()
                log.info("Removed leftover global commands (the per-server ones stay)")
            except discord.HTTPException:
                log.warning("Could not remove leftover global commands", exc_info=True)
        else:
            try:
                synced = await self.tree.sync()
                log.info("Synced %d global commands", len(synced))
            except discord.HTTPException:
                log.exception("Global command sync failed")

    async def on_ready(self) -> None:
        log.info("Logged in as %s (%s) in %d server(s)", self.user, self.user.id if self.user else "?", len(self.guilds))

    async def on_message(self, message: discord.Message) -> None:
        return  # slash commands only

    async def close(self) -> None:
        self.scheduler.stop()
        await super().close()
        await self.db.close()


def main() -> None:
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        sys.exit(1)
    setup_logging(settings)
    if settings.owner_id is None:
        log.warning("OWNER_ID is not set - only tier roles and the server owner will have access.")
    bot = ModBot(settings)
    try:
        bot.run(settings.token, log_handler=None)
    except discord.LoginFailure:
        log.critical("Login failed - check DISCORD_TOKEN in your .env file.")
        sys.exit(1)
    except discord.PrivilegedIntentsRequired:
        log.critical("Enable 'Server Members Intent' AND 'Message Content Intent' for your bot in the Discord Developer Portal (Bot tab).")
        sys.exit(1)


if __name__ == "__main__":
    main()
