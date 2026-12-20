"""Appeals: storage, eligibility and the cooldown after a denial.

Rules enforced here (atomically, inside one transaction):

* one *pending* appeal per member and server,
* after a **denied** appeal the member must wait ``APPEAL_COOLDOWN_SECONDS`` (14 days),
* each appeal can be decided exactly once.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Literal

import aiosqlite

from config import APPEAL_COOLDOWN_SECONDS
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
    def __init__(self, db: Database, cooldown_seconds: int = APPEAL_COOLDOWN_SECONDS) -> None:
        self.db = db
        self.cooldown_seconds = cooldown_seconds

    # ── eligibility ──────────────────────────────────────────────────
    async def _check(self, q: Any, guild_id: int, user_id: int, now: int) -> None:
        """``q`` is a Database or a transaction Session (both have ``fetchone``)."""
        pending = await q.fetchone(
            "SELECT id FROM appeals WHERE guild_id = ? AND user_id = ? AND status = 'pending' LIMIT 1",
            (guild_id, user_id),
        )
        if pending is not None:
            raise ModerationError("You already have an appeal waiting for review. Please wait for the staff team to answer it.")
        denied = await q.fetchone(
            "SELECT decided_at FROM appeals WHERE guild_id = ? AND user_id = ? AND status = 'denied' "
            "ORDER BY decided_at DESC, id DESC LIMIT 1",
            (guild_id, user_id),
        )
        if denied is not None and denied["decided_at"] is not None:
            until = int(denied["decided_at"]) + self.cooldown_seconds
            if until > now:
                raise ModerationError(
                    f"Your last appeal was denied. You can appeal again <t:{until}:R> (<t:{until}:f>)."
                )

    async def check(self, guild_id: int, user_id: int) -> None:
        """Raise ``ModerationError`` (with a message for the member) if they may not appeal right now."""
        await self._check(self.db, guild_id, user_id, int(time.time()))

    # ── writing ──────────────────────────────────────────────────────
    async def create(
        self, *, guild_id: int, user_id: int, case_id: int, kind: str, answers: dict[str, str]
    ) -> Appeal:
        now = int(time.time())
        async with self.db.transaction() as tx:
            await self._check(tx, guild_id, user_id, now)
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

    def retry_at(self, appeal: Appeal) -> int | None:
        """When the member may appeal again after this (denied) appeal."""
        if appeal.status != "denied" or appeal.decided_at is None:
            return None
        return appeal.decided_at + self.cooldown_seconds
