"""Appeals: storage and eligibility.

Rules enforced here (atomically, inside one transaction):

* one *pending* appeal per member and server,
* a **denied** appeal is final for that punishment (its case): it can never be appealed again,
  but a newer ban / mute (a new case) can be appealed normally,
* each appeal can be decided exactly once,
* a pending appeal nobody answers within ``APPEAL_AUTO_DENY_SECONDS`` (12 hours) is denied automatically.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Literal

import aiosqlite

from config import APPEAL_AUTO_DENY_SECONDS
from core.errors import ModerationError
from database.manager import Database

log = logging.getLogger(__name__)

APPEAL_CHANNEL_KEY = "channel.appeals"  # guild_settings key for the staff appeals channel

Kind = Literal["ban", "mute"]
Status = Literal["pending", "accepted", "denied"]

_COLUMNS = (
    "id, guild_id, user_id, case_id, kind, answers, status, channel_id, message_id, "
    "created_at, decided_by, decided_at, decision_note"
)


@dataclass(slots=True)
class Appeal:
    id: int
    guild_id: int
    user_id: int
    case_id: int
    kind: str
    answers: dict[str, str]
    status: str
    channel_id: int | None
    message_id: int | None
    created_at: int
    decided_by: int | None = None
    decided_at: int | None = None
    decision_note: str | None = None

    @classmethod
    def from_row(cls, row: aiosqlite.Row) -> "Appeal":
        try:
            answers = json.loads(row["answers"] or "{}")
        except json.JSONDecodeError:
            log.warning("Appeal %s has corrupt answers", row["id"])
            answers = {}
        return cls(
            id=row["id"], guild_id=row["guild_id"], user_id=row["user_id"], case_id=row["case_id"],
            kind=row["kind"], answers=answers, status=row["status"], channel_id=row["channel_id"],
            message_id=row["message_id"], created_at=row["created_at"], decided_by=row["decided_by"],
            decided_at=row["decided_at"], decision_note=row["decision_note"],
        )


class AppealService:
    def __init__(
        self,
        db: Database,
        auto_deny_seconds: int = APPEAL_AUTO_DENY_SECONDS,
    ) -> None:
        self.db = db
        self.auto_deny_seconds = auto_deny_seconds

    # ── eligibility ──────────────────────────────────────────────────
    async def _check(self, q: Any, guild_id: int, user_id: int, case_id: int) -> None:
        """``q`` is a Database or a transaction Session (both have ``fetchone``)."""
        pending = await q.fetchone(
            "SELECT id FROM appeals WHERE guild_id = ? AND user_id = ? AND status = 'pending' LIMIT 1",
            (guild_id, user_id),
        )
        if pending is not None:
            raise ModerationError("You already have an appeal waiting for review. Please wait for the staff team to answer it.")
        denied = await q.fetchone(
            "SELECT kind FROM appeals WHERE guild_id = ? AND user_id = ? AND case_id = ? AND status = 'denied' LIMIT 1",
            (guild_id, user_id, case_id),
        )
        if denied is not None:
            raise ModerationError(
                f"Your appeal for this {denied['kind']} was denied, so it can't be appealed again. "
                "If you are punished again in the future, you will be able to appeal that."
            )

    async def check(self, guild_id: int, user_id: int, case_id: int) -> None:
        """Raise ``ModerationError`` (with a message for the member) if they may not appeal this punishment right now."""
        await self._check(self.db, guild_id, user_id, case_id)

    # ── writing ──────────────────────────────────────────────────────
    async def create(
        self, *, guild_id: int, user_id: int, case_id: int, kind: str, answers: dict[str, str]
    ) -> Appeal:
        now = int(time.time())
        async with self.db.transaction() as tx:
            await self._check(tx, guild_id, user_id, case_id)
            new_id = await tx.insert(
                "INSERT INTO appeals (guild_id, user_id, case_id, kind, answers, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                (guild_id, user_id, case_id, kind, json.dumps(answers), now),
            )
        return Appeal(new_id, guild_id, user_id, case_id, kind, dict(answers), "pending", None, None, now)

    async def set_message(self, appeal_id: int, channel_id: int, message_id: int) -> None:
        await self.db.execute(
            "UPDATE appeals SET channel_id = ?, message_id = ? WHERE id = ?", (channel_id, message_id, appeal_id)
        )

    async def cancel(self, appeal_id: int) -> None:
        """Remove a *pending* appeal that never reached staff (message could not be posted)."""
        await self.db.execute("DELETE FROM appeals WHERE id = ? AND status = 'pending'", (appeal_id,))

    async def decide(self, appeal_id: int, status: Status, decided_by: int, note: str | None) -> Appeal:
        """Accept or deny a pending appeal (only works once)."""
        if status == "pending":
            raise ValueError("status must be 'accepted' or 'denied'")
        now = int(time.time())
        async with self.db.transaction() as tx:
            row = await tx.fetchone(f"SELECT {_COLUMNS} FROM appeals WHERE id = ?", (appeal_id,))
            if row is None:
                raise ModerationError(f"Appeal #{appeal_id} no longer exists.")
            appeal = Appeal.from_row(row)
            if appeal.status != "pending":
                raise ModerationError(f"Appeal #{appeal_id} was already {appeal.status}.")
            await tx.execute(
                "UPDATE appeals SET status = ?, decided_by = ?, decided_at = ?, decision_note = ? WHERE id = ?",
                (status, decided_by, now, note, appeal_id),
            )
            appeal.status, appeal.decided_by, appeal.decided_at, appeal.decision_note = status, decided_by, now, note
            return appeal

    # ── reading ──────────────────────────────────────────────────────
    async def get(self, appeal_id: int) -> Appeal | None:
        row = await self.db.fetchone(f"SELECT {_COLUMNS} FROM appeals WHERE id = ?", (appeal_id,))
        return Appeal.from_row(row) if row else None

    async def pending(self, guild_id: int, user_id: int) -> Appeal | None:
        row = await self.db.fetchone(
            f"SELECT {_COLUMNS} FROM appeals WHERE guild_id = ? AND user_id = ? AND status = 'pending' "
            "ORDER BY id DESC LIMIT 1",
            (guild_id, user_id),
        )
        return Appeal.from_row(row) if row else None

    async def overdue(self, now: int | None = None) -> list[Appeal]:
        """Pending appeals that have waited longer than ``auto_deny_seconds`` (oldest first)."""
        cutoff = (int(time.time()) if now is None else now) - self.auto_deny_seconds
        rows = await self.db.fetchall(
            f"SELECT {_COLUMNS} FROM appeals WHERE status = 'pending' AND created_at <= ? ORDER BY id", (cutoff,)
        )
        return [Appeal.from_row(r) for r in rows]
