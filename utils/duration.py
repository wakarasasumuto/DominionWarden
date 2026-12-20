"""Human-readable duration parsing/formatting (``30s``, ``5m``, ``1d12h`` ...)."""
from __future__ import annotations

import re

from core.errors import ModerationError

_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_FULL = re.compile(r"(?:\d{1,9}\s*[smhdw]\s*)+")
_PART = re.compile(r"(\d{1,9})\s*([smhdw])")
_MAX_SECONDS = 10 * 365 * 86400
PERMANENT_WORDS = frozenset({"perm", "permanent", "permanently", "forever", "indefinite"})


def is_permanent(text: str) -> bool:
    return text.strip().lower() in PERMANENT_WORDS


def parse_duration(text: str, *, allow_zero: bool = False) -> int:
    """Return the number of seconds described by ``text``.

    Accepts one or more ``<number><unit>`` groups with units s, m, h, d, w.
    """
    cleaned = text.strip().lower()
    if not _FULL.fullmatch(cleaned):
        raise ModerationError(
            f"I couldn't understand the duration {text[:40]!r}. Use values like `30s`, `5m`, `2h`, `1d` or `1d12h`."
        )
    total = sum(int(n) * _UNITS[u] for n, u in _PART.findall(cleaned))
    if total == 0 and not allow_zero:
        raise ModerationError("The duration must be greater than zero.")
    if total > _MAX_SECONDS:
        raise ModerationError("That duration is unreasonably long.")
    return total


def format_duration(seconds: int) -> str:
    """``93784`` -> ``1 day, 2 hours, 3 minutes, 4 seconds``."""
    parts: list[str] = []
    remaining = max(0, int(seconds))
    for name, size in (("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1)):
        qty, remaining = divmod(remaining, size)
        if qty:
            parts.append(f"{qty} {name}{'' if qty == 1 else 's'}")
    return ", ".join(parts) or "0 seconds"


def stack_mute(now: int, existing_expires_at: int | None, requested_seconds: int, *, max_seconds: int) -> tuple[int, int]:
    """Add a new temporary mute on top of the time the member already has left.

    Returns ``(total_seconds_from_now, added_seconds)``. With no running mute (or one that has
    ended) the total is just the requested time. A permanent mute can't be extended, and Discord
    caps a timeout at ``max_seconds`` from now.
    """
    remaining = max(0, existing_expires_at - now) if existing_expires_at is not None else 0
    total = remaining + requested_seconds
    if total > max_seconds:
        raise ModerationError(
            f"They already have {format_duration(remaining)} of mute left, and adding {format_duration(requested_seconds)} "
            f"would pass Discord's 28 day limit. Use a shorter time, or `permanent` for a mute that lasts until you remove it."
        )
    return total, requested_seconds if remaining else 0
