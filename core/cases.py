"""Case management: sequential per-guild cases, warnings, active mutes, audit trail."""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Sequence

import aiosqlite

from core.errors import ModerationError
from database.manager import Database, Session

log = logging.getLogger(__name__)


class Action(StrEnum):
    BAN = "ban"
    UNBAN = "unban"
    KICK = "kick"
    SOFTBAN = "softban"
    MUTE = "mute"
    UNMUTE = "unmute"
    WARN = "warn"
    PURGE = "purge"
    SLOWMODE = "slowmode"


def now_ts() -> int:
    return int(time.time())


@dataclass(slots=True)
class Case:
    guild_id: int
    case_id: int
    target_id: int | None
    moderator_id: int
    action: str
    reason: str
    created_at: int
    expires_at: int | None
    active: bool
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: aiosqlite.Row) -> "Case":
        try:
            metadata = json.loads(row["metadata"] or "{}")
        except json.JSONDecodeError:
            log.warning("Case %s/%s has corrupt metadata", row["guild_id"], row["case_id"])
            metadata = {}
        return cls(
            guild_id=row["guild_id"],
            case_id=row["case_id"],
            target_id=row["target_id"],
            moderator_id=row["moderator_id"],
            action=row["action"],
            reason=row["reason"],
            created_at=row["created_at"],
            expires_at=row["expires_at"],
            active=bool(row["active"]),
            metadata=metadata,
        )


@dataclass(slots=True, frozen=True)
class ActiveMute:
    guild_id: int
    user_id: int
    case_id: int
    expires_at: int | None
    applied_at: int

    @classmethod
    def from_row(cls, row: aiosqlite.Row) -> "ActiveMute":
        return cls(row["guild_id"], row["user_id"], row["case_id"], row["expires_at"], row["applied_at"])


_COLUMNS = "guild_id, case_id, target_id, moderator_id, action, reason, created_at, expires_at, active, metadata"


