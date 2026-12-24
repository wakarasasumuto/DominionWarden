"""Content and logic behind /help.

``TOPICS`` describes every slash command (and a few guides for things that are buttons rather than commands:
appeals, tickets, feedback, permissions). What each command *does* and which options it has comes from the
command itself, so it can't drift; this file adds the permission keys, the rules worth knowing and the
individual things a command lets you do (``Ability``), because that is what differs between roles.

Who may do what is always computed live from the member's roles (``PermissionManager``), so it follows
``config.py`` / ``.env`` ranks and ``/config grant`` changes.
"""
from __future__ import annotations

import difflib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Iterable, Sequence

import discord
from discord import app_commands

from config import (
    APPEAL_AUTO_DENY_SECONDS, FEEDBACK_NEEDS_INFO_EXPIRE_SECONDS, PERMISSION_KEYS, TICKET_MAX_OPEN, TIER_LABELS,
    TIER_ORDER, TIER_PERMISSIONS,
)
from core.errors import ModerationError
from utils import embeds
from utils.pagination import chunk
from utils.duration import format_duration

if TYPE_CHECKING:
    from bot import ModBot


@dataclass(frozen=True, slots=True)
class Ability:
    """One thing a command / guide lets you do, with the permission(s) behind it."""

    label: str
    keys: tuple[str, ...]
    every: bool = False  # True: all keys are needed; False: any one of them is enough


@dataclass(frozen=True, slots=True)
class Topic:
    name: str  # "ban", "config grant" ... or the name of a guide
    category: str
    keys: tuple[str, ...] = ()  # any one of these opens it; empty = everyone
    notes: tuple[str, ...] = ()
    abilities: tuple[Ability, ...] = ()
    guide: bool = False  # not a slash command
    summary: str = ""  # only for guides (commands use their own description)


# key, title, emoji
CATEGORIES: tuple[tuple[str, str, str], ...] = (
    ("member", "For everyone", "👋"),
    ("punish", "Punishments", "🔨"),
    ("history", "History and cases", "📜"),
    ("channel", "Channel tools", "🛠️"),
    ("appeals", "Appeals", "⚖️"),
    ("tickets", "Tickets", "🎫"),
    ("feedback", "Suggestions and bug reports", "💡"),
    ("roles", "Reaction roles", "🎭"),
    ("config", "Setup and configuration", "⚙️"),
)

_HIER = "You can't act on yourself, the bot, the server owner, or someone whose highest role is equal to or above yours."
_EVIDENCE = "Up to three image attachments can be added as evidence (`evidence`, `evidence_2`, `evidence_3`); they are stored with the case."
_APPEAL_DM = "If appeals are switched on, the DM the member receives has an **Appeal** button."
_BLANK_OFF = "Run it without a channel to switch it off."


def _t(name: str, category: str, keys: Sequence[str] = (), *notes: str, abilities: Sequence[Ability] = ()) -> Topic:
    return Topic(name, category, tuple(keys), tuple(notes), tuple(abilities))


def _g(name: str, category: str, summary: str, *notes: str, abilities: Sequence[Ability] = ()) -> Topic:
    return Topic(name, category, (), tuple(notes), tuple(abilities), guide=True, summary=summary)


