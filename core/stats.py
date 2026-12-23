"""Who did what: staff actions counted from cases, case edits, appeals, tickets and feedback."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

WEEK_SECONDS = 7 * 24 * 60 * 60

AREAS: tuple[str, ...] = ("Moderation", "Case edits", "Appeals", "Tickets", "Feedback")

# Each query yields: actor, area, action, total, week. Parameters: (since, guild_id).
_QUERIES: tuple[str, ...] = (
    # punishments, warnings, purges, slowmode. Automatic unmutes are skipped, and so is the
    # unban / unmute case made by accepting an appeal (it is counted once, under Appeals).
    "SELECT moderator_id AS actor, 'Moderation' AS area, action, COUNT(*) AS total, SUM(created_at >= ?) AS week "
    "FROM cases WHERE guild_id = ? AND metadata NOT LIKE '%\"automatic\": true%' "
    "AND NOT (action IN ('unban', 'unmute') AND reason LIKE 'Appeal #% accepted%') "
    "GROUP BY moderator_id, action",
    "SELECT actor_id AS actor, 'Case edits' AS area, action, COUNT(*) AS total, SUM(created_at >= ?) AS week "
    "FROM case_audit WHERE guild_id = ? GROUP BY actor_id, action",
    "SELECT decided_by AS actor, 'Appeals' AS area, status AS action, COUNT(*) AS total, SUM(decided_at >= ?) AS week "
    "FROM appeals WHERE guild_id = ? AND decided_by IS NOT NULL GROUP BY decided_by, status",
    # claims made before claimed_at existed fall back to the day the ticket was opened
    "SELECT claimed_by AS actor, 'Tickets' AS area, 'claimed' AS action, COUNT(*) AS total, "
    "SUM(COALESCE(claimed_at, created_at) >= ?) AS week "
    "FROM tickets WHERE guild_id = ? AND claimed_by IS NOT NULL GROUP BY claimed_by",
    # a member closing their own ticket is not a staff action
    "SELECT closed_by AS actor, 'Tickets' AS area, 'closed' AS action, COUNT(*) AS total, SUM(closed_at >= ?) AS week "
    "FROM tickets WHERE guild_id = ? AND closed_by IS NOT NULL AND closed_by != user_id GROUP BY closed_by",
    # one per post and action, so claim / release / claim doesn't inflate the count
    "SELECT actor, 'Feedback' AS area, action, COUNT(*) AS total, SUM(last >= ?) AS week FROM ("
    "  SELECT e.actor_id AS actor, e.action, e.submission_id, MAX(e.at) AS last "
    "  FROM feedback_events e JOIN feedback f ON f.id = e.submission_id "
    "  WHERE f.guild_id = ? AND e.actor_id IS NOT NULL "
    "  AND e.action NOT IN ('created', 'replied', 'released', 'expired', 'deleted') "
    "  GROUP BY e.actor_id, e.action, e.submission_id"
    ") GROUP BY actor, action",
)


@dataclass(slots=True)
class StaffStats:
    user_id: int
    total: int = 0
    week: int = 0
    # area -> action -> (lifetime, week)
    areas: dict[str, dict[str, tuple[int, int]]] = field(default_factory=dict)


async def collect(db: Any, guild_id: int, *, exclude: frozenset[int] = frozenset(), now: int | None = None) -> dict[int, StaffStats]:
    since = (int(time.time()) if now is None else now) - WEEK_SECONDS
    result: dict[int, StaffStats] = {}
    for sql in _QUERIES:
        for row in await db.fetchall(sql, (since, guild_id)):
            actor = int(row["actor"])
            if actor in exclude:
                continue
            total, week = int(row["total"]), int(row["week"] or 0)
            stats = result.setdefault(actor, StaffStats(actor))
            stats.total += total
            stats.week += week
            stats.areas.setdefault(row["area"], {})[row["action"]] = (total, week)
    return result