class CaseService:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ── internals ────────────────────────────────────────────────────
    @staticmethod
    async def _next_case_id(tx: Session, guild_id: int) -> int:
        await tx.execute(
            "INSERT INTO case_counters (guild_id, last_case_id) VALUES (?, 0) ON CONFLICT(guild_id) DO NOTHING",
            (guild_id,),
        )
        await tx.execute("UPDATE case_counters SET last_case_id = last_case_id + 1 WHERE guild_id = ?", (guild_id,))
        row = await tx.fetchone("SELECT last_case_id FROM case_counters WHERE guild_id = ?", (guild_id,))
        assert row is not None
        return int(row["last_case_id"])

    async def _create(
        self,
        tx: Session,
        *,
        guild_id: int,
        action: str,
        moderator_id: int,
        target_id: int | None,
        reason: str,
        expires_at: int | None,
        metadata: dict[str, Any] | None,
    ) -> Case:
        case_id = await self._next_case_id(tx, guild_id)
        created = now_ts()
        meta = dict(metadata or {})
        await tx.execute(
            "INSERT INTO cases (guild_id, case_id, target_id, moderator_id, action, reason, created_at, "
            "expires_at, active, metadata) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
            (guild_id, case_id, target_id, moderator_id, str(action), reason, created, expires_at, json.dumps(meta)),
        )
        return Case(guild_id, case_id, target_id, moderator_id, str(action), reason, created, expires_at, True, meta)

    @staticmethod
    async def _audit(
        tx: Session, guild_id: int, case_id: int, actor_id: int, action: str, old: str | None, new: str | None
    ) -> None:
        await tx.execute(
            "INSERT INTO case_audit (guild_id, case_id, actor_id, action, old_value, new_value, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (guild_id, case_id, actor_id, action, old, new, now_ts()),
        )

    @staticmethod
    async def _fetch(tx: Session, guild_id: int, case_id: int) -> Case | None:
        row = await tx.fetchone(
            f"SELECT {_COLUMNS} FROM cases WHERE guild_id = ? AND case_id = ?", (guild_id, case_id)
        )
        return Case.from_row(row) if row else None

    # ── creating cases ───────────────────────────────────────────────
    async def create(
        self,
        *,
        guild_id: int,
        action: str,
        moderator_id: int,
        target_id: int | None,
        reason: str,
        expires_at: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Case:
        async with self.db.transaction() as tx:
            return await self._create(
                tx, guild_id=guild_id, action=action, moderator_id=moderator_id, target_id=target_id,
                reason=reason, expires_at=expires_at, metadata=metadata,
            )

    async def record_unban(
        self, *, guild_id: int, target_id: int, moderator_id: int, reason: str, metadata: dict[str, Any] | None = None
    ) -> Case:
        """Unban case + mark earlier ban cases as lifted, atomically."""
        async with self.db.transaction() as tx:
            await tx.execute(
                "UPDATE cases SET active = 0 WHERE guild_id = ? AND target_id = ? AND action = ? AND active = 1",
                (guild_id, target_id, Action.BAN),
            )
            return await self._create(
                tx, guild_id=guild_id, action=Action.UNBAN, moderator_id=moderator_id, target_id=target_id,
                reason=reason, expires_at=None, metadata=metadata,
            )

    async def record_mute(
        self,
        *,
        guild_id: int,
        target_id: int,
        moderator_id: int,
        reason: str,
        expires_at: int | None,
        metadata: dict[str, Any] | None = None,
    ) -> Case:
        """Mute case + active-mute row.  Replaces any previous active mute for the user."""
        async with self.db.transaction() as tx:
            await tx.execute(
                "UPDATE cases SET active = 0 WHERE guild_id = ? AND target_id = ? AND action = ? AND active = 1",
                (guild_id, target_id, Action.MUTE),
            )
            case = await self._create(
                tx, guild_id=guild_id, action=Action.MUTE, moderator_id=moderator_id, target_id=target_id,
                reason=reason, expires_at=expires_at, metadata=metadata,
            )
            await tx.execute(
                "INSERT INTO active_mutes (guild_id, user_id, case_id, expires_at, applied_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(guild_id, user_id) DO UPDATE SET case_id = excluded.case_id, "
                "expires_at = excluded.expires_at, applied_at = excluded.applied_at",
                (guild_id, target_id, case.case_id, expires_at, case.created_at),
            )
        return case

    async def record_unmute(
        self,
        *,
        guild_id: int,
        target_id: int,
        moderator_id: int,
        reason: str,
        metadata: dict[str, Any] | None = None,
        only_if_case: int | None = None,
    ) -> Case | None:
        """Unmute case + clear the active mute.

        With ``only_if_case`` the unmute is only recorded if that exact mute is still
        the active one (protects the scheduler against racing with ``/unmute``).
        """
        async with self.db.transaction() as tx:
            row = await tx.fetchone(
                "SELECT case_id FROM active_mutes WHERE guild_id = ? AND user_id = ?", (guild_id, target_id)
            )
            if only_if_case is not None and (row is None or int(row["case_id"]) != only_if_case):
                return None
            await tx.execute(
                "UPDATE cases SET active = 0 WHERE guild_id = ? AND target_id = ? AND action = ? AND active = 1",
                (guild_id, target_id, Action.MUTE),
            )
            await tx.execute("DELETE FROM active_mutes WHERE guild_id = ? AND user_id = ?", (guild_id, target_id))
            return await self._create(
                tx, guild_id=guild_id, action=Action.UNMUTE, moderator_id=moderator_id, target_id=target_id,
                reason=reason, expires_at=None, metadata=metadata,
            )

    async def end_mute_record(self, guild_id: int, user_id: int) -> int | None:
        """Close an active mute without creating a case (used when it was removed outside the bot)."""
        async with self.db.transaction() as tx:
            row = await tx.fetchone(
                "SELECT case_id FROM active_mutes WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
            )
            if row is None:
                return None
            await tx.execute(
                "UPDATE cases SET active = 0 WHERE guild_id = ? AND case_id = ?", (guild_id, row["case_id"])
            )
            await tx.execute("DELETE FROM active_mutes WHERE guild_id = ? AND user_id = ?", (guild_id, user_id))
            return int(row["case_id"])

    # ── reading ──────────────────────────────────────────────────────
    async def get(self, guild_id: int, case_id: int) -> Case | None:
        row = await self.db.fetchone(
            f"SELECT {_COLUMNS} FROM cases WHERE guild_id = ? AND case_id = ?", (guild_id, case_id)
        )
        return Case.from_row(row) if row else None

    async def for_target(
        self,
        guild_id: int,
        target_id: int,
        *,
        actions: Sequence[str] | None = None,
        active_only: bool = False,
        limit: int = 1000,
    ) -> list[Case]:
        sql = f"SELECT {_COLUMNS} FROM cases WHERE guild_id = ? AND target_id = ?"
        params: list[Any] = [guild_id, target_id]
        if actions:
            sql += f" AND action IN ({','.join('?' * len(actions))})"
            params.extend(str(a) for a in actions)
        if active_only:
            sql += " AND active = 1"
        sql += " ORDER BY case_id DESC LIMIT ?"
        params.append(limit)
        return [Case.from_row(r) for r in await self.db.fetchall(sql, params)]

    async def count_active_warnings(self, guild_id: int, target_id: int) -> int:
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM cases WHERE guild_id = ? AND target_id = ? AND action = ? AND active = 1",
            (guild_id, target_id, Action.WARN),
        )
        return int(row["n"]) if row else 0

    # ── active mutes ─────────────────────────────────────────────────
    async def get_active_mute(self, guild_id: int, user_id: int) -> ActiveMute | None:
        row = await self.db.fetchone(
            "SELECT guild_id, user_id, case_id, expires_at, applied_at FROM active_mutes "
            "WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )
        return ActiveMute.from_row(row) if row else None

    async def due_mutes(self, now: int) -> list[ActiveMute]:
        rows = await self.db.fetchall(
            "SELECT guild_id, user_id, case_id, expires_at, applied_at FROM active_mutes "
            "WHERE expires_at IS NOT NULL AND expires_at <= ?",
            (now,),
        )
        return [ActiveMute.from_row(r) for r in rows]

    async def permanent_mutes(self) -> list[ActiveMute]:
        rows = await self.db.fetchall(
            "SELECT guild_id, user_id, case_id, expires_at, applied_at FROM active_mutes WHERE expires_at IS NULL"
        )
        return [ActiveMute.from_row(r) for r in rows]

    # ── case management (every change is written to case_audit) ─────
    async def update_reason(self, guild_id: int, case_id: int, new_reason: str, actor_id: int) -> tuple[str, Case]:
        async with self.db.transaction() as tx:
            case = await self._fetch(tx, guild_id, case_id)
            if case is None:
                raise ModerationError(f"Case #{case_id} no longer exists.")
            old = case.reason
            await tx.execute(
                "UPDATE cases SET reason = ? WHERE guild_id = ? AND case_id = ?", (new_reason, guild_id, case_id)
            )
            await self._audit(tx, guild_id, case_id, actor_id, "edit_reason", old, new_reason)
            case.reason = new_reason
            return old, case

    async def set_active(self, guild_id: int, case_id: int, active: bool, actor_id: int) -> Case:
        """Revoke or restore a warning."""
        async with self.db.transaction() as tx:
            case = await self._fetch(tx, guild_id, case_id)
            if case is None:
                raise ModerationError(f"Case #{case_id} no longer exists.")
            if case.action != Action.WARN:
                raise ModerationError("Only warnings can be revoked or restored.")
            if case.active == active:
                raise ModerationError(f"Case #{case_id} is already {'active' if active else 'revoked'}.")
            await tx.execute(
                "UPDATE cases SET active = ? WHERE guild_id = ? AND case_id = ?", (int(active), guild_id, case_id)
            )
            await self._audit(
                tx, guild_id, case_id, actor_id, "restore" if active else "revoke",
                "revoked" if active else "active", "active" if active else "revoked",
            )
            case.active = active
            return case

    async def revoke_all_warnings(self, guild_id: int, target_id: int, actor_id: int) -> list[Case]:
        async with self.db.transaction() as tx:
            rows = await tx.fetchall(
                f"SELECT {_COLUMNS} FROM cases WHERE guild_id = ? AND target_id = ? AND action = ? AND active = 1",
                (guild_id, target_id, Action.WARN),
            )
            cases = [Case.from_row(r) for r in rows]
            for case in cases:
                await tx.execute(
                    "UPDATE cases SET active = 0 WHERE guild_id = ? AND case_id = ?", (guild_id, case.case_id)
                )
                await self._audit(tx, guild_id, case.case_id, actor_id, "revoke", "active", "revoked (clear all)")
                case.active = False
            return cases

    async def delete(self, guild_id: int, case_id: int, actor_id: int) -> Case:
        async with self.db.transaction() as tx:
            case = await self._fetch(tx, guild_id, case_id)
            if case is None:
                raise ModerationError(f"Case #{case_id} no longer exists.")
            mute_row = await tx.fetchone(
                "SELECT 1 FROM active_mutes WHERE guild_id = ? AND case_id = ?", (guild_id, case_id)
            )
            if mute_row is not None:
                raise ModerationError("That mute is still active. Unmute the member before deleting the case.")
            await tx.execute("DELETE FROM cases WHERE guild_id = ? AND case_id = ?", (guild_id, case_id))
            snapshot = json.dumps(
                {
                    "target_id": case.target_id, "moderator_id": case.moderator_id, "action": case.action,
                    "reason": case.reason, "created_at": case.created_at, "expires_at": case.expires_at,
                    "active": case.active, "metadata": case.metadata,
                }
            )
            await self._audit(tx, guild_id, case_id, actor_id, "delete", snapshot, None)
            return case
