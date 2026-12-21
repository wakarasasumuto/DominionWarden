"""Embed builders - every moderation embed is created here for consistent styling.

Style: plain factual titles, small labels above values, one accent colour per
action, no decorative emoji.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Iterable

import discord

from utils.duration import format_duration

if TYPE_CHECKING:
    from core.appeals import Appeal
    from core.cases import Case
    from core.tickets import Ticket, TicketType

Field = tuple[str, str, bool]

COLORS: dict[str, int] = {
    "ban": 0xE74C3C,
    "unban": 0x2ECC71,
    "kick": 0xE67E22,
    "softban": 0xD35400,
    "mute": 0xBA7517,
    "unmute": 0x1ABC9C,
    "warn": 0xBA7517,
    "purge": 0x3498DB,
    "slowmode": 0x9B59B6,
    "config": 0x95A5A6,
    "ticket": 0x5865F2,
    "success": 0x1D9E75,
    "error": 0xED4245,
    "info": 0x5865F2,
    "failure": 0x992D22,
}

ACTION_LABELS: dict[str, str] = {
    "ban": "Ban",
    "unban": "Unban",
    "kick": "Kick",
    "softban": "Softban",
    "mute": "Mute",
    "unmute": "Unmute",
    "warn": "Warning",
    "purge": "Purge",
    "slowmode": "Slowmode",
}

# Title of the private confirmation shown to the moderator.
RESULT_TITLES: dict[str, str] = {
    "ban": "Ban applied",
    "unban": "Ban removed",
    "kick": "Member kicked",
    "softban": "Softban applied",
    "mute": "Mute applied",
    "unmute": "Mute removed",
    "warn": "Warning issued",
    "purge": "Messages deleted",
    "slowmode": "Slowmode updated",
}

DEFAULT_REASON = "No reason provided"
DEFAULT_APPEAL_TEXT = "To appeal, contact the staff team."


def appeal_text() -> str:
    """Appeal line for DMs. Set APPEAL_TEXT in .env; set it empty to hide the line."""
    return os.environ.get("APPEAL_TEXT", DEFAULT_APPEAL_TEXT).strip()


# ── helpers ──────────────────────────────────────────────────────────
def truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def ts(unix: int, style: str = "F") -> str:
    return f"<t:{int(unix)}:{style}>"


def user_line(user_id: int, name: str | None = None) -> str:
    if name:
        return f"<@{user_id}> (`{name}` · `{user_id}`)"
    return f"<@{user_id}> (`{user_id}`)"


def avatar_of(user: object | None) -> str | None:
    """Avatar URL of a User/Member (None for unknown users)."""
    avatar = getattr(user, "display_avatar", None)
    return avatar.url if avatar is not None else None


def set_actor(embed: discord.Embed, user: object | None, fallback: str | None = None) -> None:
    """Show who performed an action (name + profile picture) at the top of an embed."""
    if user is not None:
        name = getattr(user, "display_name", None) or getattr(user, "name", None) or str(getattr(user, "id", ""))
        embed.set_author(name=name, icon_url=avatar_of(user))
    elif fallback:
        embed.set_author(name=fallback)


def mention(user_id: int) -> str:
    return f"<@{user_id}>"


def label_for(user: discord.abc.Snowflake | None) -> str | None:
    return None if user is None else mention(user.id)


def _dt(unix: int) -> datetime:
    return datetime.fromtimestamp(unix, tz=timezone.utc)


def label_action(action: str) -> str:
    return ACTION_LABELS.get(action, action.replace("_", " ").title())


# ── generic ──────────────────────────────────────────────────────────
def success_embed(description: str, *, title: str | None = None) -> discord.Embed:
    return discord.Embed(title=title, description=description, color=COLORS["success"])


def error_embed(description: str, *, title: str | None = None) -> discord.Embed:
    return discord.Embed(title=title or "Error", description=description, color=COLORS["error"])


def info_embed(description: str | None = None, *, title: str | None = None) -> discord.Embed:
    return discord.Embed(title=title, description=description, color=COLORS["info"])


def event_embed(
    title: str,
    *,
    color: int,
    description: str | None = None,
    fields: Iterable[Field] = (),
    actor: object | None = None,
    thumbnail: str | None = None,
) -> discord.Embed:
    embed = discord.Embed(title=title, description=description, color=color, timestamp=datetime.now(timezone.utc))
    set_actor(embed, actor)
    if thumbnail:
        embed.set_thumbnail(url=thumbnail)
    for name, value, inline in fields:
        embed.add_field(name=name, value=truncate(value, 1024) or "—", inline=inline)
    return embed


# ── cases ────────────────────────────────────────────────────────────
def detail_fields(case: "Case") -> list[Field]:
    """Duration / expiry / action-specific metadata fields for a case."""
    fields: list[Field] = []
    meta: dict[str, Any] = case.metadata

    if case.action == "mute":
        if case.expires_at is not None:
            fields.append(("Duration", format_duration(case.expires_at - case.created_at), True))
            fields.append(("Ends", f"{ts(case.expires_at, 'f')} ({ts(case.expires_at, 'R')})", True))
        else:
            fields.append(("Duration", "Permanent", True))
        if meta.get("extended_from") and meta.get("added_seconds"):
            fields.append(("Extended", f"+{format_duration(int(meta['added_seconds']))} on top of mute #{meta['extended_from']}", True))
    if case.action == "purge":
        if meta.get("channel_id"):
            fields.append(("Channel", f"<#{meta['channel_id']}>", True))
        if "deleted" in meta:
            fields.append(("Messages deleted", str(meta["deleted"]), True))
    if case.action == "slowmode":
        if meta.get("channel_id"):
            fields.append(("Channel", f"<#{meta['channel_id']}>", True))
        old, new = meta.get("old"), meta.get("new")
        if old is not None and new is not None:
            fmt = lambda v: "Off" if not v else format_duration(int(v))  # noqa: E731
            fields.append(("Slowmode", f"{fmt(old)} → {fmt(new)}", True))
    if case.action in {"ban", "softban"} and meta.get("delete_days"):
        fields.append(("Messages removed", f"Last {meta['delete_days']} day(s)", True))
    if case.action == "softban" and meta.get("unban_failed"):
        fields.append(("Unban failed", "The user is still banned. Use `/unban` to finish.", False))
    if case.action == "unmute" and meta.get("automatic"):
        fields.append(("Automatic", f"Mute #{meta.get('mute_case', '?')} expired", True))
    return fields


def _top_row(case: "Case", moderator: bool = True) -> list[Field]:
    """Member / Moderator / Duration - the first row of log and detail embeds."""
    row: list[Field] = []
    if case.target_id is not None:
        row.append(("Member", mention(case.target_id), True))
    if moderator:
        row.append(("Moderator", mention(case.moderator_id), True))
    return row


def case_embed(
    case: "Case",
    *,
    target: object | None = None,
    moderator: object | None = None,
    include_status: bool = True,
    evidence_url: str | None = None,
    evidence_count: int = 0,
) -> discord.Embed:
    """Used for the log channel and the case detail view."""
    embed = discord.Embed(
        title=f"{label_action(case.action)} · Case #{case.case_id}",
        color=COLORS.get(case.action, COLORS["info"]),
        timestamp=_dt(case.created_at),
    )
    set_actor(embed, moderator)
    if target is not None:
        embed.set_thumbnail(url=avatar_of(target))
    details = detail_fields(case)
    top = _top_row(case) + [f for f in details if f[0] == "Duration"]
    rest = [f for f in details if f[0] != "Duration"]
    for name, value, inline in top:
        embed.add_field(name=name, value=value, inline=inline)
    embed.add_field(name="Reason", value=truncate(case.reason, 1024), inline=False)
    for name, value, inline in rest:
        embed.add_field(name=name, value=truncate(value, 1024), inline=inline)
    if evidence_count:
        embed.add_field(name="Evidence", value=f"{evidence_count} image{'s' if evidence_count != 1 else ''} attached", inline=True)
    if include_status and case.action in {"warn", "mute", "ban"}:
        words = {"warn": ("Active", "Revoked"), "mute": ("Active", "Ended"), "ban": ("Active", "Lifted")}[case.action]
        embed.add_field(name="Status", value=words[0] if case.active else words[1], inline=True)
    if evidence_url:
        embed.set_image(url=evidence_url)
    embed.set_footer(text=f"Member ID {case.target_id}" if case.target_id is not None else f"Moderator ID {case.moderator_id}")
    return embed


def action_result_embed(
    case: "Case",
    *,
    target: object | None,
    moderator: object | None,
    dm_sent: bool | None,
    logged: bool,
    extra_fields: Iterable[Field] = (),
    evidence_url: str | None = None,
    evidence_count: int = 0,
) -> discord.Embed:
    """Confirmation shown in the channel where the command was used."""
    embed = discord.Embed(
        title=f"{RESULT_TITLES.get(case.action, label_action(case.action))} · Case #{case.case_id}",
        color=COLORS["success"],
    )
    set_actor(embed, moderator)
    if target is not None:
        embed.set_thumbnail(url=avatar_of(target))
    details = detail_fields(case)
    top: list[Field] = []
    if target is not None:
        top.append(("Member", mention(target.id), True))  # type: ignore[attr-defined]
    top += [f for f in details if f[0] == "Duration"]
    for name, value, inline in top:
        embed.add_field(name=name, value=value, inline=inline)
    embed.add_field(name="Reason", value=truncate(case.reason, 1024), inline=False)
    for name, value, inline in [f for f in details if f[0] != "Duration"] + list(extra_fields):
        embed.add_field(name=name, value=truncate(value, 1024), inline=inline)
    if evidence_count:
        embed.add_field(name="Evidence", value=f"{evidence_count} image{'s' if evidence_count != 1 else ''} attached", inline=True)
    if evidence_url:
        embed.set_image(url=evidence_url)

    notes: list[str] = []
    if dm_sent is True:
        notes.append("Member notified by DM")
    elif dm_sent is False:
        notes.append("Could not DM the member (DMs closed)")
    notes.append("Logged to the punishment log" if logged else "Could not post to the punishment log - check /config view")
    embed.set_footer(text=" · ".join(notes))
    return embed


# ── DMs ──────────────────────────────────────────────────────────────
_DM_TITLES = {
    "ban": "Banned from {guild}",
    "kick": "Removed from {guild}",
    "softban": "Removed from {guild}",
    "mute": "Muted in {guild}",
    "warn": "Warning in {guild}",
}
_DM_DEFAULT_NOTES = {
    "kick": "You can rejoin with a new invite.",
    "softban": "Your recent messages were deleted. You can rejoin with a new invite.",
}


def dm_embed(
    guild: discord.Guild,
    action: str,
    reason: str,
    *,
    expires_at: int | None = None,
    duration: int | None = None,
    permanent: bool = False,
    case_id: int | None = None,
    note: str | None = None,
    appealable: bool = False,
) -> discord.Embed:
    """DM sent to the affected member: facts first, one appeal line.

    With ``appealable`` the message carries an Appeal button, so the footer points to it
    instead of the generic ``APPEAL_TEXT``.
    """
    embed = discord.Embed(
        title=_DM_TITLES.get(action, "Moderation notice from {guild}").format(guild=guild.name),
        description=note or _DM_DEFAULT_NOTES.get(action),
        color=COLORS.get(action, COLORS["info"]),
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else None)
    if action == "mute":
        if permanent or expires_at is None:
            embed.add_field(name="Duration", value="Until a moderator removes it", inline=True)
        else:
            embed.add_field(name="Duration", value=format_duration(duration or 0), inline=True)
            embed.add_field(name="Ends", value=f"{ts(expires_at, 'f')} ({ts(expires_at, 'R')})", inline=True)
    embed.add_field(name="Reason", value=truncate(reason, 1024), inline=False)
    appeal_line = "Think this is a mistake? Use the Appeal button below." if appealable else appeal_text()
    footer = [part for part in (appeal_line, f"Case #{case_id}" if case_id is not None else "") if part]
    if footer:
        embed.set_footer(text=truncate(" · ".join(footer), 2048))
    return embed


# ── appeals ──────────────────────────────────────────────────────────
APPEAL_ANSWER_LABELS: tuple[tuple[str, str], ...] = (
    ("story", "Their side of what happened"),
    ("why", "Why it should be lifted"),
    ("extra", "Additional information"),
)


def appeal_embed(appeal: "Appeal", case: "Case | None", *, user: object | None = None) -> discord.Embed:
    """The message staff see in the appeals channel (also re-rendered after a decision)."""
    color = {"pending": COLORS["warn"], "accepted": COLORS["success"], "denied": COLORS["error"]}.get(
        appeal.status, COLORS["info"]
    )
    embed = discord.Embed(
        title=f"{appeal.kind.title()} appeal · Appeal #{appeal.id}", color=color, timestamp=_dt(appeal.created_at)
    )
    set_actor(embed, user, fallback=f"User {appeal.user_id}")
    if user is not None:
        embed.set_thumbnail(url=avatar_of(user))
    embed.add_field(name="Member", value=f"{mention(appeal.user_id)}\n`{appeal.user_id}`", inline=True)
    if case is not None:
        embed.add_field(name="Punishment", value=f"{label_action(case.action)} · Case #{case.case_id}", inline=True)
        embed.add_field(name="Moderator", value=mention(case.moderator_id), inline=True)
        embed.add_field(name="Punished", value=f"{ts(case.created_at, 'f')} ({ts(case.created_at, 'R')})", inline=True)
        for name, value, inline in detail_fields(case):
            if name in {"Duration", "Ends"}:
                embed.add_field(name=name, value=value, inline=inline)
        embed.add_field(name="Original reason", value=truncate(case.reason, 1024), inline=False)
    else:
        embed.add_field(name="Punishment", value=f"Case #{appeal.case_id} (no longer available)", inline=True)
    for key, label in APPEAL_ANSWER_LABELS:
        value = (appeal.answers.get(key) or "").strip()
        if value:
            embed.add_field(name=label, value=truncate(value, 1024), inline=False)

    if appeal.status == "pending":
        embed.add_field(name="Status", value="Waiting for review", inline=True)
    else:
        verb = "Accepted" if appeal.status == "accepted" else "Denied"
        when = f" · {ts(appeal.decided_at, 'R')}" if appeal.decided_at else ""
        by = f"by {mention(appeal.decided_by)}" if appeal.decided_by else ""
        embed.add_field(name="Status", value=f"{verb} {by}{when}".strip(), inline=False)
        if appeal.decision_note:
            embed.add_field(name="Staff note", value=truncate(appeal.decision_note, 1024), inline=False)
    embed.set_footer(text=f"Member ID {appeal.user_id}")
    return embed


def appeal_result_dm(
    guild: discord.Guild,
    appeal: "Appeal",
    *,
    accepted: bool,
    note: str | None,
    auto_hours: int | None = None,
) -> discord.Embed:
    """DM telling the member how staff decided (``auto_hours`` set = nobody answered in time)."""
    if auto_hours is not None and not accepted:
        text = (
            f"Nobody on the staff team of **{guild.name}** answered your {appeal.kind} appeal within "
            f"{auto_hours} hours, so it was denied automatically and your {appeal.kind} stays in place."
        )
    elif accepted:
        text = (
            f"You have been unbanned from **{guild.name}** and can rejoin the server."
            if appeal.kind == "ban"
            else f"Your mute in **{guild.name}** has been lifted."
        )
    else:
        text = f"The staff team of **{guild.name}** reviewed your {appeal.kind} appeal and decided to keep it in place."
    embed = discord.Embed(
        title="Your appeal was accepted" if accepted else "Your appeal was denied",
        description=text,
        color=COLORS["success"] if accepted else COLORS["error"],
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else None)
    if note:
        embed.add_field(name="Message from staff", value=truncate(note, 1024), inline=False)
    if not accepted:
        embed.add_field(
            name="Appealing again",
            value=f"This {appeal.kind} can't be appealed again. If you are punished in the future, you can appeal that.",
            inline=False,
        )
    embed.set_footer(text=f"Appeal #{appeal.id}")
    return embed


# ── tickets ──────────────────────────────────────────────────────────
def ticket_panel_embed(title: str, description: str, types: "list[TicketType]") -> discord.Embed:
    """The message with the "open a ticket" buttons."""
    embed = discord.Embed(title=title, description=description, color=COLORS["ticket"])
    for t in types:
        embed.add_field(name=t.label, value=t.blurb, inline=False)
    return embed


def ticket_embed(
    ticket: "Ticket", opener: object | None, *, claimed_by: int | None = None
) -> discord.Embed:
    """First message inside a ticket channel (updated when the ticket is claimed)."""
    embed = discord.Embed(
        title=f"{ticket.label} · Ticket {ticket.code}",
        color=COLORS["success"] if claimed_by else COLORS["ticket"],
        timestamp=_dt(ticket.created_at),
    )
    set_actor(embed, opener, fallback=f"User {ticket.user_id}")
    if opener is not None:
        embed.set_thumbnail(url=avatar_of(opener))
    embed.add_field(name="Opened by", value=mention(ticket.user_id), inline=True)
    embed.add_field(name="Status", value=f"Claimed by {mention(claimed_by)}" if claimed_by else "Waiting for staff", inline=True)
    for label, value in ticket.answer_pairs():
        embed.add_field(name=label, value=truncate(value, 1024), inline=False)
    embed.set_footer(text=f"User ID {ticket.user_id}")
    return embed


def ticket_closed_embed(
    ticket: "Ticket", opener: object | None, *, closed_by: int, reason: str | None, messages: int | None = None
) -> discord.Embed:
    """Posted to the ticket log (with the transcript) and sent to the member by DM."""
    embed = discord.Embed(
        title=f"{ticket.label} · Ticket {ticket.code} closed",
        color=COLORS["unmute"],
        timestamp=datetime.now(timezone.utc),
    )
    set_actor(embed, opener, fallback=f"User {ticket.user_id}")
    if opener is not None:
        embed.set_thumbnail(url=avatar_of(opener))
    embed.add_field(name="Opened by", value=mention(ticket.user_id), inline=True)
    embed.add_field(name="Closed by", value=mention(closed_by), inline=True)
    embed.add_field(name="Claimed by", value=mention(ticket.claimed_by) if ticket.claimed_by else "Nobody", inline=True)
    embed.add_field(name="Opened", value=f"{ts(ticket.created_at, 'f')} ({ts(ticket.created_at, 'R')})", inline=True)
    if messages is not None:
        embed.add_field(name="Messages", value=str(messages), inline=True)
    embed.add_field(name="Reason", value=truncate(reason, 1024) if reason else "No reason given", inline=False)
    embed.set_footer(text=f"User ID {ticket.user_id}")
    return embed
