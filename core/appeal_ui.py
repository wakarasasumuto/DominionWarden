"""Appeal buttons, the appeal form and the staff review flow.

Member side
    The DM sent for a ban or mute carries an **Appeal** button. It opens a form; the answers are
    posted to the appeals channel (``/channel appeals``).

Staff side
    Every appeal message has **Accept**, **Deny** and **Punishment log** buttons. Accept lifts the
    ban / mute, Deny is final for that punishment, Punishment log opens the member's ``/modlogs``.

All buttons are *dynamic items*: their custom_id carries the data they need, so they keep working
after a bot restart without re-registering any message.
"""
from __future__ import annotations

import logging
import re
import time
from typing import TYPE_CHECKING, cast

import discord

from config import TIER_LABELS, TIER_ORDER
from core.actions import api_action, audit_reason, notify_target, persist, resolve_user
from core.appeals import APPEAL_CHANNEL_KEY, Appeal
from core.case_ui import CaseBrowser
from core.cases import Action, Case
from core.checks import ensure_bot_permissions
from core.errors import ModerationError
from utils import embeds
from utils.responses import respond

if TYPE_CHECKING:
    from bot import ModBot

log = logging.getLogger(__name__)

_NO_MENTIONS = discord.AllowedMentions.none()


def _bot(interaction: discord.Interaction) -> "ModBot":
    return cast("ModBot", interaction.client)


# ══ member side ══════════════════════════════════════════════════════
async def appeal_dm_view(bot: "ModBot", guild: discord.Guild, kind: str) -> discord.ui.View | None:
    """The view with the Appeal button for a punishment DM, or None while appeals are switched off."""
    try:
        channel_id = await bot.db.get_setting(guild.id, APPEAL_CHANNEL_KEY)
    except Exception:  # never let this block a punishment
        log.exception("Could not read the appeals channel setting")
        return None
    if channel_id is None:
        return None
    view = discord.ui.View(timeout=None)
    view.add_item(AppealStartButton(guild.id, kind))
    return view


async def find_punishment(bot: "ModBot", guild: discord.Guild, user_id: int, kind: str) -> Case:
    """The member's *current* ban / mute case, or a friendly ``ModerationError``."""
    if kind == "ban":
        cases = await bot.cases.for_target(guild.id, user_id, actions=[Action.BAN], active_only=True, limit=1)
        if not cases:
            raise ModerationError("I can't find an active ban for you in that server.")
        try:
            await guild.fetch_ban(discord.Object(id=user_id))
        except discord.NotFound:
            raise ModerationError("You are not banned from that server (anymore).") from None
        except discord.HTTPException:
            log.warning("Could not verify the ban of %s in guild %s; trusting the case record", user_id, guild.id)
        return cases[0]

    mute = await bot.cases.get_active_mute(guild.id, user_id)
    if mute is None or (mute.expires_at is not None and mute.expires_at <= int(time.time())):
        raise ModerationError("You are not muted in that server (anymore).")
    case = await bot.cases.get(guild.id, mute.case_id)
    if case is None:
        raise ModerationError("I can't find your mute record. Please contact the staff team.")
    return case


async def _review_message_missing(guild: discord.Guild, appeal: Appeal) -> bool:
    """True when the staff message of a pending appeal was deleted (the appeal can never be answered)."""
    if not (appeal.channel_id and appeal.message_id):
        return False
    try:
        channel = guild.get_channel_or_thread(appeal.channel_id) or await guild.fetch_channel(appeal.channel_id)
        await channel.fetch_message(appeal.message_id)  # type: ignore[union-attr]
    except discord.NotFound:
        return True
    except (discord.HTTPException, AttributeError):
        return False
    return False


async def ensure_can_appeal(bot: "ModBot", guild: discord.Guild, user_id: int, case_id: int) -> None:
    """Raise a friendly error if the member has a pending appeal or this punishment was already denied."""
    pending = await bot.appeals.pending(guild.id, user_id)
    if pending is not None and await _review_message_missing(guild, pending):
        log.info("Dropping appeal %s: its staff message was deleted", pending.id)
        await bot.appeals.cancel(pending.id)
    await bot.appeals.check(guild.id, user_id, case_id)


async def _appeals_channel(bot: "ModBot", guild: discord.Guild) -> discord.abc.Messageable:
    channel_id = await bot.db.get_setting(guild.id, APPEAL_CHANNEL_KEY)
    if channel_id is None:
        raise ModerationError("Appeals aren't open on that server right now. Please contact the staff team.")
    channel = await bot.modlog.resolve_channel(guild, channel_id)
    if channel is None:
        raise ModerationError("The staff team's appeals channel is unavailable. Please contact them directly.")
    perms = channel.permissions_for(guild.me)  # type: ignore[union-attr]
    if not (perms.view_channel and perms.send_messages and perms.embed_links):
        raise ModerationError("I can't post in the appeals channel right now. Please contact the staff team directly.")
    return channel