TOPICS: tuple[Topic, ...] = (
    # ── for everyone ──────────────────────────────────────────────────
    _t("help", "member", (), "Shows only what your roles let you do, plus what is locked and which ranks unlock it.",
       "`/help command:<name>` explains one command or guide in detail, for example `/help command:ban`."),
    _t("staff", "member", (), "Anyone can use it. It can be used once every 30 seconds per person."),
    _g("permissions", "member", "How ranks and permissions work",
       "Your rank comes from your server roles: " + ", ".join(TIER_LABELS[t] for t in TIER_ORDER) + ".",
       "Each rank has a default set of permissions. `/config grant` can give any role extra permissions on top.",
       "The bot owner and the server owner can use everything. Discord's own Administrator permission is not used.",
       "Discord lists every command for everyone; the bot checks your roles when you run one and tells you if you lack the permission.",
       "`/help` shows exactly what your roles allow."),
    _g("appeals", "member", "How ban and mute appeals work",
       "If you are banned or muted and appeals are on, the DM you get has an **Appeal** button. Fill in the short form and staff will answer in the appeals channel.",
       "You can have one pending appeal at a time. A denied appeal is final for that ban or mute; a newer punishment can be appealed again.",
       f"An appeal nobody answers within {format_duration(APPEAL_AUTO_DENY_SECONDS)} is denied automatically.",
       "Staff: **Deny** needs `appeals`. **Accept** also needs `unban` (ban appeals) or `unmute` (mute appeals).",
       "A punishment issued by a higher-ranked staff member can only be answered by staff of that rank or above. For example a Moderator can't answer an appeal against a Senior Moderator's punishment.",
       abilities=(
           Ability("Deny any appeal", ("appeals",)),
           Ability("Accept a ban appeal (unbans the member)", ("appeals", "unban"), every=True),
           Ability("Accept a mute appeal (unmutes the member)", ("appeals", "unmute"), every=True),
           Ability("Open the punishment log from an appeal", ("modlogs",)),
       )),
    _g("tickets", "member", "How tickets work",
       f"Members open a ticket with the buttons on the ticket panel: **Discord Support**, **Ingame Support** or **Report a staff**. They can have up to {TICKET_MAX_OPEN} open at once.",
       "Staff answer inside the ticket channel. The role chosen for a ticket type (`/ticket discord|ingame|staffreport`) can also see and answer tickets of that type.",
       "Closing a ticket saves a transcript to the ticket log and DMs it to the member.",
       abilities=(
           Ability("Handle and close any ticket, `/ticket list|stats|forceclose`", ("ticket",)),
           Ability("Set up tickets: panel, log, categories, staff roles", ("ticket.config",)),
       )),
    _g("feedback", "member", "How suggestions and bug reports work",
       "Members post in the suggestions or bug reports forum. The bot gives the post an ID (`S-0042` / `B-0017`), tags it and sends it to staff.",
       "A post moves through **staff review**, **high staff review** and then the **developer queue**. The author gets a DM on every status change.",
       "Staff can't review their own posts, and only the person who claimed a post (or high staff) can act on it.",
       f"A post waiting for details from its author is closed after {format_duration(FEEDBACK_NEEDS_INFO_EXPIRE_SECONDS)} without a reply.",
       abilities=(
           Ability("First review: claim, ask for details, forward, duplicate, invalid, cannot reproduce", ("feedback", "feedback.high")),
           Ability("Approve or decline, set the priority / severity, `/feedback reopen`", ("feedback.high",)),
           Ability("Developer buttons: start, done, defer, won't do", ("feedback.dev",)),
           Ability("`/feedback info`, `list` and `queue`", ("feedback", "feedback.high", "feedback.dev")),
           Ability("Set up the channels and logs", ("config",)),
       )),
    # ── punishments ───────────────────────────────────────────────────
    _t("ban", "punish", ("ban",), "The user doesn't have to be in the server; users outside it are only checked against yourself, the bot and the server owner.",
       _EVIDENCE, _APPEAL_DM, _HIER),
    _t("unban", "punish", ("unban",), "Use the numeric ID of the banned user.", "Accepting a **ban appeal** also needs this permission."),
    _t("kick", "punish", ("kick",), _EVIDENCE, _HIER),
    _t("softban", "punish", ("softban",), "The member is banned and immediately unbanned, which removes their recent messages (`delete_days` 1-7, default 1).", _EVIDENCE, _HIER),
    _t("mute", "punish", ("mute",), "The duration is like `10s`, `5m`, `1h`, `1d` or `permanent` (until a moderator lifts it).", _EVIDENCE, _APPEAL_DM, _HIER),
    _t("unmute", "punish", ("unmute",), "Accepting a **mute appeal** also needs this permission.", _HIER),
    _t("warn", "punish", ("warn",), "Warnings show up in `/warnings` and `/modlogs`.", _EVIDENCE, _HIER),
    # ── history ───────────────────────────────────────────────────────
    _t("warnings", "history", ("warnings",), "The buttons under the list depend on your permissions.",
       abilities=(
           Ability("View a member's active warnings", ("warnings",)),
           Ability("Remove a single warning", ("warnings.remove",)),
           Ability("Edit the reason of a warning", ("warnings.edit",)),
           Ability("Clear all of a member's warnings", ("warnings.clear",)),
       )),
    _t("modlogs", "history", ("modlogs",), "Works for users who have left the server too.",
       abilities=(
           Ability("View a user's full punishment history", ("modlogs",)),
           Ability("Edit a case reason, revoke or restore a warning", ("modlogs.edit",)),
           Ability("Permanently delete a case (and its evidence)", ("modlogs.delete",)),
       )),
    _t("case", "history", ("modlogs",), "Shows the same buttons as `/modlogs`, limited by your permissions.",
       abilities=(
           Ability("View a case", ("modlogs",)),
           Ability("Edit a case reason, revoke or restore a warning", ("modlogs.edit",)),
           Ability("Permanently delete a case (and its evidence)", ("modlogs.delete",)),
       )),
    _t("userinfo", "history", ("modlogs",), "Account dates, roles, staff rank, timeout and case history. Only you see the reply."),
    _t("modstats", "history", ("modlogs",), "Leave `user` empty for the leaderboard. Counts cases, case edits, appeals, tickets and feedback."),
    # ── channel tools ─────────────────────────────────────────────────
    _t("purge", "channel", ("purge",), "Deletes 1-500 recent messages in the current channel. Add `user` to only remove theirs.",
       "Discord can't bulk-delete messages older than 14 days."),
    _t("slowmode", "channel", ("slowmode",), "`0s` switches slowmode off. The maximum is 6 hours.",
       "It applies to the current channel or thread unless you pick another."),
    # ── tickets ───────────────────────────────────────────────────────
    _t("ticket list", "tickets", ("ticket",), "Shows open tickets by default; pick a status or a member to narrow it."),
    _t("ticket stats", "tickets", ("ticket",)),
    _t("ticket forceclose", "tickets", ("ticket",), "Run it inside the ticket, or give the ticket number.", "The reason is saved in the transcript."),
    _t("ticket panel", "tickets", ("ticket.config",), "Posts the buttons members press to open a ticket."),
    _t("ticket log", "tickets", ("ticket.config",), "Ticket events and transcripts go here. " + _BLANK_OFF),
    _t("ticket category", "tickets", ("ticket.config",), "The default category for new ticket channels. Run it without one to clear it."),
    _t("ticket discord", "tickets", ("ticket.config",), "Choose the role and category for **Discord Support** tickets, or use `reset` to clear them."),
    _t("ticket ingame", "tickets", ("ticket.config",), "Choose the role and category for **Ingame Support** tickets, or use `reset` to clear them."),
    _t("ticket staffreport", "tickets", ("ticket.config",), "Choose the role and category for **Report a Staff** tickets, or use `reset` to clear them.",
       "Anyone with the `ticket` permission can see every ticket, so give this type a role that only trusted staff have."),
    # ── feedback ──────────────────────────────────────────────────────
    _t("feedback info", "feedback", ("feedback", "feedback.high", "feedback.dev"), "Use the post's ID (like `S-0042`) or a link to its forum post.", "Always shows the live vote count and the decision history."),
    _t("feedback list", "feedback", ("feedback", "feedback.high", "feedback.dev"), "By default only posts that are still active are listed."),
    _t("feedback queue", "feedback", ("feedback", "feedback.high", "feedback.dev"), "The developer queue, highest priority first."),
    _t("feedback reopen", "feedback", ("feedback.high",), "Sends any post back to staff review, for example after a wrong decision.", "The note you give is shown in the log."),
    _t("feedback setup", "feedback", ("config",), "Only the channels you give are changed, so you can run it in several steps.",
       "Posts are picked up once `staff_reviews`, `high_staff_reviews` and `developer_queue` are all set."),
    _t("feedback reviewlogs", "feedback", ("config",), "Sends every feedback log (decisions, setup changes) to this channel instead of the bot log. Run it without a channel to go back."),
    _t("feedback disable", "feedback", ("config",), "Stops new posts from being picked up. Posts already in the system keep their buttons."),
    _t("feedback view", "feedback", ("config",), "Shows the channels, what is still missing and which roles can do what."),
    # ── reaction roles ────────────────────────────────────────────────
    _t("reaction-role create", "roles", ("reactionroles",), "Opens a private builder: up to 3 embeds at a time, each posted as its own message with up to 25 role buttons.",
       "Staff roles, roles with moderation permissions and roles above yours or the bot's can't be used.", "The bot needs **Manage Roles**."),
    _t("reaction-role edit", "roles", ("reactionroles",), "Changes a posted panel in place; members don't lose roles."),
    _t("reaction-role delete", "roles", ("reactionroles",), "Removes the message. Members keep the roles they already have."),
    _t("reaction-role list", "roles", ("reactionroles",), "Links to every panel in this server."),
    # ── config ────────────────────────────────────────────────────────
    _t("config punishmentlog", "config", ("config",), "The punishment log: bans, mutes, warnings, appeals and case changes. Run it without a channel to go back to the default from `.env`.",
       "The bot needs View Channel, Send Messages and Embed Links there."),
    _t("config grant", "config", ("config",), "Gives a role a permission on top of its rank. `/config permissions` lists all grants.",
       "Only the bot owner or the server owner can change who may use `config`.", "You can't grant anything to @everyone."),
    _t("config revoke", "config", ("config",), "Only removes grants made with `/config grant`. Permissions that come from a rank can't be revoked here."),
    _t("config permissions", "config", ("config",), "Lists which roles may use which command."),
    _t("config view", "config", ("config",), "Shows the log channels, the ranks and which Discord permissions the bot is missing."),
    _t("logs messages", "config", ("config",), "Message edits and deletions go here. " + _BLANK_OFF),
    _t("logs members", "config", ("config",), "Joins and leaves go here. " + _BLANK_OFF),
    _t("logs server", "config", ("config",), "Channel, role, member, voice and server changes go here. Needs View Audit Log. " + _BLANK_OFF),
    _t("logs bot", "config", ("config",), "Bot startup, commands used, errors and setup changes go here. " + _BLANK_OFF),
    _t("logs status", "config", ("config",), "Shows which log channels are set."),
    _t("logs ignore", "config", ("config",), "Leaves a channel and its threads out of the message log."),
    _t("logs unignore", "config", ("config",), "Puts an ignored channel back in the message log."),
    _t("backup", "config", ("config",), "Sends a copy of the database. Only the bot owner can use it, in the bot's DMs."),
    _t("chat", "config", ("config",), "Only the bot owner can use this, whatever your rank."),
    _t("channel appeals", "config", ("config",), "Appeals are posted here with Accept / Deny buttons. " + _BLANK_OFF + " That turns appeals off."),
    _t("channel staff", "config", ("config",), "Posts the staff line-up once and keeps that one message up to date: it changes by itself when someone joins or leaves the team, is promoted or demoted, or leaves the server. " + _BLANK_OFF + " That removes it.",
       "If the message is deleted (for example by `/purge`) the bot posts it again. `/staff` keeps working as a one-off list."),
)

