"""Configurable, database-backed permission system.

Resolution order for ``has_permission(member, key)``:

1. Bot owner (``OWNER_ID``)                       -> allowed
2. Server owner (if ``GUILD_OWNER_BYPASS``)       -> allowed
3. Member has a role of a *tier* (config.py / .env) that includes ``key`` -> allowed
4. Member has a role granted ``key`` via ``/config grant`` (database)    -> allowed
5. Otherwise                                      -> denied

Discord's own Administrator permission is deliberately *not* consulted.
"""
from __future__ import annotations

import discord

from config import PERMISSION_KEYS, TIER_ORDER, TIER_PERMISSIONS, Settings
from database.manager import Database


class PermissionManager:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    # ── identity ─────────────────────────────────────────────────────
    def is_superuser(self, member: discord.abc.User | discord.Member) -> bool:
        if self.settings.owner_id is not None and member.id == self.settings.owner_id:
            return True
        guild = getattr(member, "guild", None)
        return bool(self.settings.guild_owner_bypass and guild is not None and member.id == guild.owner_id)

    def highest_tier(self, member: discord.abc.User | discord.Member) -> str | None:
        """The highest staff tier (key from ``TIER_ORDER``) the member's roles give them, or None.

        Only the env-configured tier roles count (not ``/config grant``), and the server /
        bot owner is not a tier by themselves.
        """
        if not isinstance(member, discord.Member):
            return None
        role_ids = {role.id for role in member.roles}
        for tier in TIER_ORDER:  # highest first
            if role_ids & set(self.settings.tier_roles.get(tier, ())):
                return tier
        return None

    # ── role resolution ──────────────────────────────────────────────
    def tier_role_ids(self, key: str) -> set[int]:
        """Roles from the env-configured tiers that include ``key``."""
        roles: set[int] = set()
        for tier in TIER_ORDER:
            if key in TIER_PERMISSIONS[tier]:
                roles |= set(self.settings.tier_roles.get(tier, ()))
        return roles

    async def granted_role_ids(self, guild_id: int, key: str) -> set[int]:
        rows = await self.db.fetchall(
            "SELECT role_id FROM command_permissions WHERE guild_id = ? AND permission = ?", (guild_id, key)
        )
        return {int(r["role_id"]) for r in rows}

    async def has_permission(self, member: discord.abc.User | discord.Member, key: str) -> bool:
        if key not in PERMISSION_KEYS:
            raise ValueError(f"Unknown permission key {key!r}")
        if self.is_superuser(member):
            return True
        if not isinstance(member, discord.Member):
            return False
        member_roles = {role.id for role in member.roles}
        if member_roles & self.tier_role_ids(key):
            return True
        return bool(member_roles & await self.granted_role_ids(member.guild.id, key))

    # ── runtime grants (/config grant | revoke | permissions) ────────
    async def grant(self, guild_id: int, key: str, role_id: int) -> bool:
        """Returns False if the grant already existed."""
        changed = await self.db.execute(
            "INSERT INTO command_permissions (guild_id, permission, role_id) VALUES (?, ?, ?) "
            "ON CONFLICT DO NOTHING",
            (guild_id, key, role_id),
        )
        return changed > 0

    async def revoke(self, guild_id: int, key: str, role_id: int) -> bool:
        changed = await self.db.execute(
            "DELETE FROM command_permissions WHERE guild_id = ? AND permission = ? AND role_id = ?",
            (guild_id, key, role_id),
        )
        return changed > 0

    async def grants(self, guild_id: int) -> dict[str, set[int]]:
        rows = await self.db.fetchall(
            "SELECT permission, role_id FROM command_permissions WHERE guild_id = ?", (guild_id,)
        )
        result: dict[str, set[int]] = {}
        for row in rows:
            result.setdefault(row["permission"], set()).add(int(row["role_id"]))
        return result