class AppealStartButton(
    discord.ui.DynamicItem[discord.ui.Button], template=r"appeal:start:(?P<guild>\d+):(?P<kind>ban|mute)"
):
    """The Appeal button in a ban / mute DM. The member is whoever presses it."""

    def __init__(self, guild_id: int, kind: str) -> None:
        super().__init__(
            discord.ui.Button(
                label="Appeal", style=discord.ButtonStyle.primary, custom_id=f"appeal:start:{guild_id}:{kind}"
            )
        )
        self.guild_id = guild_id
        self.kind = kind

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /):
        return cls(int(match["guild"]), match["kind"])

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = _bot(interaction)
        log.info("Appeal button pressed by %s (server %s, %s)", interaction.user.id, self.guild_id, self.kind)
        try:
            guild = bot.get_guild(self.guild_id)
            if guild is None:
                raise ModerationError("I'm no longer in that server, so I can't take an appeal for it.")
            await _appeals_channel(bot, guild)
            case = await find_punishment(bot, guild, interaction.user.id, self.kind)
            await ensure_can_appeal(bot, guild, interaction.user.id, case.case_id)
        except ModerationError as exc:
            await respond(interaction, embed=embeds.error_embed(exc.message))
            return
        await interaction.response.send_modal(AppealModal(guild, self.kind))

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.error("Error in the appeal button", exc_info=error)
        await respond(interaction, embed=embeds.error_embed("Something went wrong. Please try again in a moment."))