TOPIC_BY_NAME: dict[str, Topic] = {t.name: t for t in TOPICS}


# ── looking things up ────────────────────────────────────────────────
def normalize(text: str) -> str:
    return " ".join(text.strip().lstrip("/").lower().split())


def find_topic(text: str) -> Topic:
    name = normalize(text)
    topic = TOPIC_BY_NAME.get(name)
    if topic is None:
        close = difflib.get_close_matches(name, list(TOPIC_BY_NAME), n=3, cutoff=0.5)
        hint = " Did you mean " + ", ".join(f"`{c}`" for c in close) + "?" if close else ""
        raise ModerationError(f"I don't have a help entry called `{text.strip()}`.{hint} Run `/help` to see everything you can use.")
    return topic


def tree_commands(bot: "ModBot") -> dict[str, app_commands.Command]:
    return {c.qualified_name: c for c in bot.tree.walk_commands() if isinstance(c, app_commands.Command)}


# ── what a member holds ──────────────────────────────────────────────
async def held_keys(bot: "ModBot", member: discord.abc.User) -> frozenset[str]:
    return frozenset([key for key in PERMISSION_KEYS if await bot.permissions.has_permission(member, key)])


def topic_open(topic: Topic, held: Iterable[str]) -> bool:
    held = set(held)
    return not topic.keys or any(k in held for k in topic.keys)


