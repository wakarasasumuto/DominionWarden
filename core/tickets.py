"""Tickets: the ticket types (and their forms), storage, limits and statistics.

Settings (role / category per type, the log channel) live in ``guild_settings``:

    ticket.log                 channel for opened / claimed / closed events and transcripts
    ticket.category            default category for new ticket channels
    ticket.<type>.role         staff role that handles this type (pinged, can see the channel)
    ticket.<type>.category     category for this type (overrides ticket.category)
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import aiosqlite
import discord

from core.errors import ModerationError
from database.manager import Database

log = logging.getLogger(__name__)

SETTING_LOG = "ticket.log"
SETTING_CATEGORY = "ticket.category"


def type_setting(kind: str, what: str) -> str:
    """Key of a per-type setting, e.g. ``ticket.support.role``."""
    return f"ticket.{kind}.{what}"


# ── ticket types ─────────────────────────────────────────────────────
@dataclass(frozen=True, slots=True)
class Question:
    key: str
    label: str  # shown in the form - Discord allows at most 45 characters
    style: discord.TextStyle
    required: bool = True
    max_length: int = 1000
    placeholder: str | None = None


@dataclass(frozen=True, slots=True)
class TicketType:
    key: str
    label: str
    button: str
    blurb: str
    questions: tuple[Question, ...]
    channel: str = ""  # prefix of the ticket channel name, e.g. "discord-support" -> discord-support-0042 (default: the key)


_SHORT, _LONG = discord.TextStyle.short, discord.TextStyle.paragraph

TICKET_TYPES: dict[str, TicketType] = {
    "support": TicketType(
        key="support",
        label="Discord Support",
        button="Discord Support",
        channel="discord-support",
        blurb="Questions or problems with the Discord server: roles, channels, permissions, anything on Discord.",
        questions=(
            Question("subject", "Subject", _SHORT, max_length=100),
            Question("details", "How can we help?", _LONG, placeholder="Describe the problem in as much detail as you can."),
        ),
    ),
    "report": TicketType(
        key="report",
        label="Ingame Support",
        button="Ingame Support",
        channel="ingame-support",
        blurb="Help with something in the game: problems with your account or progress, bugs, or a player breaking the rules. Proof helps a lot.",
        questions=(
            Question("player", "Ingame name or ID", _SHORT, max_length=100),
            Question("what", "What do you need help with?", _LONG),
            Question("proof", "Links to proof (optional)", _LONG, required=False, max_length=500),
        ),
    ),
    "partner": TicketType(
        key="partner",
        label="Report a Staff",
        button="Report a staff",
        channel="staff-report",
        blurb="Report a staff member for abuse of power or misconduct. Proof helps a lot.",
        questions=(
            Question("staff", "Staff member's name or ID", _SHORT, max_length=100),
            Question("what", "What happened?", _LONG),
            Question("proof", "Links to proof (optional)", _LONG, required=False, max_length=500),
        ),
    ),
}


# ── storage ──────────────────────────────────────────────────────────
@dataclass(slots=True)
class Ticket:
    id: int
    guild_id: int
    number: int
    user_id: int
    type: str
    channel_id: int | None
    status: str
    claimed_by: int | None
    created_at: int
    closed_at: int | None = None
    closed_by: int | None = None
    close_reason: str | None = None
    answers: dict[str, str] = field(default_factory=dict)

    @property
    def label(self) -> str:
        known = TICKET_TYPES.get(self.type)
        return known.label if known else self.type.title()

    @property
    def code(self) -> str:
        return f"#{self.number:04d}"

    def answer_pairs(self) -> list[tuple[str, str]]:
        """(question label, answer) in form order; only answered questions."""
        known = TICKET_TYPES.get(self.type)
        if known is None:
            return [(k, v) for k, v in self.answers.items() if v]
        return [(q.label, self.answers[q.key]) for q in known.questions if self.answers.get(q.key)]

    @classmethod
    def from_row(cls, row: aiosqlite.Row) -> "Ticket":
        try:
            answers = json.loads(row["answers"] or "{}")
        except json.JSONDecodeError:
            log.warning("Ticket %s has corrupt answers", row["id"])
            answers = {}
        return cls(
            id=row["id"], guild_id=row["guild_id"], number=row["number"], user_id=row["user_id"], type=row["type"],
            channel_id=row["channel_id"], status=row["status"], claimed_by=row["claimed_by"],
            created_at=row["created_at"], closed_at=row["closed_at"], closed_by=row["closed_by"],
            close_reason=row["close_reason"], answers=answers,
        )


class TicketService:
    def __init__(self, db: Database) -> None:
        self.db = db
        # (guild_id, user_id) pairs whose ticket channel is being created right now (double-click protection)
        self.opening: set[tuple[int, int]] = set()

    # ── creating ─────────────────────────────────────────────────────
    async def create(
        self, *, guild_id: int, user_id: int, type: str, answers: dict[str, str], max_open: int
    ) -> Ticket:
        """Reserve the next ticket number. The open-ticket limit is checked in the same transaction."""
        now = int(time.time())
        async with self.db.transaction() as tx:
            row = await tx.fetchone(
                "SELECT COUNT(*) AS n FROM tickets WHERE guild_id = ? AND user_id = ? AND status = 'open'",
                (guild_id, user_id),
            )
            if row is not None and int(row["n"]) >= max_open:
                raise ModerationError(
                    f"You already have {max_open} open tickets. Please close one (or wait for staff) before opening another."
                )
            await tx.execute(
                "INSERT INTO ticket_counters (guild_id, last_number) VALUES (?, 0) ON CONFLICT(guild_id) DO NOTHING",
                (guild_id,),
            )
            await tx.execute("UPDATE ticket_counters SET last_number = last_number + 1 WHERE guild_id = ?", (guild_id,))
            counter = await tx.fetchone("SELECT last_number FROM ticket_counters WHERE guild_id = ?", (guild_id,))
            assert counter is not None
            number = int(counter["last_number"])
            ticket_id = await tx.insert(
                "INSERT INTO tickets (guild_id, number, user_id, type, status, created_at, answers) "
                "VALUES (?, ?, ?, ?, 'open', ?, ?)",
                (guild_id, number, user_id, type, now, json.dumps(answers)),
            )
        return Ticket(ticket_id, guild_id, number, user_id, type, None, "open", None, now, answers=dict(answers))

    async def open_count(self, guild_id: int, user_id: int) -> int:
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM tickets WHERE guild_id = ? AND user_id = ? AND status = 'open'", (guild_id, user_id)
        )
        return int(row["n"]) if row else 0

    async def attach_channel(self, ticket_id: int, channel_id: int) -> None:
        await self.db.execute("UPDATE tickets SET channel_id = ? WHERE id = ?", (channel_id, ticket_id))

    async def discard(self, ticket_id: int) -> None:
        """Remove a ticket whose channel could not be created."""
        await self.db.execute("DELETE FROM tickets WHERE id = ? AND channel_id IS NULL", (ticket_id,))

    # ── reading ──────────────────────────────────────────────────────
    async def get(self, ticket_id: int) -> Ticket | None:
        row = await self.db.fetchone("SELECT * FROM tickets WHERE id = ?", (ticket_id,))
        return Ticket.from_row(row) if row else None

    async def by_number(self, guild_id: int, number: int) -> Ticket | None:
        row = await self.db.fetchone("SELECT * FROM tickets WHERE guild_id = ? AND number = ?", (guild_id, number))
        return Ticket.from_row(row) if row else None

    async def by_channel(self, channel_id: int) -> Ticket | None:
        row = await self.db.fetchone("SELECT * FROM tickets WHERE channel_id = ?", (channel_id,))
        return Ticket.from_row(row) if row else None

    async def list(
        self, guild_id: int, *, status: str | None = None, user_id: int | None = None, limit: int = 200
    ) -> list[Ticket]:
        sql = "SELECT * FROM tickets WHERE guild_id = ?"
        params: list[Any] = [guild_id]
        if status in ("open", "closed"):
            sql += " AND status = ?"
            params.append(status)
        if user_id is not None:
            sql += " AND user_id = ?"
            params.append(user_id)
        sql += " ORDER BY number DESC LIMIT ?"
        params.append(limit)
        return [Ticket.from_row(r) for r in await self.db.fetchall(sql, params)]

    # ── changing ─────────────────────────────────────────────────────
    async def claim(self, ticket_id: int, user_id: int) -> bool:
        """True if this call claimed the ticket (False if it was already claimed or closed)."""
        changed = await self.db.execute(
            "UPDATE tickets SET claimed_by = ?, claimed_at = ? WHERE id = ? AND status = 'open' AND claimed_by IS NULL",
            (user_id, int(time.time()), ticket_id),
        )
        return changed > 0

    async def close(self, ticket_id: int, closed_by: int, reason: str | None) -> bool:
        """True if this call closed the ticket (False if it was already closed)."""
        changed = await self.db.execute(
            "UPDATE tickets SET status = 'closed', closed_at = ?, closed_by = ?, close_reason = ? "
            "WHERE id = ? AND status = 'open'",
            (int(time.time()), closed_by, reason, ticket_id),
        )
        return changed > 0

    async def reopen(self, ticket_id: int) -> bool:
        """True if this call reopened a closed ticket whose channel still exists."""
        changed = await self.db.execute(
            "UPDATE tickets SET status = 'open', closed_at = NULL, closed_by = NULL, close_reason = NULL "
            "WHERE id = ? AND status = 'closed' AND channel_id IS NOT NULL",
            (ticket_id,),
        )
        return changed > 0

    async def release_channel(self, ticket_id: int) -> None:
        """Forget the channel of a closed ticket once it has been deleted."""
        await self.db.execute("UPDATE tickets SET channel_id = NULL WHERE id = ? AND status = 'closed'", (ticket_id,))

    async def closed_with_channel(self, guild_id: int, *, user_id: int | None = None) -> list[Ticket]:
        sql = "SELECT * FROM tickets WHERE guild_id = ? AND status = 'closed' AND channel_id IS NOT NULL"
        params: list[Any] = [guild_id]
        if user_id is not None:
            sql += " AND user_id = ?"
            params.append(user_id)
        return [Ticket.from_row(r) for r in await self.db.fetchall(sql, params)]

    # ── statistics ───────────────────────────────────────────────────
    async def stats(self, guild_id: int) -> dict[str, Any]:
        now = int(time.time())
        status = {r["status"]: int(r["n"]) for r in await self.db.fetchall(
            "SELECT status, COUNT(*) AS n FROM tickets WHERE guild_id = ? GROUP BY status", (guild_id,))}
        by_type = {r["type"]: int(r["n"]) for r in await self.db.fetchall(
            "SELECT type, COUNT(*) AS n FROM tickets WHERE guild_id = ? GROUP BY type ORDER BY n DESC", (guild_id,))}
        avg = await self.db.fetchone(
            "SELECT AVG(closed_at - created_at) AS s FROM tickets "
            "WHERE guild_id = ? AND status = 'closed' AND closed_at IS NOT NULL", (guild_id,))
        week = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM tickets WHERE guild_id = ? AND created_at >= ?", (guild_id, now - 7 * 86400))
        claimers = [(int(r["claimed_by"]), int(r["n"])) for r in await self.db.fetchall(
            "SELECT claimed_by, COUNT(*) AS n FROM tickets WHERE guild_id = ? AND claimed_by IS NOT NULL "
            "GROUP BY claimed_by ORDER BY n DESC LIMIT 5", (guild_id,))]
        return {
            "open": status.get("open", 0),
            "closed": status.get("closed", 0),
            "week": int(week["n"]) if week else 0,
            "avg_seconds": int(avg["s"]) if avg and avg["s"] is not None else None,
            "by_type": by_type,
            "claimers": claimers,
        }
