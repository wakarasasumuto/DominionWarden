"""Permission decorator, role-hierarchy validation and bot-permission checks."""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, AsyncIterator, Callable, TypeVar, cast

import discord
from discord import app_commands

from config import PERMISSION_KEYS
from core.errors import BotPermissionError, HierarchyError, ModerationError, PermissionDenied

if TYPE_CHECKING:
    from bot import ModBot

T = TypeVar("T")


# ── command permission decorator ─────────────────────────────────────
def require_permission(key: str) -> Callable[[T], T]:
    """Guard a slash command with one permission key (see config.PERMISSION_KEYS)."""
    if key not in PERMISSION_KEYS:
        raise ValueError(f"Unknown permission key {key!r}")

    async def predicate(interaction: discord.Interaction) -> bool:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            raise app_commands.NoPrivateMessage()
        bot = cast("ModBot", interaction.client)
        if not await bot.permissions.has_permission(interaction.user, key):
            raise PermissionDenied(key)
        return True

    return app_commands.check(predicate)


def require_any_permission(*keys: str) -> Callable[[T], T]:
    """Like ``require_permission`` but passes when the member has at least one of the keys."""
    for key in keys:
        if key not in PERMISSION_KEYS:
            raise ValueError(f"Unknown permission key {key!r}")

    async def predicate(interaction: discord.Interaction) -> bool:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            raise app_commands.NoPrivateMessage()
        bot = cast("ModBot", interaction.client)
        for key in keys:
            if await bot.permissions.has_permission(interaction.user, key):
                return True
        raise PermissionDenied(keys[0])

    return app_commands.check(predicate)


# ── Discord permission checks for the bot ────────────────────────────
def _pretty(name: str) -> str:
    return name.replace("_", " ").title()


def ensure_bot_permissions(guild: discord.Guild, *names: str) -> None:
    perms = guild.me.guild_permissions
    missing = [n for n in names if not getattr(perms, n)]
    if missing:
        raise BotPermissionError("I'm missing these server permissions: " + ", ".join(f"`{_pretty(n)}`" for n in missing))


def ensure_channel_permissions(channel: discord.abc.GuildChannel | discord.Thread, guild: discord.Guild, *names: str) -> None:
    perms = channel.permissions_for(guild.me)
    missing = [n for n in names if not getattr(perms, n)]
    if missing:
        raise BotPermissionError(
            f"I'm missing these permissions in {channel.mention}: " + ", ".join(f"`{_pretty(n)}`" for n in missing)
        )


# ── target validation ────────────────────────────────────────────────
async def resolve_member(guild: discord.Guild, user: discord.abc.User) -> discord.Member | None:
    """Return the guild member for ``user`` or None if they are not in the server."""
    if isinstance(user, discord.Member):
        return user
    member = guild.get_member(user.id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(user.id)
    except discord.NotFound:
        return None


def check_basic_target(bot: "ModBot", guild: discord.Guild, moderator: discord.Member, user_id: int) -> None:
    if user_id == moderator.id:
        raise HierarchyError("You can't moderate yourself.")
    if user_id == guild.me.id:
        raise HierarchyError("I can't moderate myself.")
    if user_id == guild.owner_id:
        raise HierarchyError("The server owner can't be moderated.")


def check_hierarchy(
    bot: "ModBot",
    guild: discord.Guild,
    moderator: discord.Member,
    target: discord.Member,
    *,
    bot_hierarchy: bool = True,
) -> None:
    """Raise ``HierarchyError`` if ``moderator`` (or the bot) may not act on ``target``."""
    check_basic_target(bot, guild, moderator, target.id)
    # The server owner and the configured bot owner may act on anyone below the server owner.
    if not bot.permissions.is_superuser(moderator) and target.top_role >= moderator.top_role:
        raise HierarchyError("You can't moderate someone whose highest role is equal to or above yours.")
    # Developers outrank every other staff rank, whatever the order of the Discord roles.
    if (
        not bot.permissions.is_superuser(moderator)
        and bot.permissions.highest_tier(target) == "developer"
        and bot.permissions.highest_tier(moderator) != "developer"
    ):
        raise HierarchyError("Only a Developer can moderate a Developer.")
    if bot_hierarchy and target.top_role >= guild.me.top_role:
        raise HierarchyError("My highest role isn't above that member's highest role. Move my role higher in Server Settings → Roles.")


# ── duplicate-action protection ──────────────────────────────────────
class ActionGuard:
    """Prevents two moderators acting on the same user at the same moment."""

    def __init__(self) -> None:
        self._busy: set[tuple[int, int]] = set()

    @asynccontextmanager
    async def acquire(self, guild_id: int, target_id: int) -> AsyncIterator[None]:
        key = (guild_id, target_id)
        if key in self._busy:
            raise ModerationError("Another moderation action on this user is already being processed. Try again in a moment.")
        self._busy.add(key)
        try:
            yield
        finally:
            self._busy.discard(key)