def ability_open(ability: Ability, held: Iterable[str]) -> bool:
    held = set(held)
    test = all if ability.every else any
    return test(k in held for k in ability.keys)


def _tiers_with(keys: Sequence[str], every: bool) -> list[str]:
    test = all if every else any
    return [t for t in TIER_ORDER if test(k in TIER_PERMISSIONS[t] for k in keys)]


def ranks_text(keys: Sequence[str], *, every: bool = False) -> str:
    """The ranks that have these permissions by default (names only)."""
    return ", ".join(f"**{TIER_LABELS[t]}**" for t in _tiers_with(keys, every)) or "no rank by default"


async def who_can(bot: "ModBot", guild_id: int, keys: Sequence[str], *, every: bool = False) -> str:
    """Ranks (with their roles) and extra granted roles that have these permissions, plus the owners."""
    parts: list[str] = []
    shown: set[int] = set()
    for tier in _tiers_with(keys, every):
        roles = bot.settings.tier_roles.get(tier, frozenset())
        shown |= set(roles)
        mention = " ".join(f"<@&{r}>" for r in sorted(roles))
        parts.append(f"**{TIER_LABELS[tier]}**" + (f" ({mention})" if mention else ""))
    sets = [await bot.permissions.granted_role_ids(guild_id, k) for k in keys]
    granted = (set.intersection(*sets) if every else set.union(*sets)) - shown if sets else set()
    if granted:
        parts.append("roles granted with `/config grant`: " + " ".join(f"<@&{r}>" for r in sorted(granted)))
    parts.append("the bot owner and server owner")
    return "\n".join(f"• {p}" for p in parts)


