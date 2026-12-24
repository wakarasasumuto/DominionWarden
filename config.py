"""Central configuration.

Secrets and IDs come from ``.env``.  What each staff tier is allowed to do is
defined *here* in ``TIER_PERMISSIONS`` so it can be changed in one place.
Per-server extras can be added at runtime with ``/config grant``.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

# ── Permission keys ──────────────────────────────────────────────────
# Every command (and every sensitive button) is guarded by exactly one key.
PERMISSION_KEYS: tuple[str, ...] = (
    "ban",
    "unban",
    "kick",
    "softban",
    "mute",
    "unmute",
    "purge",
    "slowmode",
    "warn",
    "warnings",
    "modlogs",
    "warnings.remove",  # remove a single warning
    "warnings.clear",  # clear all warnings of a user
    "warnings.edit",  # edit the reason of a warning
    "modlogs.edit",  # edit a case reason / revoke / restore a warning
    "modlogs.delete",  # permanently delete a case
    "ticket",  # /ticket list | stats | forceclose, and handling any ticket
    "ticket.config",  # /ticket panel | log | discord | ingame | staffreport | category
    "appeals",  # deny appeals / accept mute appeals (accepting a ban appeal also needs "unban")
    "feedback",  # staff review of suggestions / bug reports (claim, forward, request details, duplicate, reject) + /feedback list|info
    "feedback.high",  # high staff review: approve / decline, set the priority or severity, /feedback reopen
    "feedback.dev",  # developer queue: start / finish / defer / drop an approved item
    "config",  # /config ... (log channel, role grants) and /channel ...
    "reactionroles",  # /reaction-role create | edit | delete | list
)

# ── Staff tiers ──────────────────────────────────────────────────────
TIER_ORDER: tuple[str, ...] = ("developer", "head_admin", "administrator", "senior_moderator", "moderator", "trial_moderator")

TIER_LABELS: dict[str, str] = {
    "developer": "Developer",
    "head_admin": "Head Administrator",
    "administrator": "Administrator",
    "senior_moderator": "Senior Moderator",
    "moderator": "Moderator",
    "trial_moderator": "Trial Moderator",
}

# Environment variable holding the role IDs of each tier.
TIER_ROLE_ENV: dict[str, str] = {
    "developer": "ROLE_DEVELOPER",
    "head_admin": "ROLE_HEAD_ADMIN",
    "administrator": "ROLE_ADMINISTRATOR",
    "senior_moderator": "ROLE_SENIOR_MODERATOR",
    "moderator": "ROLE_MODERATOR",
    "trial_moderator": "ROLE_TRIAL_MODERATOR",
}

# What each tier may do.  Edit freely - no command code needs to change.
#
#   Developer           everything, ranked above Head Administrator
#   Head Administrator  everything (including /config and the ticket setup)
#   Administrator       all moderation incl. ban / unban, clearing warnings, editing cases
#   Senior Moderator    everything a Moderator can do + softban, clear all warnings, edit case reasons
#   Moderator           kick, mute, purge, slowmode, warnings, appeals (mute), tickets
#   Trial Moderator     warn, view history, purge
_MODERATOR = frozenset(
    {"kick", "mute", "unmute", "purge", "slowmode", "warn", "warnings", "modlogs",
     "warnings.remove", "warnings.edit", "appeals", "ticket", "feedback"}
)

TIER_PERMISSIONS: dict[str, frozenset[str]] = {
    "developer": frozenset(PERMISSION_KEYS),
    "head_admin": frozenset(PERMISSION_KEYS),
    "administrator": frozenset(
        {
            "ban", "unban", "kick", "softban", "mute", "unmute", "purge", "slowmode",
            "warn", "warnings", "modlogs",
            "warnings.remove", "warnings.clear", "warnings.edit", "modlogs.edit", "appeals", "ticket",
            "feedback", "feedback.high", "reactionroles",
        }
    ),
    # "feedback.high" (High Staff) is Senior Moderator and up. "feedback.dev" (developer buttons) belongs
    # to the Developer tier (the Head Administrator has it too).
    "senior_moderator": _MODERATOR | {"softban", "warnings.clear", "modlogs.edit", "feedback.high"},
    "moderator": _MODERATOR,
    "trial_moderator": frozenset({"warn", "warnings", "modlogs", "purge"}),
}

# A pending appeal that nobody answered within this time is denied automatically.
APPEAL_AUTO_DENY_SECONDS = 12 * 60 * 60

# Feedback (suggestions / bug reports)
FEEDBACK_NEEDS_INFO_EXPIRE_SECONDS = 7 * 24 * 60 * 60  # a post still waiting for the author after this long is closed
# Review reminders (staff and high staff). Age = whole days in the current review status.
FEEDBACK_REMIND_FROM_DAYS = 3  # posts this old are listed in the reminder ...
FEEDBACK_REMIND_PING_DAYS = 5  # ... from this age the claimer is pinged, or the role if nobody claimed ...
FEEDBACK_REMIND_UNTIL_DAYS = 7  # ... and posts older than this are shown as "older than 7 days"
FEEDBACK_REMIND_INTERVAL_SECONDS = 5 * 24 * 60 * 60  # at most one reminder per channel in this time

# Tickets
TICKET_DELETE_AFTER_SECONDS = 7 * 86400  # closed ticket channels are removed after this
TICKET_MAX_OPEN = 3  # open tickets one member may have at the same time

# Discord hard limits
MAX_TIMEOUT_SECONDS = 28 * 24 * 60 * 60
MAX_SLOWMODE_SECONDS = 6 * 60 * 60


class ConfigError(RuntimeError):
    """Raised when the environment is misconfigured."""


@dataclass(frozen=True, slots=True)
class Settings:
    token: str
    client_id: int
    dev_guild_ids: frozenset[int]
    owner_id: int | None
    log_channel_id: int | None
    database_path: Path
    timezone: ZoneInfo
    log_level: str
    sync_commands: bool
    guild_owner_bypass: bool
    public_replies: bool
    evidence_dir: Path
    tier_roles: dict[str, frozenset[int]]


def _get_int(name: str, *, required: bool = False) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        if required:
            raise ConfigError(f"{name} is required - copy .env.example to .env and fill it in.")
        return None
    try:
        return int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a numeric ID, got {raw!r}.") from None


def _get_id_list(name: str) -> frozenset[int]:
    raw = os.getenv(name, "")
    ids: set[int] = set()
    for part in re.split(r"[,\s]+", raw.strip()):
        if not part:
            continue
        if not part.isdigit():
            raise ConfigError(f"{name} must be a comma-separated list of numeric IDs, got {part!r}.")
        ids.add(int(part))
    return frozenset(ids)


def _get_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def load_settings() -> Settings:
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token or token.startswith("your-bot-token"):
        raise ConfigError("DISCORD_TOKEN is missing - copy .env.example to .env and fill it in.")

    tz_name = os.getenv("TIMEZONE", "UTC").strip() or "UTC"
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        raise ConfigError(f"TIMEZONE {tz_name!r} is not a valid IANA timezone.") from None

    db_path = Path(os.getenv("DATABASE_PATH", "data/moderation.db").strip() or "data/moderation.db")
    if not db_path.is_absolute():
        db_path = BASE_DIR / db_path

    return Settings(
        token=token,
        client_id=_get_int("CLIENT_ID", required=True) or 0,
        dev_guild_ids=_get_id_list("DEV_GUILD_ID"),
        owner_id=_get_int("OWNER_ID"),
        log_channel_id=_get_int("LOG_CHANNEL_ID"),
        database_path=db_path,
        timezone=tz,
        log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        sync_commands=_get_bool("SYNC_COMMANDS", True),
        guild_owner_bypass=_get_bool("GUILD_OWNER_BYPASS", True),
        public_replies=_get_bool("PUBLIC_REPLIES", True),
        evidence_dir=db_path.parent / "evidence",
        tier_roles={tier: _get_id_list(env) for tier, env in TIER_ROLE_ENV.items()},
    )
