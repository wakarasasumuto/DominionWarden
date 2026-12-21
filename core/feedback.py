"""Feedback: suggestions and bug reports.

A member posts in a forum channel; staff review it, high staff approve it and give it a priority
(suggestions) or severity (bugs) from 1 to 5, and the developer works through the queue.

Every post has a **status**. ``TRANSITIONS`` says from which statuses each one may be entered, and
``FeedbackService.transition`` enforces it atomically, so two people clicking at the same moment can't
both decide the same post.

Channel settings live in ``guild_settings``:

    feedback.suggestions   forum for suggestions            feedback.staff   staff review channel
    feedback.bugs          forum for bug reports            feedback.high    high staff review channel
                                                            feedback.dev     developer queue channel
    feedback.log     review-logs channel (all feedback events; falls back to the bot log if unset)
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Iterable

import aiosqlite

from core.errors import ModerationError
from database.manager import Database

log = logging.getLogger(__name__)

SETTING_SUGGESTIONS = "feedback.suggestions"
SETTING_BUGS = "feedback.bugs"
SETTING_STAFF = "feedback.staff"
SETTING_HIGH = "feedback.high"
SETTING_DEV = "feedback.dev"
SETTING_LOG = "feedback.log"  # #review-logs: every feedback event is logged here instead of the bot log
SETTING_REMIND_STAFF = "feedback.remind.staff"  # unix time of the last staff reminder
SETTING_REMIND_HIGH = "feedback.remind.high"

FORUM_SETTINGS = {"suggestion": SETTING_SUGGESTIONS, "bug": SETTING_BUGS}
STAGE_SETTINGS = {"staff": SETTING_STAFF, "high": SETTING_HIGH, "dev": SETTING_DEV}

KINDS = ("suggestion", "bug")
KIND_PREFIX = {"suggestion": "S", "bug": "B"}
KIND_LABEL = {"suggestion": "Suggestion", "bug": "Bug report"}

# ── statuses ─────────────────────────────────────────────────────────
STATUS_LABELS: dict[str, str] = {
    "pending": "Pending Review",
    "needs_info": "Needs Information",
    "high_review": "High Staff Review",
    "declined": "Declined",
    "invalid": "Invalid",
    "duplicate": "Duplicate",
    "cannot_reproduce": "Cannot Reproduce",
    "queued": "Developer Queue",
    "in_progress": "In Development",
    "done": "Implemented",
    "wont_do": "Won't Do",
    "deferred": "Deferred",
}
BUG_LABELS = {"done": "Fixed", "wont_do": "Won't Fix"}  # bug reports word two statuses differently

STATUS_EMOJI: dict[str, str] = {
    "pending": "🟡", "needs_info": "🟠", "high_review": "🔵", "declined": "🔴", "invalid": "⚫",
    "duplicate": "⚪", "cannot_reproduce": "⚪", "queued": "🟢", "in_progress": "🛠️", "done": "✅",
    "wont_do": "🚫", "deferred": "⏸️",
}
STATUS_COLORS: dict[str, int] = {
    "pending": 0xBA7517, "needs_info": 0xE67E22, "high_review": 0x5865F2, "declined": 0xE74C3C, "invalid": 0x95A5A6,
    "duplicate": 0x95A5A6, "cannot_reproduce": 0x95A5A6, "queued": 0x1D9E75, "in_progress": 0x3498DB,
    "done": 0x2ECC71, "wont_do": 0x992D22, "deferred": 0x9B59B6,
}

# Statuses in which a post is finished: its thread is locked and archived (/feedback reopen undoes it).
FINAL = frozenset({"invalid", "duplicate", "cannot_reproduce", "declined", "done", "wont_do"})

# Which review card (and channel) shows a post in which statuses.
STAGE_STATUSES: dict[str, frozenset[str]] = {
    "staff": frozenset({"pending", "needs_info"}),
    "high": frozenset({"high_review"}),
    "dev": frozenset({"queued", "in_progress", "deferred"}),
}

# target status -> statuses it may be entered from
TRANSITIONS: dict[str, frozenset[str]] = {
    "needs_info": frozenset({"pending"}),
    "high_review": frozenset({"pending", "needs_info"}),
    "invalid": frozenset({"pending", "needs_info"}),
    "duplicate": frozenset({"pending", "needs_info"}),
    "cannot_reproduce": frozenset({"pending", "needs_info"}),
    "declined": frozenset({"high_review"}),
    "queued": frozenset({"high_review"}),
    "in_progress": frozenset({"queued", "deferred"}),
    "done": frozenset({"queued", "in_progress", "deferred"}),
    "deferred": frozenset({"queued", "in_progress"}),
    "wont_do": frozenset({"queued", "in_progress", "deferred"}),
    # the author answered a request for details / /feedback reopen
    "pending": frozenset(s for s in STATUS_LABELS if s != "pending"),
}

# ── priority / severity ──────────────────────────────────────────────
RATING_NAME = {"suggestion": "Priority", "bug": "Severity"}
RATING_LABELS: dict[str, dict[int, str]] = {
    "suggestion": {1: "Very Low", 2: "Low", 3: "Medium", 4: "High", 5: "Critical"},
    "bug": {1: "Trivial", 2: "Minor", 3: "Moderate", 4: "Major", 5: "Critical"},
}
RATING_HELP: dict[str, dict[int, str]] = {
    "suggestion": {
        1: "Minor cosmetic changes.",
        2: "Small but useful improvements.",
        3: "Meaningful improvements to gameplay.",
        4: "Important changes affecting a large part of the community.",
        5: "Essential changes requiring immediate attention.",
    },
    "bug": {
        1: "Minor visual issue.",
        2: "Small bug with an easy workaround.",
        3: "Affects gameplay but doesn't block it.",
        4: "Breaks a feature or affects many players.",
        5: "Server crash, data loss or exploit.",
    },
}


def status_label(kind: str, status: str) -> str:
    if kind == "bug" and status in BUG_LABELS:
        return BUG_LABELS[status]
    return STATUS_LABELS.get(status, status.replace("_", " ").title())


def rating_text(kind: str, rating: int) -> str:
    return f"{rating}/5 - {RATING_LABELS[kind].get(rating, '?')}"


def rating_tag_name(kind: str, rating: int) -> str:
    return f"{RATING_NAME[kind]} {rating}"


def statuses_for(kind: str) -> list[str]:
    """Every status a post of this kind can have (suggestions can't be 'cannot reproduce')."""
    return [s for s in STATUS_LABELS if not (kind == "suggestion" and s == "cannot_reproduce")]


def required_tags(kind: str) -> list[tuple[str, str | None]]:
    """(tag name, emoji) of every forum tag the bot manages for this kind. Discord allows 20 tags per forum."""
    tags: list[tuple[str, str | None]] = [(status_label(kind, s), STATUS_EMOJI[s]) for s in statuses_for(kind)]
    tags += [(rating_tag_name(kind, n), None) for n in range(1, 6)]
    return tags


def status_blurb(kind: str, status: str) -> str:
    bug = kind == "bug"
    return {
        "pending": "Waiting for a staff member to take a look.",
        "needs_info": "Staff need more details. Please reply in this post.",
        "high_review": "Staff checked this and passed it on for approval.",
        "declined": "This was reviewed but not approved.",
        "invalid": "This was closed as invalid.",
        "duplicate": "This has already been reported.",
        "cannot_reproduce": "Staff couldn't reproduce this bug.",
        "queued": ("Confirmed! It's in the developer's queue." if bug else "Approved! It's in the developer's queue."),
        "in_progress": "The developer is working on this.",
        "done": ("This bug has been fixed." if bug else "This has been implemented."),
        "wont_do": ("This won't be fixed." if bug else "This won't be done."),
        "deferred": "This was put on hold for now.",
    }.get(status, "")


# ── model ────────────────────────────────────────────────────────────
KEEP: Any = object()  # "leave this column as it is" marker for transition()

_COLUMNS = (
    "id, guild_id, kind, number, thread_id, author_id, title, content, status, rating, claimed_by, duplicate_of, note, "
    "status_message_id, staff_channel_id, staff_message_id, high_channel_id, high_message_id, "
    "dev_channel_id, dev_message_id, created_at, updated_at, status_changed_at"
)
_REF_COLUMNS = frozenset(
    {
        "status_message_id", "staff_channel_id", "staff_message_id", "high_channel_id", "high_message_id",
        "dev_channel_id", "dev_message_id",
    }
)


@dataclass(slots=True)
class Submission:
    id: int
    guild_id: int
    kind: str
    number: int
    thread_id: int
    author_id: int
    title: str
    content: str
    status: str
    rating: int | None
    claimed_by: int | None
    duplicate_of: int | None
    note: str | None
    status_message_id: int | None
    staff_channel_id: int | None
    staff_message_id: int | None
    high_channel_id: int | None
    high_message_id: int | None
    dev_channel_id: int | None
    dev_message_id: int | None
    created_at: int
    updated_at: int
    status_changed_at: int

    @classmethod
    def from_row(cls, row: aiosqlite.Row) -> "Submission":
        return cls(**{name: row[name] for name in cls.__slots__})

    @property
    def code(self) -> str:
        return f"{KIND_PREFIX[self.kind]}-{self.number:04d}"

    @property
    def label(self) -> str:
        return status_label(self.kind, self.status)

    @property
    def is_final(self) -> bool:
        return self.status in FINAL

    def url(self) -> str:
        return f"https://discord.com/channels/{self.guild_id}/{self.thread_id}"

    def card(self, stage: str) -> tuple[int | None, int | None]:
        """(channel id, message id) of this post's review card of a stage ('staff' | 'high' | 'dev')."""
        return getattr(self, f"{stage}_channel_id"), getattr(self, f"{stage}_message_id")


_CODE = re.compile(r"^\s*([sb])?\s*[-#]?\s*0*(\d{1,6})\s*$", re.IGNORECASE)
_LINK = re.compile(r"discord(?:app)?\.com/channels/\d+/(\d+)")


class FeedbackService:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ── creating ─────────────────────────────────────────────────────
    async def create(
        self, *, guild_id: int, kind: str, thread_id: int, author_id: int, title: str, content: str
    ) -> Submission:
        if kind not in KINDS:
            raise ValueError(f"unknown kind {kind!r}")
        now = int(time.time())
        async with self.db.transaction() as tx:
            if await tx.fetchone("SELECT id FROM feedback WHERE thread_id = ?", (thread_id,)) is not None:
                raise ModerationError("That post is already being tracked.")
            await tx.execute(
                "INSERT INTO feedback_counters (guild_id, kind, last_number) VALUES (?, ?, 0) "
                "ON CONFLICT(guild_id, kind) DO NOTHING",
                (guild_id, kind),
            )
            await tx.execute(
                "UPDATE feedback_counters SET last_number = last_number + 1 WHERE guild_id = ? AND kind = ?",
                (guild_id, kind),
            )
            counter = await tx.fetchone(
                "SELECT last_number FROM feedback_counters WHERE guild_id = ? AND kind = ?", (guild_id, kind)
            )
            assert counter is not None
            new_id = await tx.insert(
                "INSERT INTO feedback (guild_id, kind, number, thread_id, author_id, title, content, status, "
                "created_at, updated_at, status_changed_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
                (guild_id, kind, int(counter["last_number"]), thread_id, author_id, title[:200], content[:4000], now, now, now),
            )
            await tx.execute(
                "INSERT INTO feedback_events (submission_id, at, actor_id, action) VALUES (?, ?, ?, 'created')",
                (new_id, now, author_id),
            )
        sub = await self.get(new_id)
        assert sub is not None
        return sub

    # ── reading ──────────────────────────────────────────────────────
    async def get(self, sub_id: int) -> Submission | None:
        row = await self.db.fetchone(f"SELECT {_COLUMNS} FROM feedback WHERE id = ?", (sub_id,))
        return Submission.from_row(row) if row else None

    async def get_by_thread(self, thread_id: int) -> Submission | None:
        row = await self.db.fetchone(f"SELECT {_COLUMNS} FROM feedback WHERE thread_id = ?", (thread_id,))
        return Submission.from_row(row) if row else None

    async def get_by_code(self, guild_id: int, kind: str, number: int) -> Submission | None:
        row = await self.db.fetchone(
            f"SELECT {_COLUMNS} FROM feedback WHERE guild_id = ? AND kind = ? AND number = ?", (guild_id, kind, number)
        )
        return Submission.from_row(row) if row else None

    async def find(self, guild_id: int, text: str, default_kind: str | None = None) -> Submission | None:
        """Look a post up by ``S-0042`` / ``b17`` / a link to the forum post / its thread id."""
        text = text.strip()
        link = _LINK.search(text)
        if link:
            sub = await self.get_by_thread(int(link.group(1)))
            return sub if sub and sub.guild_id == guild_id else None
        if text.isdigit() and len(text) >= 15:  # a thread id
            sub = await self.get_by_thread(int(text))
            return sub if sub and sub.guild_id == guild_id else None
        match = _CODE.match(text)
        if not match:
            return None
        prefix, number = match.group(1), int(match.group(2))
        kind = {"s": "suggestion", "b": "bug"}.get((prefix or "").lower()) or default_kind
        if kind is None:  # no letter and no context: only fine when the number is unique
            rows = [await self.get_by_code(guild_id, k, number) for k in KINDS]
            found = [r for r in rows if r is not None]
            return found[0] if len(found) == 1 else None
        return await self.get_by_code(guild_id, kind, number)

    async def list(
        self, guild_id: int, *, kind: str | None = None, statuses: Iterable[str] | None = None, limit: int = 500
    ) -> list[Submission]:
        sql, params = f"SELECT {_COLUMNS} FROM feedback WHERE guild_id = ?", [guild_id]
        if kind:
            sql += " AND kind = ?"
            params.append(kind)
        wanted = list(statuses) if statuses is not None else None
        if wanted is not None:
            sql += f" AND status IN ({','.join('?' * len(wanted))})"
            params += wanted
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        params.append(limit)
        return [Submission.from_row(r) for r in await self.db.fetchall(sql, params)]

    async def queue(self, guild_id: int, kind: str | None = None) -> list[Submission]:
        """The developer queue, highest priority first (deferred items last, oldest first within a priority)."""
        sql = f"SELECT {_COLUMNS} FROM feedback WHERE guild_id = ? AND status IN ('queued', 'in_progress', 'deferred')"
        params: list[Any] = [guild_id]
        if kind:
            sql += " AND kind = ?"
            params.append(kind)
        sql += " ORDER BY (status = 'deferred'), COALESCE(rating, 0) DESC, status_changed_at, id"
        return [Submission.from_row(r) for r in await self.db.fetchall(sql, params)]

    async def waiting(self, guild_id: int, status: str, older_than: int) -> list[Submission]:
        """Posts that have been in ``status`` since before ``older_than`` (unix time), oldest first."""
        rows = await self.db.fetchall(
            f"SELECT {_COLUMNS} FROM feedback WHERE guild_id = ? AND status = ? AND status_changed_at <= ? "
            "ORDER BY status_changed_at, id",
            (guild_id, status, older_than),
        )
        return [Submission.from_row(r) for r in rows]

    async def expired_needs_info(self, older_than: int) -> list[Submission]:
        rows = await self.db.fetchall(
            f"SELECT {_COLUMNS} FROM feedback WHERE status = 'needs_info' AND status_changed_at <= ? ORDER BY id",
            (older_than,),
        )
        return [Submission.from_row(r) for r in rows]

    async def counts(self, guild_id: int) -> dict[tuple[str, str], int]:
        rows = await self.db.fetchall(
            "SELECT kind, status, COUNT(*) AS n FROM feedback WHERE guild_id = ? GROUP BY kind, status", (guild_id,)
        )
        return {(r["kind"], r["status"]): int(r["n"]) for r in rows}

    async def events(self, sub_id: int, limit: int = 12) -> list[aiosqlite.Row]:
        return await self.db.fetchall(
            "SELECT at, actor_id, action, note FROM feedback_events WHERE submission_id = ? ORDER BY id DESC LIMIT ?",
            (sub_id, limit),
        )

    async def last_event(self, sub_id: int, actions: Iterable[str]) -> aiosqlite.Row | None:
        """The newest event whose action is in ``actions``, ignoring everything before the latest reopen.

        Used to show *who* made a review decision ("Approved by ..."). After a reopen the post starts a fresh
        review, so older decisions must not show up on its cards again.
        """
        wanted = list(actions)
        if not wanted:
            return None
        return await self.db.fetchone(
            f"SELECT id, at, actor_id, action, note FROM feedback_events WHERE submission_id = ? "
            f"AND action IN ({','.join('?' * len(wanted))}) "
            "AND id > COALESCE((SELECT MAX(id) FROM feedback_events WHERE submission_id = ? AND action = 'reopen'), 0) "
            "ORDER BY id DESC LIMIT 1",
            (sub_id, *wanted, sub_id),
        )

    # ── writing ──────────────────────────────────────────────────────
    async def set_refs(self, sub_id: int, **columns: int | None) -> None:
        """Remember where the bot's messages for this post are."""
        if not columns or not set(columns) <= _REF_COLUMNS:
            raise ValueError(f"bad columns {sorted(columns)}")
        assignments = ", ".join(f"{name} = ?" for name in columns)
        await self.db.execute(f"UPDATE feedback SET {assignments} WHERE id = ?", (*columns.values(), sub_id))

    async def transition(
        self,
        sub_id: int,
        to: str,
        *,
        actor_id: int | None,
        action: str | None = None,
        note: str | None = None,
        rating: Any = KEEP,
        duplicate_of: Any = KEEP,
        clear_claim: bool = False,
    ) -> Submission:
        """Move a post to ``to`` if its current status allows it (atomic: only one of two racing clicks wins)."""
        if to not in TRANSITIONS:
            raise ValueError(f"unknown status {to!r}")
        now = int(time.time())
        async with self.db.transaction() as tx:
            row = await tx.fetchone(f"SELECT {_COLUMNS} FROM feedback WHERE id = ?", (sub_id,))
            if row is None:
                raise ModerationError("That submission no longer exists.")
            sub = Submission.from_row(row)
            if sub.status not in TRANSITIONS[to]:
                raise ModerationError(
                    f"**{sub.code}** is *{sub.label}* right now, so that isn't possible (someone may have just handled it)."
                )
            # The note always follows the latest decision (an old internal note never leaks into the next stage).
            sets = ["status = ?", "status_changed_at = ?", "updated_at = ?", "note = ?"]
            params: list[Any] = [to, now, now, note]
            if rating is not KEEP:
                sets.append("rating = ?")
                params.append(rating)
            if duplicate_of is not KEEP:
                sets.append("duplicate_of = ?")
                params.append(duplicate_of)
            if clear_claim:
                sets.append("claimed_by = NULL")
            await tx.execute(f"UPDATE feedback SET {', '.join(sets)} WHERE id = ?", (*params, sub_id))
            await tx.execute(
                "INSERT INTO feedback_events (submission_id, at, actor_id, action, note) VALUES (?, ?, ?, ?, ?)",
                (sub_id, now, actor_id, action or to, note),
            )
            row = await tx.fetchone(f"SELECT {_COLUMNS} FROM feedback WHERE id = ?", (sub_id,))
            assert row is not None
            return Submission.from_row(row)

    async def claim(self, sub_id: int, user_id: int, *, override: bool = False) -> tuple[Submission, bool]:
        """Claim (or, if it's yours already, release) a post that is waiting for staff.

        Returns the post and whether it is now claimed. Someone else's claim needs ``override``.
        """
        now = int(time.time())
        async with self.db.transaction() as tx:
            row = await tx.fetchone(f"SELECT {_COLUMNS} FROM feedback WHERE id = ?", (sub_id,))
            if row is None:
                raise ModerationError("That submission no longer exists.")
            sub = Submission.from_row(row)
            if sub.status not in STAGE_STATUSES["staff"]:
                raise ModerationError(f"**{sub.code}** is *{sub.label}* - it can't be claimed anymore.")
            if sub.claimed_by is None or (sub.claimed_by != user_id and override):
                new_owner: int | None = user_id
            elif sub.claimed_by == user_id:
                new_owner = None
            else:
                raise ModerationError(f"**{sub.code}** is already claimed by <@{sub.claimed_by}>.")
            await tx.execute(
                "UPDATE feedback SET claimed_by = ?, updated_at = ? WHERE id = ?", (new_owner, now, sub_id)
            )
            await tx.execute(
                "INSERT INTO feedback_events (submission_id, at, actor_id, action) VALUES (?, ?, ?, ?)",
                (sub_id, now, user_id, "claimed" if new_owner else "released"),
            )
            sub.claimed_by = new_owner
            return sub, new_owner is not None

    # ── votes ────────────────────────────────────────────────────────
    async def vote(self, sub_id: int, user_id: int, value: int) -> tuple[int, int]:
        """Cast / change a vote; pressing the same button again takes it back. Returns (up, down)."""
        if value not in (1, -1):
            raise ValueError("value must be 1 or -1")
        async with self.db.transaction() as tx:
            current = await tx.fetchone(
                "SELECT value FROM feedback_votes WHERE submission_id = ? AND user_id = ?", (sub_id, user_id)
            )
            if current is not None and int(current["value"]) == value:
                await tx.execute("DELETE FROM feedback_votes WHERE submission_id = ? AND user_id = ?", (sub_id, user_id))
            else:
                await tx.execute(
                    "INSERT INTO feedback_votes (submission_id, user_id, value) VALUES (?, ?, ?) "
                    "ON CONFLICT(submission_id, user_id) DO UPDATE SET value = excluded.value",
                    (sub_id, user_id, value),
                )
            row = await tx.fetchone(
                "SELECT COALESCE(SUM(value = 1), 0) AS up, COALESCE(SUM(value = -1), 0) AS down "
                "FROM feedback_votes WHERE submission_id = ?",
                (sub_id,),
            )
            assert row is not None
            return int(row["up"]), int(row["down"])

    async def votes(self, sub_id: int) -> tuple[int, int]:
        row = await self.db.fetchone(
            "SELECT COALESCE(SUM(value = 1), 0) AS up, COALESCE(SUM(value = -1), 0) AS down "
            "FROM feedback_votes WHERE submission_id = ?",
            (sub_id,),
        )
        return (int(row["up"]), int(row["down"])) if row else (0, 0)