# ── rendering ────────────────────────────────────────────────────────
def usage_line(command: app_commands.Command) -> str:
    parts = [f"/{command.qualified_name}"]
    for p in command.parameters:
        if p.name.endswith(("_2", "_3")):
            continue
        parts.append(f"<{p.display_name}>" if p.required else f"[{p.display_name}]")
    return " ".join(parts)


def option_lines(command: app_commands.Command) -> list[str]:
    lines = []
    for p in command.parameters:
        if p.name.endswith(("_2", "_3")):
            continue
        tag = "" if p.required else " *(optional)*"
        lines.append(f"• **{p.display_name}**{tag}: {p.description}" if p.description and p.description != "…" else f"• **{p.display_name}**{tag}")
    return lines


def summary_of(topic: Topic, command: app_commands.Command | None) -> str:
    if topic.guide:
        return topic.summary
    return command.description if command is not None else ""


def _label(topic: Topic) -> str:
    return topic.name if topic.guide else f"/{topic.name}"


async def detail_embed(
    bot: "ModBot", guild: discord.Guild, member: discord.abc.User, topic: Topic, command: app_commands.Command | None,
    held: frozenset[str] | None = None,
) -> discord.Embed:
    held = await held_keys(bot, member) if held is None else held
    title = f"/{topic.name}" if not topic.guide else f"Guide: {topic.name}"
    embed = embeds.info_embed(summary_of(topic, command) or None, title=title)

    if topic.keys:
        if topic_open(topic, held):
            embed.add_field(name="Your access", value="✅ You can use this.", inline=False)
        else:
            embed.add_field(
                name="Your access",
                value=embeds.truncate("🔒 Your roles don't allow this. It needs " + ranks_text(topic.keys) + " (or a role granted it).", 1024),
                inline=False,
            )
    else:
        embed.add_field(name="Your access", value="✅ Everyone can use this.", inline=False)

    if command is not None:
        options = option_lines(command)
        value = f"`{usage_line(command)}`" + ("\n" + "\n".join(options) if options else "")
        embed.add_field(name="How to use it", value=embeds.truncate(value, 1024), inline=False)

    if topic.notes:
        embed.add_field(name="Good to know", value=embeds.truncate("\n".join(f"• {n}" for n in topic.notes), 1024), inline=False)

    if topic.abilities:
        lines = []
        for ability in topic.abilities:
            keys = " + ".join(f"`{k}`" for k in ability.keys) if ability.every else " or ".join(f"`{k}`" for k in ability.keys)
            mark = "✅" if ability_open(ability, held) else "🔒"
            lines.append(f"{mark} {ability.label} ({keys})")
        embed.add_field(name="What your roles allow here", value=embeds.truncate("\n".join(lines), 1024), inline=False)

    if topic.keys:
        embed.add_field(name="Who can use it", value=embeds.truncate(await who_can(bot, guild.id, topic.keys), 1024), inline=False)
    embed.set_footer(text="/help shows everything your roles allow")
    return embed


