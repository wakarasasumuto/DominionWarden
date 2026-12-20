"""Exception types shared across the bot."""
from __future__ import annotations

from discord import app_commands


class ModerationError(Exception):
    """An expected failure whose message is safe to show to staff."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class HierarchyError(ModerationError):
    """Target is protected or outranks the moderator / bot."""


class BotPermissionError(ModerationError):
    """The bot lacks a Discord permission needed for the action."""


class DatabaseError(ModerationError):
    """A database operation failed (details are in the log)."""


class PermissionDenied(app_commands.CheckFailure):
    """The invoking user lacks the configured permission for a command."""

    def __init__(self, permission: str) -> None:
        super().__init__(f"Missing permission: {permission}")
        self.permission = permission
