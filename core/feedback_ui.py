"""Suggestion / bug report flow: forum intake, review cards, buttons and forms.

Where things appear
    * the forum post        a status message (status, priority, votes) with vote buttons; the post's tag follows the status
    * staff channel         a card with Claim / Forward / Request Details / Duplicate / Reject (+ Can't Reproduce for bugs)
    * high staff channel    a card with Approve / Decline (approving asks for the priority or severity 1-5)
    * developer channel     a card with Start / Done / Defer / Won't Do

Every change goes through ``perform()``: the new status is saved atomically first (so two clicks can't both win);
everything after that (tags, messages, DMs, the log) is best effort and never undoes the decision.

All buttons are *dynamic items* (the custom_id carries the post id), so they keep working after a restart.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Iterable, cast

import discord

from core.actions import notify_target, resolve_user
from core.errors import ModerationError
from core.feedback import (
    FINAL, FORUM_SETTINGS, KEEP, KIND_LABEL, RATING_HELP, RATING_LABELS, RATING_NAME, SETTING_LOG, STAGE_SETTINGS,
    STAGE_STATUSES, STATUS_COLORS, STATUS_EMOJI, Submission, rating_tag_name, rating_text, required_tags,
    status_blurb, status_label,
)
from utils import embeds
from utils.responses import respond

if TYPE_CHECKING:
    from bot import ModBot

log = logging.getLogger(__name__)

MAX_FORUM_TAGS = 20  # Discord's limit per forum channel
_STYLE = discord.ButtonStyle


def _bot(interaction: discord.Interaction) -> "ModBot":
    return cast("ModBot", interaction.client)


# ══ what each button does ════════════════════════════════════════════
@dataclass(frozen=True, slots=True)
class ActionSpec:
    to: str  # the status it moves the post to
    stage: str  # staff | high | dev: whose button it is
    verb: str  # "<code> <verb>" in the log


ACTIONS: dict[str, ActionSpec] = {
    "forward": ActionSpec("high_review", "staff", "forwarded to High Staff"),
    "details": ActionSpec("needs_info", "staff", "needs more information"),
    "duplicate": ActionSpec("duplicate", "staff", "marked as a duplicate"),
    "reject": ActionSpec("invalid", "staff", "rejected"),
    "norepro": ActionSpec("cannot_reproduce", "staff", "could not be reproduced"),
    "approve": ActionSpec("queued", "high", "approved"),
    "decline": ActionSpec("declined", "high", "declined"),
    "start": ActionSpec("in_progress", "dev", "is now in development"),
    "done": ActionSpec("done", "dev", "completed"),
    "defer": ActionSpec("deferred", "dev", "deferred"),
    "wontdo": ActionSpec("wont_do", "dev", "will not be done"),
}
ACTION_STAGE = {**{k: v.stage for k, v in ACTIONS.items()}, "claim": "staff", "refresh": "high"}
_VOTES = {"up": 1, "down": -1, "me": 1}

# "<label> by <name>" shown with the reviewer's profile picture at the top of a staff / high staff card once somebody
# has decided. Keys are the action names stored in feedback_events. The developer card doesn't show one.
DECISION_LABELS: dict[str, dict[str, str]] = {
    "staff": {
        "forward": "Approved",  # staff approve a post by forwarding it to High Staff
        "reject": "Rejected",
        "details": "Details requested",
        "duplicate": "Marked as duplicate",
        "norepro": "Can't reproduce",
        "expired": "Closed automatically",
    },
    "high": {"approve": "Approved", "decline": "Declined"},
}


@dataclass(frozen=True, slots=True)
class Decision:
    """Who decided a post at a review stage (shown as the author line of its card)."""

    label: str  # "Approved", "Rejected" ...
    user_id: int
    user: object | None  # discord User / Member when it could be looked up (name + profile picture)

# Statuses whose author gets a DM and a message in the post.
NOTIFY = frozenset(
    {"needs_info", "invalid", "duplicate", "cannot_reproduce", "declined", "queued", "in_progress", "done", "wont_do", "deferred"}
)

_BUTTONS: dict[str, dict] = {
    "up": {"emoji": "👍", "style": _STYLE.secondary},
    "down": {"emoji": "👎", "style": _STYLE.secondary},
    "me": {"label": "Me too", "emoji": "🙋", "style": _STYLE.secondary},
    "claim": {"label": "Claim", "style": _STYLE.primary, "row": 0},
    "forward": {"label": "Forward", "style": _STYLE.success, "row": 0},
    "details": {"label": "Request Details", "style": _STYLE.secondary, "row": 0},
    "duplicate": {"label": "Duplicate", "style": _STYLE.secondary, "row": 1},
    "reject": {"label": "Reject", "style": _STYLE.danger, "row": 1},
    "norepro": {"label": "Can't Reproduce", "style": _STYLE.secondary, "row": 1},
    "approve": {"label": "Approve", "style": _STYLE.success},
    "decline": {"label": "Decline", "style": _STYLE.danger},
    "refresh": {"label": "Refresh votes", "style": _STYLE.secondary},
    "start": {"label": "Start", "style": _STYLE.primary},
    "done": {"label": "Done", "style": _STYLE.success},
    "defer": {"label": "Defer", "style": _STYLE.secondary},
    "wontdo": {"label": "Won't Do", "style": _STYLE.danger},
}


# ══ lookups ══════════════════════════════════════════════════════════
async def _channel(guild: discord.Guild, channel_id: int | None):
    if channel_id is None:
        return None
    channel = guild.get_channel_or_thread(channel_id)
    if channel is None:
        try:
            channel = await guild.fetch_channel(channel_id)
        except discord.HTTPException:
            return None
    return channel


async def forum_for(bot: "ModBot", guild: discord.Guild, kind: str) -> discord.ForumChannel | None:
    channel = await _channel(guild, await bot.db.get_setting(guild.id, FORUM_SETTINGS[kind]))
    return channel if isinstance(channel, discord.ForumChannel) else None


async def _dup(bot: "ModBot", sub: Submission) -> Submission | None:
    return await bot.feedback.get(sub.duplicate_of) if sub.duplicate_of else None


# ══ forum tags ═══════════════════════════════════════════════════════
async def ensure_tags(forum: discord.ForumChannel, kind: str, me: discord.abc.Snowflake | None = None) -> int:
    """Create the status / priority tags the bot needs in ``forum``. Returns how many were added.

    Changing a forum's tag list needs **Manage Channels** there (applying tags to posts only needs Manage Threads),
    so ``me`` (the bot's member) is checked and the missing tag names are listed if it can't.
    """
    have = {t.name for t in forum.available_tags}
    missing = [(name, emoji) for name, emoji in required_tags(kind) if name not in have]
    if not missing:
        return 0
    if me is not None and not forum.permissions_for(me).manage_channels:  # type: ignore[arg-type]
        raise ModerationError(
            f"I need **Manage Channels** in {forum.mention} to create its status tags. Give me that permission and run this again "
            "(you can take it away afterwards), or create these tags yourself: " + ", ".join(f"`{n}`" for n, _ in missing) + "."
        )
    if len(forum.available_tags) + len(missing) > MAX_FORUM_TAGS:
        raise ModerationError(
            f"{forum.mention} has {len(forum.available_tags)} tags and needs {len(missing)} more for the status labels, "
            f"but Discord allows only {MAX_FORUM_TAGS} per forum. Delete some tags (or use a fresh forum) and run this again."
        )
    tags = list(forum.available_tags) + [discord.ForumTag(name=n, emoji=e, moderated=True) for n, e in missing]
    await forum.edit(available_tags=tags, reason="Feedback system: status tags")
    return len(missing)


def _wanted_tags(forum: discord.ForumChannel | None, thread: discord.Thread, sub: Submission) -> list[discord.ForumTag] | None:
    """The tags the post should carry: its own (non-bot) tags plus the current status and priority. None = leave alone."""
    if forum is None:
        return None
    by_name = {t.name: t for t in forum.available_tags}
    wanted = [status_label(sub.kind, sub.status)]
    if sub.rating:
        wanted.append(rating_tag_name(sub.kind, sub.rating))
    ours = [by_name[n] for n in wanted if n in by_name]
    if not ours:
        return None
    managed = {name for name, _ in required_tags(sub.kind)}
    others = [t for t in thread.applied_tags if t.name not in managed]
    return others[: 5 - len(ours)] + ours  # a post holds at most 5 tags


# ══ embeds ═══════════════════════════════════════════════════════════
def _votes_text(sub: Submission, up: int, down: int) -> str:
    return f"🙋 {up} me too" if sub.kind == "bug" else f"👍 {up}  ·  👎 {down}"


def status_embed(sub: Submission, up: int, down: int) -> discord.Embed:
    """The status message inside the forum post (what the author and everybody else sees)."""
    embed = discord.Embed(
        title=f"{sub.code} · {STATUS_EMOJI[sub.status]} {sub.label}",
        description=status_blurb(sub.kind, sub.status),
        color=STATUS_COLORS[sub.status],
    )
    if sub.rating:
        embed.add_field(name=RATING_NAME[sub.kind], value=rating_text(sub.kind, sub.rating), inline=True)
    embed.add_field(name="Votes", value=_votes_text(sub, up, down), inline=True)
    if sub.note and sub.status in NOTIFY:
        embed.add_field(name="Message from staff", value=embeds.truncate(sub.note, 1024), inline=False)
    embed.set_footer(text=KIND_LABEL[sub.kind])
    return embed


def card_embed(
    sub: Submission,
    up: int,
    down: int,
    *,
    dup: Submission | None = None,
    active: bool = True,
    refreshed_at: int | None = None,
    decision: Decision | None = None,
) -> discord.Embed:
    """The review card shown to staff, high staff and the developer."""
    embed = discord.Embed(
        title=embeds.truncate(f"{sub.code} · {sub.title}", 256),
        url=sub.url(),
        description=embeds.truncate(sub.content, 1500) or "*(no text)*",
        color=STATUS_COLORS[sub.status],
        timestamp=datetime.fromtimestamp(sub.created_at, timezone.utc),
    )
    if decision is not None:  # "Approved by <name>" with the reviewer's profile picture
        user = decision.user
        name = (
            getattr(user, "display_name", None) or getattr(user, "name", None) or f"unknown user ({decision.user_id})"
        )
        embed.set_author(name=embeds.truncate(f"{decision.label} by {name}", 256), icon_url=embeds.avatar_of(user))
    embed.add_field(name="Author", value=embeds.mention(sub.author_id), inline=True)
    embed.add_field(name="Type", value=KIND_LABEL[sub.kind], inline=True)
    embed.add_field(name="Status", value=f"{STATUS_EMOJI[sub.status]} {sub.label}", inline=True)
    embed.add_field(name="Votes", value=_votes_text(sub, up, down), inline=True)
    if sub.rating:
        embed.add_field(name=RATING_NAME[sub.kind], value=rating_text(sub.kind, sub.rating), inline=True)
    if sub.claimed_by and sub.status in STAGE_STATUSES["staff"]:
        embed.add_field(name="Claimed by", value=embeds.mention(sub.claimed_by), inline=True)
    if dup is not None:
        embed.add_field(name="Duplicate of", value=f"[{dup.code}]({dup.url()})", inline=True)
    if sub.note:
        embed.add_field(name="Latest note", value=embeds.truncate(sub.note, 1024), inline=False)
    if refreshed_at:
        embed.add_field(name="Last refreshed", value=f"{embeds.ts(refreshed_at, 'f')} ({embeds.ts(refreshed_at, 'R')})", inline=False)
    embed.add_field(name="Post", value=f"[Open the forum post]({sub.url()})", inline=False)
    embed.set_footer(text=f"{KIND_LABEL[sub.kind]} · submitted" + ("" if active else " · no longer active"))
    return embed


_AUTHOR_TITLES = {
    "needs_info": "More details needed",
    "invalid": "Closed",
    "duplicate": "Marked as a duplicate",
    "cannot_reproduce": "Couldn't be reproduced",
    "declined": "Not approved",
    "queued": "Approved",
    "in_progress": "Now in development",
    "done": "Implemented",
    "wont_do": "Won't be done",
    "deferred": "On hold",
}
_BUG_AUTHOR_TITLES = {"queued": "Confirmed", "done": "Fixed", "wont_do": "Won't be fixed"}


def author_embed(guild: discord.Guild, sub: Submission, *, dup: Submission | None = None) -> discord.Embed | None:
    """The DM / post message telling the author what happened (None for statuses that are internal)."""
    if sub.status not in NOTIFY:
        return None
    titles = {**_AUTHOR_TITLES, **(_BUG_AUTHOR_TITLES if sub.kind == "bug" else {})}
    text = f"**{embeds.truncate(sub.title, 200)}**\n{status_blurb(sub.kind, sub.status)}"
    if dup is not None:
        text += f"\nOriginal post: [{dup.code}]({dup.url()})"
    embed = discord.Embed(
        title=f"{sub.code} · {titles[sub.status]}", url=sub.url(), description=text, color=STATUS_COLORS[sub.status]
    )
    embed.set_author(name=guild.name, icon_url=guild.icon.url if getattr(guild, "icon", None) else None)
    if sub.rating:
        embed.add_field(name=RATING_NAME[sub.kind], value=rating_text(sub.kind, sub.rating), inline=True)
    if sub.note:
        embed.add_field(name="Message from staff", value=embeds.truncate(sub.note, 1024), inline=False)
    return embed


def details_embed(sub: Submission, up: int, down: int, *, dup: Submission | None, events: list) -> discord.Embed:
    embed = card_embed(sub, up, down, dup=dup, active=False)
    embed.set_footer(text=f"{KIND_LABEL[sub.kind]} · {sub.code}")
    embed.add_field(name="Created", value=embeds.ts(sub.created_at, "R"), inline=True)
    embed.add_field(name="In this status since", value=embeds.ts(sub.status_changed_at, "R"), inline=True)
    if events:
        lines = []
        for e in events:
            who = embeds.mention(e["actor_id"]) if e["actor_id"] else "automatic"
            lines.append(f"{embeds.ts(e['at'], 'd')} · **{e['action']}** · {who}" + (f" · {embeds.truncate(e['note'], 80)}" if e["note"] else ""))
        embed.add_field(name="History (newest first)", value=embeds.truncate("\n".join(lines), 1024), inline=False)
    return embed


async def _member_or_user(bot: "ModBot", guild: discord.Guild, user_id: int) -> object | None:
    """The server member (so the server nickname and picture show), else the plain user, else None."""
    get_member = getattr(guild, "get_member", None)
    member = get_member(user_id) if get_member is not None else None
    return member if member is not None else await resolve_user(bot, user_id)


async def decision_for(bot: "ModBot", guild: discord.Guild, sub: Submission, stage: str) -> Decision | None:
    """Who decided this post at ``stage`` ('staff' | 'high'), or None while nobody has / for the developer card.

    A card that is still waiting for a decision shows nothing; the staff card of a post that needs details keeps
    showing who asked, because that is the staff member the author is talking to.
    """
    labels = DECISION_LABELS.get(stage)
    if not labels:
        return None
    if sub.status in STAGE_STATUSES[stage] and sub.status != "needs_info":
        return None  # still waiting for a decision (also after a reopen or the author's reply)
    row = await bot.feedback.last_event(sub.id, labels)
    if row is None or row["actor_id"] is None:
        return None
    label = labels[row["action"]]
    if row["action"] == "approve" and sub.kind == "bug":
        label = "Confirmed"
    return Decision(label, int(row["actor_id"]), await _member_or_user(bot, guild, int(row["actor_id"])))


# ══ views ════════════════════════════════════════════════════════════
def _view(*items: discord.ui.Item) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for item in items:
        view.add_item(item)
    return view


def vote_view(sub: Submission) -> discord.ui.View | None:
    if sub.is_final:
        return None
    if sub.kind == "bug":
        return _view(FeedbackButton("me", sub.id))
    return _view(FeedbackButton("up", sub.id), FeedbackButton("down", sub.id))


def _refreshed_key(sub_id: int) -> str:
    return f"feedback.refreshed.{sub_id}"  # when the staff card's votes were last refreshed


VOTE_REFRESH_DELAY = 1  # seconds; votes landing together share one card edit
_vote_refreshes: dict[int, asyncio.Task[None]] = {}


def schedule_vote_refresh(bot: "ModBot", guild: discord.Guild, sub_id: int) -> None:
    """Update the review cards shortly after a vote, unless an update is already waiting."""
    if sub_id in _vote_refreshes:
        return

    async def run() -> None:
        try:
            await asyncio.sleep(VOTE_REFRESH_DELAY)
            _vote_refreshes.pop(sub_id, None)  # votes from now on schedule another update
            sub = await bot.feedback.get(sub_id)
            if sub is None or sub.is_final:
                return
            await bot.db.set_setting(guild.id, _refreshed_key(sub_id), int(time.time()))
            await sync_cards(bot, guild, sub)
        except Exception:
            log.exception("Could not refresh the votes of submission %s", sub_id)
        finally:
            if _vote_refreshes.get(sub_id) is asyncio.current_task():
                del _vote_refreshes[sub_id]

    _vote_refreshes[sub_id] = asyncio.create_task(run())


def card_view(stage: str, sub: Submission) -> discord.ui.View:
    if stage == "staff":
        names = ["claim", "forward", "details", "duplicate", "reject"] + (["norepro"] if sub.kind == "bug" else [])
        return _view(*(FeedbackButton(n, sub.id) for n in names))
    if stage == "high":
        label = "Confirm" if sub.kind == "bug" else "Approve"
        return _view(FeedbackButton("approve", sub.id, label=label), FeedbackButton("decline", sub.id))
    return _view(
        FeedbackButton("start", sub.id, disabled=sub.status == "in_progress"),
        FeedbackButton("done", sub.id),
        FeedbackButton("defer", sub.id, disabled=sub.status == "deferred"),
        FeedbackButton("wontdo", sub.id),
    )


class FeedbackButton(
    discord.ui.DynamicItem[discord.ui.Button], template=r"fb:(?P<action>" + "|".join(_BUTTONS) + r"):(?P<id>\d+)"
):
    def __init__(
        self, action: str, sub_id: int, *, disabled: bool = False, label: str | None = None, row: int | None = None
    ) -> None:
        spec = dict(_BUTTONS[action])
        if label:
            spec["label"] = label
        if row is not None:
            spec["row"] = row
        super().__init__(discord.ui.Button(custom_id=f"fb:{action}:{sub_id}", disabled=disabled, **spec))
        self.action = action
        self.sub_id = sub_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /):
        return cls(match["action"], int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = _bot(interaction)
        try:
            guild = interaction.guild
            if guild is None:
                raise ModerationError("This button only works inside the server.")
            sub = await bot.feedback.get(self.sub_id)
            if sub is None or sub.guild_id != guild.id:
                raise ModerationError("That submission no longer exists.")

            if self.action in _VOTES:
                if sub.is_final:
                    raise ModerationError("Voting on this post is closed.")
                if interaction.user.id == sub.author_id:
                    raise ModerationError("You can't vote on your own post.")
                up, down = await bot.feedback.vote(sub.id, interaction.user.id, _VOTES[self.action])
                await interaction.response.edit_message(embed=status_embed(sub, up, down), view=vote_view(sub))
                schedule_vote_refresh(bot, guild, sub.id)
                return

            await authorize(bot, interaction.user, sub, self.action)
            if self.action == "refresh":  # staff card only; re-read the votes (older high staff cards may still carry the button)
                stage = _stage_of(sub, getattr(interaction.message, "id", None))
                active = sub.status in STAGE_STATUSES[stage]
                up, down = await bot.feedback.votes(sub.id)
                refreshed_at = None
                if stage == "staff":
                    refreshed_at = int(time.time())
                    await bot.db.set_setting(guild.id, _refreshed_key(sub.id), refreshed_at)
                decision = await decision_for(bot, guild, sub, stage)
                await interaction.response.edit_message(
                    embed=card_embed(
                        sub, up, down, dup=await _dup(bot, sub), active=active, refreshed_at=refreshed_at, decision=decision
                    ),
                    view=card_view(stage, sub) if active else None,
                )
                return
            modal = _modal_for(self.action, sub)
            if modal is not None:
                await interaction.response.send_modal(modal)
                return
            await interaction.response.defer(ephemeral=True)
            text = await perform(bot, guild, interaction.user, sub.id, self.action)
        except ModerationError as exc:
            await respond(interaction, embed=embeds.error_embed(exc.message))
            return
        await respond(interaction, embed=embeds.success_embed(text))

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.error("Error in a feedback button", exc_info=error)
        await respond(interaction, embed=embeds.error_embed("Something went wrong while handling that button."))


def _stage_of(sub: Submission, message_id: int | None) -> str:
    """Which card ('staff' | 'high' | 'dev') a message is; falls back to the card of the post's current status."""
    for stage in ("staff", "high", "dev"):
        if message_id is not None and sub.card(stage)[1] == message_id:
            return stage
    for stage, statuses in STAGE_STATUSES.items():
        if sub.status in statuses:
            return stage
    return "high"


# ══ forms ════════════════════════════════════════════════════════════
class _NoteModal(discord.ui.Modal):
    """One text box: a reason, a message to the author, or a note for the next reviewer."""

    def __init__(self, sub: Submission, action: str, *, title: str, label: str, placeholder: str, required: bool) -> None:
        super().__init__(title=title[:45], timeout=600)
        self.sub_id, self.action, self.required = sub.id, action, required
        self.note = discord.ui.TextInput(
            label=label[:45], style=discord.TextStyle.paragraph, required=required, max_length=500, placeholder=placeholder[:100]
        )
        self.add_item(self.note)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        note = self.note.value.strip() or None
        if self.required and note is None:
            await respond(interaction, embed=embeds.error_embed("Please write something in the box."))
            return
        await _submit(interaction, self.sub_id, self.action, note=note)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.error("Error in a feedback form", exc_info=error)
        await respond(interaction, embed=embeds.error_embed("Something went wrong while saving that."))


class _DuplicateModal(_NoteModal):
    def __init__(self, sub: Submission) -> None:
        super().__init__(sub, "duplicate", title=f"Duplicate - {sub.code}", label="Message to the author (optional)", placeholder="", required=False)
        prefix = "S-0012" if sub.kind == "suggestion" else "B-0012"
        self.original = discord.ui.TextInput(
            label=f"The original post ({prefix} or a link)"[:45], style=discord.TextStyle.short, max_length=200, placeholder=f"e.g. {prefix}"
        )
        self.clear_items()
        self.add_item(self.original)
        self.add_item(self.note)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _submit(interaction, self.sub_id, "duplicate", note=self.note.value.strip() or None, original=self.original.value)


class _ApproveModal(_NoteModal):
    def __init__(self, sub: Submission) -> None:
        name = RATING_NAME[sub.kind]
        lo, hi = RATING_LABELS[sub.kind][1], RATING_LABELS[sub.kind][5]
        super().__init__(sub, "approve", title=f"{'Confirm' if sub.kind == 'bug' else 'Approve'} {sub.code}", label="Message to the author (optional)", placeholder="", required=False)
        self.rating = discord.ui.TextInput(
            label=f"{name} 1-5 (1 = {lo}, 5 = {hi})"[:45], style=discord.TextStyle.short, min_length=1, max_length=1, placeholder="1, 2, 3, 4 or 5"
        )
        self.clear_items()
        self.add_item(self.rating)
        self.add_item(self.note)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = self.rating.value.strip()
        if raw not in {"1", "2", "3", "4", "5"}:
            await respond(interaction, embed=embeds.error_embed("Enter a whole number from 1 to 5."))
            return
        await _submit(interaction, self.sub_id, "approve", note=self.note.value.strip() or None, rating=int(raw))


def _modal_for(action: str, sub: Submission) -> discord.ui.Modal | None:
    code = sub.code
    if action == "duplicate":
        return _DuplicateModal(sub)
    if action == "approve":
        return _ApproveModal(sub)
    texts = {
        "forward": (f"Forward {code}", "Note for High Staff (optional)", "Anything High Staff should know.", False),
        "details": (f"Request details - {code}", "What do you need from the author?", "This is sent to the author.", True),
        "reject": (f"Reject {code}", "Reason (sent to the author)", "Invalid, spam, trolling ...", True),
        "norepro": (f"Can't reproduce {code}", "What did you try?", "Steps you followed, what you saw.", True),
        "decline": (f"Decline {code}", "Reason (optional, sent to the author)", "", False),
        "defer": (f"Defer {code}", "Why / until when? (optional)", "", False),
        "wontdo": (f"Won't do {code}", "Reason (sent to the author)", "", True),
    }
    if action not in texts:
        return None
    title, label, placeholder, required = texts[action]
    return _NoteModal(sub, action, title=title, label=label, placeholder=placeholder, required=required)


async def _submit(interaction: discord.Interaction, sub_id: int, action: str, **kwargs) -> None:
    bot = _bot(interaction)
    await interaction.response.defer(ephemeral=True)
    try:
        guild = interaction.guild
        if guild is None:
            raise ModerationError("This only works inside the server.")
        sub = await bot.feedback.get(sub_id)
        if sub is None or sub.guild_id != guild.id:
            raise ModerationError("That submission no longer exists.")
        await authorize(bot, interaction.user, sub, action)  # permissions may have changed since the click
        text = await perform(bot, guild, interaction.user, sub_id, action, **kwargs)
    except ModerationError as exc:
        await respond(interaction, embed=embeds.error_embed(exc.message))
        return
    await respond(interaction, embed=embeds.success_embed(text))


# ══ permissions ══════════════════════════════════════════════════════
async def authorize(bot: "ModBot", member: discord.abc.User, sub: Submission, action: str) -> None:
    """Who may press which button. Raises ``ModerationError`` with a message for the person."""
    stage = ACTION_STAGE[action]
    perms = bot.permissions
    is_high = await perms.has_permission(member, "feedback.high")
    if action == "refresh":  # harmless: anyone who can work with the cards may re-read the votes
        if not (is_high or await perms.has_permission(member, "feedback") or await perms.has_permission(member, "feedback.dev")):
            raise ModerationError("You don't have permission to do that.")
        return
    if stage == "staff":
        allowed = is_high or await perms.has_permission(member, "feedback")
    elif stage == "high":
        allowed = is_high
    else:
        allowed = await perms.has_permission(member, "feedback.dev")
    if not allowed:
        raise ModerationError("You don't have permission to do that.")
    if stage != "dev" and action != "refresh" and sub.author_id == member.id and not perms.is_superuser(member):
        raise ModerationError("You can't review your own submission.")
    if stage == "staff" and action != "claim" and sub.claimed_by not in (None, member.id) and not is_high:
        raise ModerationError(
            f"**{sub.code}** is claimed by {embeds.mention(cast(int, sub.claimed_by))}. Ask them, or a High Staff member, to take over."
        )


# ══ doing it ═════════════════════════════════════════════════════════
async def perform(
    bot: "ModBot",
    guild: discord.Guild,
    actor: discord.abc.User,
    sub_id: int,
    action: str,
    *,
    note: str | None = None,
    rating: int | None = None,
    original: str | None = None,
) -> str:
    """Carry out a button / form action. Returns the confirmation for the person who pressed it."""
    sub = await bot.feedback.get(sub_id)
    if sub is None or sub.guild_id != guild.id:
        raise ModerationError("That submission no longer exists.")

    if action == "claim":
        override = await bot.permissions.has_permission(actor, "feedback.high")
        sub, claimed = await bot.feedback.claim(sub.id, actor.id, override=override)
        await sync_cards(bot, guild, sub)
        return f"You claimed **{sub.code}**." if claimed else f"You released **{sub.code}**."

    spec = ACTIONS[action]
    dup = None
    duplicate_of = KEEP
    if action == "duplicate":
        dup = await bot.feedback.find(guild.id, original or "", sub.kind)
        if dup is None or dup.kind != sub.kind:
            raise ModerationError(
                "I couldn't find that post. Give its ID (like `S-0012`) or a link to its forum post - it must be the same type."
            )
        if dup.id == sub.id:
            raise ModerationError("A post can't be a duplicate of itself.")
        duplicate_of = dup.id
    if action == "approve" and rating not in (1, 2, 3, 4, 5):
        raise ModerationError("Enter a whole number from 1 to 5.")

    sub = await bot.feedback.transition(
        sub.id, spec.to, actor_id=actor.id, action=action, note=note,
        rating=rating if action == "approve" else KEEP, duplicate_of=duplicate_of, clear_claim=action == "forward",
    )
    await after_change(bot, guild, sub, actor=actor, action=action, dup=dup)
    return f"**{sub.code}** {_verb(action, sub)}."


def _verb(action: str, sub: Submission) -> str:
    if action == "approve" and sub.kind == "bug":
        return "confirmed"
    return ACTIONS[action].verb


async def reopen(bot: "ModBot", guild: discord.Guild, actor: discord.abc.User, sub_id: int, note: str | None) -> Submission:
    """Send any post back to staff review (undo a wrong decision): unlocks the post and clears priority and claim."""
    sub = await bot.feedback.transition(
        sub_id, "pending", actor_id=actor.id, action="reopen", note=note, rating=None, duplicate_of=None, clear_claim=True
    )
    await after_change(bot, guild, sub, actor=actor, action="reopen")
    return sub


async def author_replied(bot: "ModBot", guild: discord.Guild, sub_id: int) -> bool:
    """The author answered a request for details: the post goes back to staff review."""
    sub = await bot.feedback.get(sub_id)
    if sub is None:
        return False
    try:
        sub = await bot.feedback.transition(sub_id, "pending", actor_id=sub.author_id, action="replied", note=None)
    except ModerationError:
        return False  # staff decided in the meantime
    await after_change(bot, guild, sub, actor=None, action="reply", author_replied=True)
    return True


async def expire_needs_info(bot: "ModBot", sub: Submission, days: int) -> bool:
    guild = bot.get_guild(sub.guild_id)
    if guild is None:
        return False
    try:
        sub = await bot.feedback.transition(
            sub.id, "invalid", actor_id=bot.user.id if bot.user else None, action="expired",
            note=f"No reply from the author within {days} days.",
        )
    except ModerationError:
        return False
    await after_change(bot, guild, sub, actor=None, action="expire")
    return True


# ── everything below runs after the decision is saved: best effort ───
async def after_change(
    bot: "ModBot",
    guild: discord.Guild,
    sub: Submission,
    *,
    actor: discord.abc.User | None,
    action: str,
    dup: Submission | None = None,
    author_replied: bool = False,
) -> None:
    try:
        if dup is None:
            dup = await _dup(bot, sub)
        embed = author_embed(guild, sub, dup=dup)
        mention = sub.status == "needs_info"
        if embed is not None:
            user = await resolve_user(bot, sub.author_id)
            dm_ok = user is not None and await notify_target(user, embed) is not None
            mention = mention or not dm_ok  # closed DMs: ping them in the post instead
        await sync_thread(bot, guild, sub, embed=embed, mention=mention)
        await sync_cards(bot, guild, sub, author_replied=author_replied)
        await log_change(bot, guild, sub, actor, action, dup)
    except Exception:
        log.exception("Follow-up work for %s failed (the decision itself is saved)", sub.code)


async def sync_thread(
    bot: "ModBot",
    guild: discord.Guild,
    sub: Submission,
    *,
    embed: discord.Embed | None = None,
    mention: bool = False,
    rename: str | None = None,
) -> None:
    """Update the forum post: tag, status message, an optional message to the author, and lock it once it's final."""
    thread = await _channel(guild, sub.thread_id)
    if not isinstance(thread, discord.Thread):
        log.warning("Forum post of %s is gone", sub.code)
        return
    forum = await forum_for(bot, guild, sub.kind)
    up, down = await bot.feedback.votes(sub.id)

    edit: dict = {"archived": False, "locked": False}
    tags = _wanted_tags(forum, thread, sub)
    if tags is not None:
        edit["applied_tags"] = tags
    if rename:
        edit["name"] = rename[:100]
    try:
        await thread.edit(reason=f"Feedback {sub.code}: {sub.label}", **edit)
    except discord.HTTPException:
        log.warning("Could not update the tags of %s (does the bot have Manage Threads?)", sub.code, exc_info=True)

    status_embed_ = status_embed(sub, up, down)
    message = None  # the status message with the vote buttons
    posted = False
    if sub.status_message_id:
        try:
            message = await thread.get_partial_message(sub.status_message_id).edit(embed=status_embed_, view=vote_view(sub))
            posted = True
        except discord.NotFound:
            pass  # somebody deleted it: post a new one below
        except discord.HTTPException:
            log.warning("Could not edit the status message of %s", sub.code, exc_info=True)
            posted = True
    if not posted:
        try:
            message = await thread.send(embed=status_embed_, view=vote_view(sub))
            await bot.feedback.set_refs(sub.id, status_message_id=message.id)
        except discord.HTTPException:
            log.warning("Could not post the status message of %s", sub.code, exc_info=True)

    # Pin it so people can find the vote buttons. Checked on every sync, so older posts get pinned too.
    if message is not None and not message.pinned:
        try:
            await message.pin(reason=f"Feedback {sub.code}: vote message")
        except discord.HTTPException:
            log.warning("Could not pin the status message of %s (does the bot have Pin Messages?)", sub.code, exc_info=True)

    if embed is not None:
        try:
            await thread.send(
                content=embeds.mention(sub.author_id) if mention else None,
                embed=embed,
                allowed_mentions=discord.AllowedMentions(users=[discord.Object(id=sub.author_id)]),
            )
        except discord.HTTPException:
            log.warning("Could not post the update of %s in its forum post", sub.code, exc_info=True)

    if sub.is_final:
        try:
            await thread.edit(locked=True, archived=True, reason=f"Feedback {sub.code}: {sub.label}")
        except discord.HTTPException:
            log.warning("Could not lock the forum post of %s", sub.code, exc_info=True)


async def sync_cards(bot: "ModBot", guild: discord.Guild, sub: Submission, *, author_replied: bool = False) -> None:
    """Keep the staff / high staff / developer cards in step: the active one has buttons, earlier ones are closed."""
    up, down = await bot.feedback.votes(sub.id)
    dup = await _dup(bot, sub)
    for stage in ("staff", "high", "dev"):
        channel_id, message_id = sub.card(stage)
        active = sub.status in STAGE_STATUSES[stage]
        if message_id is None and not active:
            continue
        refreshed_at = await bot.db.get_setting(guild.id, _refreshed_key(sub.id)) if stage == "staff" else None
        decision = await decision_for(bot, guild, sub, stage)
        embed = card_embed(sub, up, down, dup=dup, active=active, refreshed_at=refreshed_at, decision=decision)
        view = card_view(stage, sub) if active else None
        try:
            if message_id is not None:
                channel = await _channel(guild, channel_id)
                if channel is not None:
                    try:
                        partial = channel.get_partial_message(message_id)
                        await partial.edit(embed=embed, view=view)
                        if author_replied and stage == "staff":
                            await partial.reply("✉️ The author replied. This is ready for review again.", mention_author=False)
                        continue
                    except discord.NotFound:
                        pass  # the card was deleted: post a fresh one if it is the active stage
            if active:
                target = await _channel(guild, await bot.db.get_setting(guild.id, STAGE_SETTINGS[stage]))
                if target is None:
                    log.warning("The %s channel for %s isn't set up or is unavailable", stage, sub.code)
                    continue
                message = await target.send(embed=embed, view=view)
                await bot.feedback.set_refs(sub.id, **{f"{stage}_channel_id": target.id, f"{stage}_message_id": message.id})
                sub = cast(Submission, await bot.feedback.get(sub.id))
        except discord.HTTPException:
            log.warning("Could not update the %s card of %s", stage, sub.code, exc_info=True)


async def log_feedback_event(
    bot: "ModBot",
    guild: discord.Guild,
    *,
    title: str,
    actor: discord.abc.User | None = None,
    color: int | None = None,
    fields: Iterable[embeds.Field] = (),
) -> bool:
    """Log a feedback event to the review-logs channel (``/feedback reviewlogs``).

    Falls back to the bot log while no review-logs channel is set, or when it can't be reached.
    """
    channel_id = await bot.db.get_setting(guild.id, SETTING_LOG)
    if channel_id:
        embed = embeds.event_embed(title, color=color or embeds.COLORS["config"], fields=fields, actor=actor)
        if await bot.modlog.send(guild, embed, channel_id=channel_id):
            return True
        log.warning("The review-logs channel %s is unavailable; using the bot log instead", channel_id)
    return await bot.modlog.log_bot(guild, actor=actor, title=title, color=color, fields=fields)


_LOG_VERBS = {"reply": "author replied", "expire": "closed (no reply)", "reopen": "reopened", "deleted": "closed (post deleted)"}


async def log_change(
    bot: "ModBot", guild: discord.Guild, sub: Submission, actor: discord.abc.User | None, action: str, dup: Submission | None
) -> None:
    verb = _LOG_VERBS.get(action) or _verb(action, sub)
    fields: list[embeds.Field] = [
        ("Post", f"[{sub.code}]({sub.url()}) · {embeds.truncate(sub.title, 100)}", False),
        ("Author", embeds.mention(sub.author_id), True),
        ("Status", f"{STATUS_EMOJI[sub.status]} {sub.label}", True),
    ]
    if actor is None:
        fields.append(("Decided by", "Automatic", True))
    if sub.rating:
        fields.append((RATING_NAME[sub.kind], rating_text(sub.kind, sub.rating), True))
    if dup is not None:
        fields.append(("Duplicate of", f"[{dup.code}]({dup.url()})", True))
    if sub.note:
        fields.append(("Note", sub.note, False))
    await log_feedback_event(
        bot, guild, actor=actor, title=f"{sub.code} {verb}", color=STATUS_COLORS[sub.status], fields=fields
    )


# ══ intake: a new forum post ═════════════════════════════════════════
async def intake(bot: "ModBot", thread: discord.Thread, kind: str) -> Submission | None:
    """Register a new forum post: give it an ID, tag it, add the status message and post the staff card."""
    guild = thread.guild
    starter = None
    for attempt in range(4):  # the first message can take a moment to become available
        try:
            starter = await thread.fetch_message(thread.id)
            break
        except discord.NotFound:
            await asyncio.sleep(1 + attempt)
        except discord.HTTPException:
            break
    author_id = thread.owner_id or (starter.author.id if starter else None)
    if author_id is None:
        log.warning("Forum post %s has no known author; skipped", thread.id)
        return None
    content = starter.content if starter else ""
    if starter and starter.attachments:
        content += f"\n\n*{len(starter.attachments)} attachment(s): open the post to see them.*"
    try:
        sub = await bot.feedback.create(
            guild_id=guild.id, kind=kind, thread_id=thread.id, author_id=author_id, title=thread.name, content=content.strip()
        )
    except ModerationError:
        return None  # already tracked
    await sync_thread(bot, guild, sub, rename=f"[{sub.code}] {thread.name}")
    sub = cast(Submission, await bot.feedback.get(sub.id))
    await sync_cards(bot, guild, sub)
    log.info("New %s %s from %s", kind, sub.code, author_id)
    return sub