async def overview_pages(
    bot: "ModBot", guild: discord.Guild, member: discord.abc.User, commands: dict[str, app_commands.Command],
    held: frozenset[str] | None = None,
) -> list[discord.Embed]:
    """First page: who you are to the bot. Then one list per category (only what you can use), then what is locked."""
    held = await held_keys(bot, member) if held is None else held
    perms = bot.permissions
    available = [t for t in TOPICS if topic_open(t, held)]
    commands_total = sum(1 for t in TOPICS if not t.guide)
    commands_open = sum(1 for t in available if not t.guide)

    if perms.is_superuser(member):
        rank = "You are the bot owner or server owner, so you can use everything."
    else:
        top = perms.highest_tier(member)
        rank = f"Your rank: **{TIER_LABELS[top]}**." if top else "You have no staff rank."
    intro = [rank, f"You can use **{commands_open}** of **{commands_total}** commands."]
    tier = perms.highest_tier(member)
    extra = sorted(held - (TIER_PERMISSIONS[tier] if tier else frozenset()))
    if extra and not perms.is_superuser(member):
        intro.append("Extra permissions from `/config grant`: " + ", ".join(f"`{k}`" for k in extra))
    if not any(t.keys for t in available):
        intro.append("Moderation commands are for staff, but there is still plenty here for members (below).")
    intro.append("\n`/help command:<name>` explains one command, for example `/help command:ban`.\n"
                 "Guides: `appeals`, `tickets`, `feedback`, `permissions`.")
    pages: list[discord.Embed] = [embeds.info_embed("\n".join(intro), title="Help")]
    if held:
        pages[0].add_field(name="Permissions you hold", value=embeds.truncate(" ".join(f"`{k}`" for k in sorted(held)), 1024), inline=False)

    for key, title, emoji in CATEGORIES:
        lines = []
        for t in available:
            if t.category != key:
                continue
            command = commands.get(t.name)
            text = embeds.truncate(summary_of(t, command), 90)
            lines.append(f"`{_label(t)}`: {text}" if not t.guide else f"`{t.name}` (guide): {text}")
        for i, part in enumerate(chunk(lines, 12)):
            suffix = " (continued)" if i else ""
            pages.append(embeds.info_embed("\n".join(part), title=f"{emoji} {title}{suffix}"))

    locked = [t for t in TOPICS if not topic_open(t, held)]
    lines = [f"`{_label(t)}`: {ranks_text(t.keys)}" for t in locked]
    for i, part in enumerate(chunk(lines, 12)):
        pages.append(embeds.info_embed(
            "\n".join(part), title="🔒 Locked for you" + (" (continued)" if i else ""),
        ))
    if locked:
        pages[-1].set_footer(text="Ranks listed are the defaults; a role can also be granted a permission with /config grant")

    total = len(pages)
    for i, page in enumerate(pages, start=1):
        if page.footer.text is None:
            page.set_footer(text=f"Page {i}/{total} · /help command:<name> for details")
        else:
            page.set_footer(text=f"Page {i}/{total} · {page.footer.text}")
    return pages


def autocomplete_names(current: str, held: Iterable[str]) -> list[tuple[str, str]]:
    """(label, value) pairs: what you can use first, then the rest."""
    needle = normalize(current)
    held = set(held)
    matches = [t for t in TOPICS if needle in t.name]
    matches.sort(key=lambda t: (not topic_open(t, held), not t.name.startswith(needle), t.name))
    return [((f"/{t.name}" if not t.guide else f"{t.name} (guide)") + ("" if topic_open(t, held) else " 🔒"), t.name) for t in matches[:25]]
