"""Reaction-role panels: the data model, storage and the rules for which roles may be handed out."""
from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING

import discord

from config import PERMISSION_KEYS
from core.errors import ModerationError

if TYPE_CHECKING:
    from bot import ModBot
    from database.manager import Database

MAX_PANELS = 3  # embeds that can be built and posted in one go
MAX_BUTTONS = 25  # Discord's limit for one message
DEFAULT_COLOR = 0x5865F2

MODES: dict[str, str] = {
    "toggle": "Toggle (pick any, click again to remove)",
    "single": "Single choice (only one role from this panel)",
    "add": "Get only (can't be removed with the button)",
}
STYLES: dict[str, discord.ButtonStyle] = {
    "blue": discord.ButtonStyle.primary,
    "grey": discord.ButtonStyle.secondary,
    "green": discord.ButtonStyle.success,
    "red": discord.ButtonStyle.danger,
}
# A role with any of these must never be something a member can give themselves.
DANGEROUS_PERMISSIONS = (
    "administrator", "manage_guild", "manage_roles", "manage_channels", "manage_messages", "manage_webhooks",
    "manage_nicknames", "manage_expressions", "manage_events", "manage_threads", "ban_members", "kick_members",
    "moderate_members", "mention_everyone", "view_audit_log", "mute_members", "deafen_members", "move_members",
)


@dataclass
class RoleButton:
    role_id: int
    label: str
    emoji: str = ""
    style: str = "grey"


@dataclass
class Panel:
    title: str = "Pick your roles"
    body: str = "Click a button below to get a role."
    color: int = DEFAULT_COLOR
    image: str = ""
    footer: str = ""
    mode: str = "toggle"
    buttons: list[RoleButton] = field(default_factory=list)

    def embed(self) -> discord.Embed:
        embed = discord.Embed(title=self.title or None, description=self.body or None, color=self.color)
        if self.image:
            embed.set_image(url=self.image)
        if self.footer:
            embed.set_footer(text=self.footer)
        return embed

    def button_for(self, role_id: int) -> RoleButton | None:
        return next((b for b in self.buttons if b.role_id == role_id), None)

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str) -> "Panel":
        data = json.loads(raw)
        data["buttons"] = [RoleButton(**b) for b in data.get("buttons", [])]
        return cls(**data)


# ── input validation ─────────────────────────────────────────────────
def parse_color(text: str) -> int:
    value = text.strip().lstrip("#")
    if not value:
        return DEFAULT_COLOR
    if not re.fullmatch(r"[0-9a-fA-F]{6}", value):
        raise ModerationError("The colour must be a hex code such as `#5865F2`.")
    return int(value, 16)


def parse_url(text: str) -> str:
    value = text.strip()
    if value and not re.fullmatch(r"https?://\S+\.\S+", value):
        raise ModerationError("The image must be a link starting with `http://` or `https://`.")
    return value


def parse_emoji(text: str) -> str:
    value = text.strip()
    if not value or re.fullmatch(r"<a?:\w{2,32}:\d{15,21}>", value):
        return value
    if len(value) <= 10 and any(ord(c) > 0x2000 or c == "\u00a9" or c == "\u00ae" for c in value):
        return value
    raise ModerationError("Use a real emoji (like 🎮) or a custom one in the form `<:name:id>`, not `:name:`.")


def parse_style(text: str) -> str:
    value = text.strip().lower() or "grey"
    value = {"gray": "grey"}.get(value, value)
    if value not in STYLES:
        raise ModerationError("The button colour must be `blue`, `grey`, `green` or `red`.")
    return value


_MESSAGE_RE = re.compile(r"(?:.*/channels/\d+/\d+/)?(\d{15,21})/?")


def parse_message_id(text: str) -> int:
    match = _MESSAGE_RE.fullmatch(text.strip())
    if not match:
        raise ModerationError("Pick a panel from the list, or paste its message link or ID.")
    return int(match[1])