class AppealModal(discord.ui.Modal):
    """The form every appeal starts with (edit the questions here)."""

    def __init__(self, guild: discord.Guild, kind: str) -> None:
        super().__init__(title=f"Appeal your {kind}", timeout=900)
        self.guild_id = guild.id
        self.kind = kind
        self.story = discord.ui.TextInput(
            label="What happened, in your own words?",
            style=discord.TextStyle.paragraph,
            min_length=10,
            max_length=1000,
            placeholder="Tell us your side of the story.",
        )
        self.why = discord.ui.TextInput(
            label=f"Why should we lift this {kind}?",
            style=discord.TextStyle.paragraph,
            min_length=10,
            max_length=1000,
            placeholder="What has changed, or why was it a mistake?",
        )
        self.extra = discord.ui.TextInput(
            label="Anything else? Links, proof, context",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=500,
        )
        for item in (self.story, self.why, self.extra):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        bot = _bot(interaction)
        await interaction.response.defer(ephemeral=True)
        guild = bot.get_guild(self.guild_id)
        try:
            if guild is None:
                raise ModerationError("I'm no longer in that server, so I can't take an appeal for it.")
            case = await find_punishment(bot, guild, interaction.user.id, self.kind)
            channel = await _appeals_channel(bot, guild)
            appeal = await bot.appeals.create(
                guild_id=guild.id,
                user_id=interaction.user.id,
                case_id=case.case_id,
                kind=self.kind,
                answers={
                    "story": self.story.value.strip(),
                    "why": self.why.value.strip(),
                    "extra": self.extra.value.strip(),
                },
            )
            try:
                message = await channel.send(
                    embed=embeds.appeal_embed(appeal, case, user=interaction.user),
                    view=review_view(appeal.id),
                    allowed_mentions=_NO_MENTIONS,
                )
            except discord.HTTPException:
                log.warning("Could not post appeal %s", appeal.id, exc_info=True)
                await bot.appeals.cancel(appeal.id)  # so the member can try again
                raise ModerationError(
                    "I couldn't deliver your appeal to the staff team. Please try again later or contact them directly."
                ) from None
            try:
                await bot.appeals.set_message(appeal.id, message.channel.id, message.id)
            except Exception:
                log.exception("Appeal %s was posted but its message id could not be saved", appeal.id)
        except ModerationError as exc:
            await respond(interaction, embed=embeds.error_embed(exc.message))
            return
        hours = bot.appeals.auto_deny_seconds // 3600
        await respond(
            interaction,
            embed=embeds.success_embed(
                f"Your {self.kind} appeal (#{appeal.id}) was sent to the staff team of **{guild.name}**.\n"
                "You'll get a DM here when they have decided.\n\n"
                f"If it is denied, or nobody answers within {hours} hours, this {self.kind} can't be appealed again. "
                "A future punishment can be.",
                title="Appeal submitted",
            ),
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.error("Error in the appeal form", exc_info=error)
        await respond(interaction, embed=embeds.error_embed("Something went wrong while sending your appeal."))


# ══ staff side ═══════════════════════════════════════════════════════
def review_view(appeal_id: int, *, decided: bool = False) -> discord.ui.View:
    """Accept / Deny / Punishment log. After a decision Accept and Deny are greyed out."""
    view = discord.ui.View(timeout=None)
    view.add_item(AppealReviewButton("accept", appeal_id, disabled=decided))
    view.add_item(AppealReviewButton("deny", appeal_id, disabled=decided))
    view.add_item(AppealReviewButton("log", appeal_id))
    return view


async def _require(bot: "ModBot", member: discord.abc.User, *keys: str) -> None:
    for key in keys:
        if not await bot.permissions.has_permission(member, key):
            raise ModerationError("You don't have permission to do that.")


async def _require_seniority(
    bot: "ModBot", guild: discord.Guild, member: discord.abc.User, appeal: Appeal
) -> None:
    """Only staff at least as senior as the moderator who issued the punishment may answer its appeal.

    Example: a mute by a Senior Moderator can only be answered by Senior Moderators and above, not by
    Moderators. Compared by the issuer's *current* tier. If the issuer left the server or has no tier
    role there is nothing to compare, and the normal permissions decide. Owners are never blocked.
    """
    if bot.permissions.is_superuser(member):
        return
    case = await bot.cases.get(guild.id, appeal.case_id)
    if case is None or case.moderator_id == member.id:
        return
    issuer = guild.get_member(case.moderator_id)
    if issuer is None:
        try:
            issuer = await guild.fetch_member(case.moderator_id)
        except discord.HTTPException:
            return  # left the server
    issuer_tier = bot.permissions.highest_tier(issuer)
    if issuer_tier is None:
        return
    reviewer_tier = bot.permissions.highest_tier(member)  # no tier role -> lowest
    if reviewer_tier is None or TIER_ORDER.index(reviewer_tier) > TIER_ORDER.index(issuer_tier):
        label = TIER_LABELS.get(issuer_tier, issuer_tier)
        who = f"a **{label}**" if TIER_ORDER.index(issuer_tier) == 0 else f"a **{label}** or higher"
        raise ModerationError(
            f"This {appeal.kind} was issued by a **{label}**, so only {who} can answer its appeal."
        )


async def _require_review(
    bot: "ModBot", member: discord.abc.User, appeal: Appeal, accept: bool, guild: discord.Guild | None = None
) -> None:
    """Deny needs ``appeals``; accepting additionally needs the right to lift that punishment.
    With ``guild`` the reviewer must also be as senior as the moderator who issued the punishment."""
    keys = ["appeals"]
    if accept:
        keys.append("unban" if appeal.kind == "ban" else "unmute")
    await _require(bot, member, *keys)
    if guild is not None:
        await _require_seniority(bot, guild, member, appeal)


_BUTTONS = {
    "accept": ("Accept", discord.ButtonStyle.success),
    "deny": ("Deny", discord.ButtonStyle.danger),
    "log": ("Punishment log", discord.ButtonStyle.secondary),
}


class AppealReviewButton(
    discord.ui.DynamicItem[discord.ui.Button], template=r"appeal:review:(?P<action>accept|deny|log):(?P<id>\d+)"
):
    def __init__(self, action: str, appeal_id: int, *, disabled: bool = False) -> None:
        label, style = _BUTTONS[action]
        super().__init__(
            discord.ui.Button(
                label=label, style=style, custom_id=f"appeal:review:{action}:{appeal_id}", disabled=disabled
            )
        )
        self.action = action
        self.appeal_id = appeal_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /):
        return cls(match["action"], int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = _bot(interaction)
        guild = interaction.guild
        try:
            if guild is None:
                raise ModerationError("This button only works inside the server.")
            appeal = await bot.appeals.get(self.appeal_id)
            if appeal is None or appeal.guild_id != guild.id:
                raise ModerationError("That appeal no longer exists.")

            if self.action == "log":
                await _require(bot, interaction.user, "modlogs")
                await interaction.response.defer(ephemeral=True, thinking=True)
                user = await resolve_user(bot, appeal.user_id)
                label = f"{user.name} ({user.id})" if user else str(appeal.user_id)
                browser = CaseBrowser(
                    bot, owner_id=interaction.user.id, guild=guild, kind="modlogs",
                    target_id=appeal.user_id, target_label=label,
                )
                await browser.start(interaction)
                return

            accept = self.action == "accept"
            await _require_review(bot, interaction.user, appeal, accept, guild)
            if appeal.status != "pending":
                raise ModerationError(f"This appeal was already {appeal.status}.")
        except ModerationError as exc:
            await respond(interaction, embed=embeds.error_embed(exc.message))
            return
        await interaction.response.send_modal(DecisionModal(appeal.id, accept))

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.error("Error in an appeal review button", exc_info=error)
        await respond(interaction, embed=embeds.error_embed("Something went wrong while handling that button."))


class DecisionModal(discord.ui.Modal):
    """Confirmation step for Accept / Deny with an optional note that is sent to the member."""

    def __init__(self, appeal_id: int, accept: bool) -> None:
        super().__init__(title=f"{'Accept' if accept else 'Deny'} appeal #{appeal_id}", timeout=300)
        self.appeal_id = appeal_id
        self.accept = accept
        self.note = discord.ui.TextInput(
            label="Message to the member (optional)",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=500,
            placeholder="Shown in the DM they receive. Leave empty to send none.",
        )
        self.add_item(self.note)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        bot = _bot(interaction)
        await interaction.response.defer(ephemeral=True)
        try:
            guild = interaction.guild
            if guild is None:
                raise ModerationError("This only works inside the server.")
            embed = await execute_decision(bot, interaction, guild, self.appeal_id, self.accept, self.note.value)
        except ModerationError as exc:
            await respond(interaction, embed=embeds.error_embed(exc.message))
            return
        await respond(interaction, embed=embed)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.error("Error while deciding an appeal", exc_info=error)
        await respond(interaction, embed=embeds.error_embed("Something went wrong while saving the decision."))


async def _lift_punishment(
    bot: "ModBot", interaction: discord.Interaction, guild: discord.Guild, appeal: Appeal, reviewer: discord.abc.User, reason: str
) -> tuple[Case | None, str]:
    """Remove the ban / mute. Returns the unban / unmute case (None if there was nothing left to lift)."""
    uid = appeal.user_id
    meta = {"appeal_id": appeal.id}
    if appeal.kind == "ban":
        ensure_bot_permissions(guild, "ban_members")
        lifted = True
        async with api_action(bot, interaction, "unban", uid):
            try:
                entry = await guild.fetch_ban(discord.Object(id=uid))
                await guild.unban(entry.user, reason=audit_reason(reviewer, reason))
            except discord.NotFound:
                lifted = False  # somebody lifted it already
        if not lifted:
            reason += " (the ban was already lifted)"
        case = await persist(
            bot.cases.record_unban(guild_id=guild.id, target_id=uid, moderator_id=reviewer.id, reason=reason, metadata=meta)
        )
        return case, "The ban was lifted." if lifted else "The ban had already been lifted."

    ensure_bot_permissions(guild, "moderate_members")
    was_timed_out = False
    async with api_action(bot, interaction, "unmute", uid):
        member = guild.get_member(uid)
        if member is None:
            try:
                member = await guild.fetch_member(uid)
            except discord.NotFound:
                member = None  # they left the server; only the record needs closing
        if member is not None and member.is_timed_out():
            bot.suppress_timeout_event(guild.id, uid)
            await member.timeout(None, reason=audit_reason(reviewer, reason))
            was_timed_out = True
    if was_timed_out or await bot.cases.get_active_mute(guild.id, uid) is not None:
        case = await persist(
            bot.cases.record_unmute(guild_id=guild.id, target_id=uid, moderator_id=reviewer.id, reason=reason, metadata=meta)
        )
        return case, "The mute was lifted."
    return None, "The mute had already ended."


async def execute_decision(
    bot: "ModBot", interaction: discord.Interaction, guild: discord.Guild, appeal_id: int, accept: bool, note_text: str
) -> discord.Embed:
    """Accept or deny an appeal. Returns the private confirmation shown to the reviewer."""
    reviewer = interaction.user
    note = note_text.strip() or None
    appeal = await bot.appeals.get(appeal_id)
    if appeal is None or appeal.guild_id != guild.id:
        raise ModerationError("That appeal no longer exists.")
    await _require_review(bot, reviewer, appeal, accept, guild)  # permissions may have changed since the click

    user = await resolve_user(bot, appeal.user_id)
    lift_case: Case | None = None
    outcome = "Appeal denied."
    async with bot.guard.acquire(guild.id, appeal.user_id):
        appeal = await bot.appeals.get(appeal_id)
        if appeal is None:
            raise ModerationError("That appeal no longer exists.")
        if appeal.status != "pending":
            raise ModerationError(f"This appeal was already {appeal.status}.")
        if accept:
            reason = f"Appeal #{appeal.id} accepted" + (f": {note}" if note else "")
            lift_case, outcome = await _lift_punishment(
                bot, interaction, guild, appeal, reviewer, embeds.truncate(reason, 512)
            )
        appeal = await persist(
            bot.appeals.decide(appeal.id, "accepted" if accept else "denied", reviewer.id, note)
        )

    # ── everything below is best effort: the decision itself is already saved ──
    punishment = await bot.cases.get(guild.id, appeal.case_id)
    if lift_case is not None:
        await bot.modlog.log_case(
            guild, lift_case, target=user, moderator=reviewer,
            extra_fields=[("Appeal", f"#{appeal.id} accepted", True)],
        )
    else:
        await bot.modlog.log_event(
            guild,
            actor=reviewer,
            title=f"Appeal #{appeal.id} {'accepted' if accept else 'denied'}",
            color=embeds.COLORS["success"] if accept else embeds.COLORS["error"],
            fields=[
                ("Member", embeds.mention(appeal.user_id), True),
                ("Type", appeal.kind.title(), True),
                ("Decided by", embeds.mention(reviewer.id), True),
                *([("Note", note, False)] if note else []),
            ],
        )

    dm_sent: bool | None = None
    if user is not None:
        dm = await notify_target(
            user,
            embeds.appeal_result_dm(guild, appeal, accepted=accept, note=note),
        )
        dm_sent = dm is not None

    await _refresh_review_message(guild, appeal, punishment, user)

    description = outcome if accept else (
        f"The member can't appeal this {appeal.kind} again (a future punishment can be appealed)."
    )
    embed = embeds.success_embed(description, title=f"Appeal #{appeal.id} {'accepted' if accept else 'denied'}")
    if dm_sent is True:
        embed.set_footer(text="Member notified by DM")
    elif dm_sent is False:
        embed.set_footer(text="Could not DM the member (DMs closed)")
    return embed


# ══ automatic denial ═════════════════════════════════════════════════
async def auto_deny_overdue(bot: "ModBot") -> int:
    """Deny every pending appeal that nobody answered in time. Returns how many were denied."""
    denied = 0
    for appeal in await bot.appeals.overdue():
        try:
            if await _auto_deny(bot, appeal):
                denied += 1
        except Exception:
            log.exception("Could not auto-deny appeal %s", appeal.id)
    return denied


async def _auto_deny(bot: "ModBot", appeal: Appeal) -> bool:
    guild = bot.get_guild(appeal.guild_id)
    if guild is None:
        return False  # not cached right now (outage); try again on the next tick
    hours = bot.appeals.auto_deny_seconds // 3600
    note = f"Denied automatically: nobody answered within {hours} hours."
    try:
        # Same lock the reviewers use: never deny while a reviewer is lifting the punishment.
        async with bot.guard.acquire(guild.id, appeal.user_id):
            decided = await persist(bot.appeals.decide(appeal.id, "denied", bot.user.id, note))  # type: ignore[union-attr]
    except ModerationError:
        return False  # busy right now, or a reviewer answered first
    log.info("Appeal %s denied automatically after %s hours", decided.id, hours)

    # ── everything below is best effort: the decision itself is already saved ──
    user = await resolve_user(bot, decided.user_id)
    try:
        await bot.modlog.log_event(
            guild,
            title=f"Appeal #{decided.id} denied automatically",
            color=embeds.COLORS["error"],
            fields=[
                ("Member", embeds.mention(decided.user_id), True),
                ("Type", decided.kind.title(), True),
                ("Reason", note, False),
            ],
        )
        if user is not None:
            await notify_target(
                user,
                embeds.appeal_result_dm(
                    guild, decided, accepted=False, note=None, auto_hours=hours
                ),
            )
        punishment = await bot.cases.get(guild.id, decided.case_id)
        await _refresh_review_message(guild, decided, punishment, user)
    except Exception:
        log.exception("Appeal %s was denied but a follow-up step failed", decided.id)
    return True


async def _refresh_review_message(
    guild: discord.Guild, appeal: Appeal, case: Case | None, user: discord.abc.User | None
) -> None:
    """Show the decision on the staff message and grey out Accept / Deny."""
    if not (appeal.channel_id and appeal.message_id):
        return
    try:
        channel = guild.get_channel_or_thread(appeal.channel_id) or await guild.fetch_channel(appeal.channel_id)
        await channel.get_partial_message(appeal.message_id).edit(  # type: ignore[union-attr]
            embed=embeds.appeal_embed(appeal, case, user=user), view=review_view(appeal.id, decided=True)
        )
    except (discord.HTTPException, AttributeError):
        log.warning("Could not update the staff message of appeal %s", appeal.id, exc_info=True)