# ── role safety ──────────────────────────────────────────────────────
async def staff_role_ids(bot: "ModBot", guild_id: int) -> set[int]:
    """Roles that give any power inside this bot (ranks from .env and /config grant)."""
    ids: set[int] = set()
    for key in PERMISSION_KEYS:
        ids |= bot.permissions.tier_role_ids(key)
    for granted in (await bot.permissions.grants(guild_id)).values():
        ids |= granted
    return ids


def unsafe_reason(role: discord.Role, staff_ids: set[int]) -> str | None:
    """Why this role can't be self-assigned, or None if it can."""
    if role.is_default():
        return "@everyone can't be assigned"
    if role.managed:
        return "it is managed by Discord or an integration"
    if role.id in staff_ids:
        return "it is a staff role"
    risky = [p for p in DANGEROUS_PERMISSIONS if getattr(role.permissions, p, False)]
    if risky:
        return "it has moderation permissions (" + ", ".join(p.replace("_", " ") for p in risky[:3]) + ")"
    if role >= role.guild.me.top_role:
        return "it is not below my highest role"
    return None


async def check_assignable(bot: "ModBot", member: discord.Member, roles: list[discord.Role]) -> None:
    """Used while building: the role must be safe AND below the person building the panel."""
    staff = await staff_role_ids(bot, member.guild.id)
    for role in roles:
        reason = unsafe_reason(role, staff)
        if reason is None and not bot.permissions.is_superuser(member) and role >= member.top_role:
            reason = "it is not below your highest role"
        if reason:
            raise ModerationError(f"{role.mention} can't be used: {reason}.")


# ── storage ──────────────────────────────────────────────────────────
@dataclass
class StoredPanel:
    message_id: int
    guild_id: int
    channel_id: int
    panel: Panel

    @property
    def jump_url(self) -> str:
        return f"https://discord.com/channels/{self.guild_id}/{self.channel_id}/{self.message_id}"


def _stored(row) -> StoredPanel:
    return StoredPanel(row["message_id"], row["guild_id"], row["channel_id"], Panel.from_json(row["data"]))


class ReactionRoleStore:
    def __init__(self, db: "Database") -> None:
        self.db = db

    async def _panel_ids(self) -> set[int]:
        """IDs of all panel messages, read once and kept on the Database so every store shares them."""
        ids = getattr(self.db, "_panel_ids", None)
        if ids is None:
            rows = await self.db.fetchall("SELECT message_id FROM reaction_panels")
            ids = self.db._panel_ids = {int(r["message_id"]) for r in rows}
        return ids

    async def save(self, message_id: int, guild_id: int, channel_id: int, panel: Panel, user_id: int) -> None:
        await self.db.execute(
            "INSERT INTO reaction_panels (message_id, guild_id, channel_id, data, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(message_id) DO UPDATE SET data = excluded.data",
            (message_id, guild_id, channel_id, panel.to_json(), user_id, int(time.time())),
        )
        (await self._panel_ids()).add(message_id)

    async def get(self, guild_id: int, message_id: int) -> StoredPanel | None:
        row = await self.db.fetchone(
            "SELECT * FROM reaction_panels WHERE guild_id = ? AND message_id = ?", (guild_id, message_id)
        )
        return _stored(row) if row else None

    async def list(self, guild_id: int) -> list[StoredPanel]:
        rows = await self.db.fetchall(
            "SELECT * FROM reaction_panels WHERE guild_id = ? ORDER BY created_at DESC, message_id DESC", (guild_id,)
        )
        return [_stored(r) for r in rows]

    async def delete(self, message_id: int) -> None:
        # Runs for every deleted message, so only write when it really was a panel.
        ids = await self._panel_ids()
        if message_id not in ids:
            return
        await self.db.execute("DELETE FROM reaction_panels WHERE message_id = ?", (message_id,))
        ids.discard(message_id)

    async def delete_channel(self, channel_id: int) -> None:
        await self.db.execute("DELETE FROM reaction_panels WHERE channel_id = ?", (channel_id,))
