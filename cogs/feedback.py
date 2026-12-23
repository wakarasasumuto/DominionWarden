"""/feedback - suggestions and bug reports (setup, lookups, the developer queue) plus the background work:
registering new forum posts, noticing author replies, closing posts nobody answers, and reminding staff."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from config import (
    FEEDBACK_NEEDS_INFO_EXPIRE_SECONDS, FEEDBACK_REMIND_FROM_DAYS, FEEDBACK_REMIND_INTERVAL_SECONDS,
    FEEDBACK_REMIND_PING_DAYS, FEEDBACK_REMIND_UNTIL_DAYS,
)
from core import feedback_ui
from core.checks import ensure_channel_permissions, require_any_permission, require_permission
from core.errors import ModerationError
from core.feedback import (
    FORUM_SETTINGS, KIND_LABEL, KIND_PREFIX, RATING_LABELS, RATING_NAME, SETTING_BUGS, SETTING_DEV, SETTING_LOG, SETTING_HIGH,
    SETTING_REMIND_HIGH, SETTING_REMIND_STAFF, SETTING_STAFF, SETTING_SUGGESTIONS, STAGE_SETTINGS, STATUS_EMOJI,
    STATUS_LABELS, Submission, status_label,
)
from utils import embeds
from utils.pagination import Paginator, chunk
from utils.responses import respond

if TYPE_CHECKING:
    from bot import ModBot

log = logging.getLogger(__name__)

PER_PAGE = 10
KIND_CHOICES = [app_commands.Choice(name="Suggestions", value="suggestion"), app_commands.Choice(name="Bug reports", value="bug")]
STATUS_CHOICES = [app_commands.Choice(name="Active (not finished)", value="active")] + [
    app_commands.Choice(name=label, value=key) for key, label in STATUS_LABELS.items()
]
ACTIVE_STATUSES = [s for s in STATUS_LABELS if s not in {"declined", "invalid", "duplicate", "cannot_reproduce", "done", "wont_do"}]
CHANNEL_LABELS = {
    SETTING_SUGGESTIONS: "Suggestions forum",
    SETTING_BUGS: "Bug reports forum",
    SETTING_STAFF: "Staff reviews",
    SETTING_HIGH: "High staff reviews",
    SETTING_DEV: "Developer queue",
}


class FeedbackCog(commands.GroupCog, name="feedback", description="Suggestions and bug reports"):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot
        super().__init__()

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(feedback_ui.FeedbackButton)
        self.housekeeping.start()

    async def cog_unload(self) -> None:
        self.housekeeping.cancel()
        self.bot.remove_dynamic_items(feedback_ui.FeedbackButton)

    # ── helpers ──────────────────────────────────────────────────────
    async def _settings(self, guild_id: int) -> dict[str, int | None]:
        return {key: await self.bot.db.get_setting(guild_id, key) for key in CHANNEL_LABELS}

    async def _ready(self, guild_id: int) -> bool:
        """Posts are only picked up once all three review channels exist, so none get stuck without a card."""
        return all([await self.bot.db.get_setting(guild_id, key) for key in STAGE_SETTINGS.values()])

    async def _config_embed(self, guild: discord.Guild) -> discord.Embed:
        values = await self._settings(guild.id)
        embed = embeds.info_embed(title="Feedback system")
        for key, label in CHANNEL_LABELS.items():
            embed.add_field(name=label, value=f"<#{values[key]}>" if values[key] else "Not set", inline=True)
        log_id = await self.bot.db.get_setting(guild.id, SETTING_LOG)
        embed.add_field(name="Review logs", value=f"<#{log_id}>" if log_id else "Not set (uses the bot log)", inline=True)
        ready = all(values[k] for k in STAGE_SETTINGS.values())
        status = []
        for kind, key in FORUM_SETTINGS.items():
            on = ready and values[key]
            status.append(f"{KIND_LABEL[kind]}s: {'**on**' if on else 'off'}")
        embed.add_field(name="Intake", value="\n".join(status), inline=False)
        if not ready:
            embed.add_field(
                name="Still needed",
                value="Set `staff_reviews`, `high_staff_reviews` and `developer_queue` with `/feedback setup`. "
                "Posts are only picked up once all three exist.",
                inline=False,
            )
        perms = self.bot.permissions
        lines = []
        for key, name in (("feedback", "Staff review"), ("feedback.high", "High staff"), ("feedback.dev", "Developer")):
            roles = perms.tier_role_ids(key) | await perms.granted_role_ids(guild.id, key)
            lines.append(f"**{name}** (`{key}`): " + (" ".join(f"<@&{r}>" for r in sorted(roles)) or "nobody yet"))
        embed.add_field(name="Who can do what", value="\n".join(lines), inline=False)
        if not (perms.tier_role_ids("feedback.dev") | await perms.granted_role_ids(guild.id, "feedback.dev")):
            embed.add_field(
                name="Developer role",
                value="Nobody can use the developer buttons yet. Run `/config grant permission:feedback.dev role:@Developer`.",
                inline=False,
            )
        return embed

    # ── /feedback setup ──────────────────────────────────────────────
    @app_commands.command(name="setup", description="Choose the forums and review channels (only the ones you give are changed)")
    @app_commands.describe(
        suggestions="Forum channel where members post suggestions",
        bugs="Forum channel where members post bug reports",
        staff_reviews="Private channel for posts waiting for first review",
        high_staff_reviews="Private channel for posts waiting for approval",
        developer_queue="Channel for approved suggestions and confirmed bugs",
    )
    @app_commands.guild_only()
    @require_permission("config")
    async def setup_channels(
        self,
        interaction: discord.Interaction,
        suggestions: Optional[discord.ForumChannel] = None,
        bugs: Optional[discord.ForumChannel] = None,
        staff_reviews: Optional[discord.TextChannel] = None,
        high_staff_reviews: Optional[discord.TextChannel] = None,
        developer_queue: Optional[discord.TextChannel] = None,
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        given: dict[str, discord.abc.GuildChannel | None] = {
            SETTING_SUGGESTIONS: suggestions, SETTING_BUGS: bugs, SETTING_STAFF: staff_reviews,
            SETTING_HIGH: high_staff_reviews, SETTING_DEV: developer_queue,
        }
        changes = {k: v for k, v in given.items() if v is not None}
        if not changes:
            await respond(interaction, embed=await self._config_embed(guild))
            return

        # (slash commands are acknowledged by the command tree before they run, so no defer here)
        # every channel is used once
        merged = {**await self._settings(guild.id), **{k: v.id for k, v in changes.items()}}
        used = [v for v in merged.values() if v]
        if len(used) != len(set(used)):
            raise ModerationError("Each of the five channels must be a different channel.")

        for key, channel in changes.items():
            if isinstance(channel, discord.ForumChannel):
                ensure_channel_permissions(
                    channel, guild, "view_channel", "send_messages_in_threads", "embed_links", "manage_threads", "read_message_history"
                )
            else:
                ensure_channel_permissions(channel, guild, "view_channel", "send_messages", "embed_links")

        notes: list[str] = []
        for kind, key in FORUM_SETTINGS.items():
            forum = changes.get(key)
            if isinstance(forum, discord.ForumChannel):
                added = await feedback_ui.ensure_tags(forum, kind, guild.me)
                notes.append(f"{forum.mention}: " + (f"added {added} status tags." if added else "status tags are already in place."))
                if forum.flags.require_tag:
                    notes.append(
                        f"⚠️ {forum.mention} has **Require tags** switched on. The status tags are moderator-only, so members "
                        "couldn't post. Turn that option off in the forum's settings."
                    )

        for key, channel in changes.items():
            await self.bot.db.set_setting(guild.id, key, channel.id)
        await feedback_ui.log_feedback_event(
            self.bot,
            guild,
            actor=interaction.user,
            title="Feedback channels set",
            fields=[(CHANNEL_LABELS[k], v.mention, True) for k, v in changes.items()],
        )
        embed = await self._config_embed(guild)
        if notes:
            embed.add_field(name="Notes", value="\n".join(notes), inline=False)
        await respond(interaction, embed=embed)

    # ── /feedback reviewlogs ─────────────────────────────────────────
    @app_commands.command(name="reviewlogs", description="Send every feedback log to this channel (omit to go back to the bot log)")
    @app_commands.describe(channel="Channel for all feedback logs, like #review-logs")
    @app_commands.guild_only()
    @require_permission("config")
    async def reviewlogs(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None) -> None:
        guild = interaction.guild
        assert guild is not None
        if channel is not None:
            ensure_channel_permissions(channel, guild, "view_channel", "send_messages", "embed_links")
            others = {k: v for k, v in (await self._settings(guild.id)).items() if v}
            if channel.id in others.values():
                raise ModerationError("That channel is already used by the feedback system. Pick a separate channel for the logs.")
        await self.bot.db.set_setting(guild.id, SETTING_LOG, channel.id if channel else None)
        posted = await feedback_ui.log_feedback_event(
            self.bot, guild, actor=interaction.user, title="Review logs channel changed",
            fields=[("New channel", channel.mention if channel else "Moderation log (default)", True)],
        )
        note = "" if posted else "\nI couldn't post a test message there - check the channel and my permissions."
        text = (
            f"All feedback logs now go to {channel.mention}." if channel
            else "Feedback logs go to the bot log again."
        )
        await respond(interaction, embed=embeds.success_embed(text + note))

    # ── /feedback disable ────────────────────────────────────────────
    @app_commands.command(name="disable", description="Stop picking up new posts from a forum (existing posts keep working)")
    @app_commands.describe(what="What to turn off")
    @app_commands.choices(
        what=[
            app_commands.Choice(name="Suggestions", value="suggestion"),
            app_commands.Choice(name="Bug reports", value="bug"),
            app_commands.Choice(name="Everything (also forgets the review channels)", value="all"),
        ]
    )
    @app_commands.guild_only()
    @require_permission("config")
    async def disable(self, interaction: discord.Interaction, what: app_commands.Choice[str]) -> None:
        guild = interaction.guild
        assert guild is not None
        keys = list(CHANNEL_LABELS) if what.value == "all" else [FORUM_SETTINGS[what.value]]
        for key in keys:
            await self.bot.db.set_setting(guild.id, key, None)
        await feedback_ui.log_feedback_event(
            self.bot, guild, actor=interaction.user, title="Feedback turned off", fields=[("What", what.name, True)]
        )
        await respond(
            interaction,
            embed=embeds.success_embed(
                "New posts are no longer picked up. Posts that are already in the system keep their buttons and tags."
            ),
        )

    # ── /feedback view ───────────────────────────────────────────────
    @app_commands.command(name="view", description="Show the feedback setup and who can do what")
    @app_commands.guild_only()
    @require_permission("config")
    async def view(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        assert guild is not None
        embed = await self._config_embed(guild)
        counts = await self.bot.feedback.counts(guild.id)
        for kind in ("suggestion", "bug"):
            open_ = sum(n for (k, s), n in counts.items() if k == kind and s in ACTIVE_STATUSES)
            total = sum(n for (k, _), n in counts.items() if k == kind)
            embed.add_field(name=f"{KIND_LABEL[kind]}s", value=f"{open_} active · {total} total", inline=True)
        await respond(interaction, embed=embed)

    # ── /feedback info | list | queue ────────────────────────────────
    @app_commands.command(name="info", description="Show everything about one suggestion or bug report")
    @app_commands.describe(post="Its ID (like S-0042 or B-0017) or a link to its forum post")
    @app_commands.guild_only()
    @require_any_permission("feedback", "feedback.high", "feedback.dev")
    async def info(self, interaction: discord.Interaction, post: str) -> None:
        guild = interaction.guild
        assert guild is not None
        sub = await self.bot.feedback.find(guild.id, post)
        if sub is None:
            raise ModerationError("I couldn't find that post. Use its ID (like `S-0042` or `B-0017`) or a link to the forum post.")
        up, down = await self.bot.feedback.votes(sub.id)
        dup = await self.bot.feedback.get(sub.duplicate_of) if sub.duplicate_of else None
        embed = feedback_ui.details_embed(sub, up, down, dup=dup, events=await self.bot.feedback.events(sub.id))
        await respond(interaction, embed=embed)

    @app_commands.command(name="list", description="List suggestions and bug reports")
    @app_commands.describe(kind="Only suggestions or only bug reports", status="Only this status (default: everything still active)")
    @app_commands.choices(kind=KIND_CHOICES, status=STATUS_CHOICES)
    @app_commands.guild_only()
    @require_any_permission("feedback", "feedback.high", "feedback.dev")
    async def list(
        self,
        interaction: discord.Interaction,
        kind: Optional[app_commands.Choice[str]] = None,
        status: Optional[app_commands.Choice[str]] = None,
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        wanted = status.value if status else "active"
        subs = await self.bot.feedback.list(
            guild.id, kind=kind.value if kind else None, statuses=ACTIVE_STATUSES if wanted == "active" else [wanted]
        )
        if not subs:
            await respond(interaction, embed=embeds.info_embed("Nothing found."))
            return
        lines = [self._line(s) for s in subs]
        title = "Active posts" if wanted == "active" else STATUS_LABELS[wanted]
        await self._paginate(interaction, lines, title, f"{len(subs)} post{'s' if len(subs) != 1 else ''}")

    @app_commands.command(name="queue", description="The developer queue, highest priority first")
    @app_commands.describe(kind="Only suggestions or only bug reports")
    @app_commands.choices(kind=KIND_CHOICES)
    @app_commands.guild_only()
    @require_any_permission("feedback", "feedback.high", "feedback.dev")
    async def queue(self, interaction: discord.Interaction, kind: Optional[app_commands.Choice[str]] = None) -> None:
        guild = interaction.guild
        assert guild is not None
        subs = await self.bot.feedback.queue(guild.id, kind.value if kind else None)
        if not subs:
            await respond(interaction, embed=embeds.info_embed("The developer queue is empty."))
            return
        lines = []
        for s in subs:
            rating = f"**{RATING_NAME[s.kind][:3]} {s.rating}/5** {RATING_LABELS[s.kind].get(s.rating or 0, '')}" if s.rating else "**unrated**"
            lines.append(f"{rating} · {self._line(s)}")
        await self._paginate(interaction, lines, "Developer queue", f"{len(subs)} item{'s' if len(subs) != 1 else ''}, highest priority first")

    @staticmethod
    def _line(s: Submission) -> str:
        return f"[{s.code}]({s.url()}) · {STATUS_EMOJI[s.status]} {s.label} · {embeds.truncate(s.title, 60)}"

    @staticmethod
    async def _paginate(interaction: discord.Interaction, lines: list[str], title: str, footer: str) -> None:
        parts = chunk(lines, PER_PAGE)
        pages = []
        for i, part in enumerate(parts, start=1):
            embed = embeds.info_embed("\n".join(part), title=title)
            embed.set_footer(text=f"Page {i}/{len(parts)} · {footer}")
            pages.append(embed)
        await Paginator(pages, interaction.user.id).start(interaction)

    # ── /feedback reopen ─────────────────────────────────────────────
    @app_commands.command(name="reopen", description="Send a post back to staff review (undo a wrong decision)")
    @app_commands.describe(post="Its ID (like S-0042 or B-0017) or a link to its forum post", note="Why (shown in the log)")
    @app_commands.guild_only()
    @require_permission("feedback.high")
    async def reopen(self, interaction: discord.Interaction, post: str, note: Optional[app_commands.Range[str, 1, 300]] = None) -> None:
        guild = interaction.guild
        assert guild is not None
        sub = await self.bot.feedback.find(guild.id, post)
        if sub is None:
            raise ModerationError("I couldn't find that post. Use its ID (like `S-0042` or `B-0017`) or a link to the forum post.")
        sub = await feedback_ui.reopen(self.bot, guild, interaction.user, sub.id, note)
        await respond(interaction, embed=embeds.success_embed(f"**{sub.code}** is back in staff review."))

    # ── new forum posts ──────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_thread_create(self, thread: discord.Thread) -> None:
        try:
            if not thread.parent_id:
                return
            kind = None
            for k, key in FORUM_SETTINGS.items():
                if await self.bot.db.get_setting(thread.guild.id, key) == thread.parent_id:
                    kind = k
            if kind is None or (self.bot.user and thread.owner_id == self.bot.user.id):
                return
            if not await self._ready(thread.guild.id):
                log.warning("A %s post was created but the feedback review channels aren't set up (/feedback setup)", kind)
                return
            await feedback_ui.intake(self.bot, thread, kind)
        except Exception:
            log.exception("Could not register a new feedback post")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """The author answering a request for details sends the post back to staff."""
        try:
            if message.author.bot or message.guild is None or not isinstance(message.channel, discord.Thread):
                return
            forums = {await self.bot.db.get_setting(message.guild.id, key) for key in FORUM_SETTINGS.values()}
            if message.channel.parent_id not in forums:
                return
            sub = await self.bot.feedback.get_by_thread(message.channel.id)
            if sub is None or sub.status != "needs_info" or message.author.id != sub.author_id:
                return
            await feedback_ui.author_replied(self.bot, message.guild, sub.id)
        except Exception:
            log.exception("Could not process a reply in a feedback post")

    @commands.Cog.listener()
    async def on_raw_thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        """A deleted forum post can't be reviewed any more, so close it instead of reminding about it."""
        try:
            sub = await self.bot.feedback.get_by_thread(payload.thread_id)
            guild = self.bot.get_guild(payload.guild_id)
            if sub is None or guild is None:
                return
            to = {"pending": "invalid", "needs_info": "invalid", "high_review": "declined"}.get(sub.status)
            if to is None:
                return  # already finished, or approved work that stays in the developer queue
            sub = await self.bot.feedback.transition(
                sub.id, to, actor_id=None, action="deleted", note="The forum post was deleted."
            )
            await feedback_ui.sync_cards(self.bot, guild, sub)
            await feedback_ui.log_change(self.bot, guild, sub, None, "deleted", None)
        except Exception:
            log.exception("Could not close a deleted feedback post")

    # ── background work ──────────────────────────────────────────────
    @tasks.loop(minutes=10)
    async def housekeeping(self) -> None:
        # Never let one bad iteration kill the loop.
        try:
            await self._expire_unanswered()
        except Exception:
            log.exception("Closing unanswered feedback posts failed")
        try:
            await self._remind()
        except Exception:
            log.exception("Feedback reminders failed")

    @housekeeping.before_loop
    async def _before_housekeeping(self) -> None:
        await self.bot.wait_until_ready()
        # before the first expiry run: pick up answers that arrived while the bot was offline
        try:
            await self._catch_up_replies()
        except Exception:
            log.exception("Checking for missed feedback replies failed")

    async def _catch_up_replies(self) -> None:
        for guild in self.bot.guilds:
            for sub in await self.bot.feedback.waiting(guild.id, "needs_info", int(time.time())):
                try:
                    thread = await feedback_ui._channel(guild, sub.thread_id)
                    if not isinstance(thread, discord.Thread):
                        continue
                    since = datetime.fromtimestamp(sub.status_changed_at, timezone.utc)
                    async for message in thread.history(after=since, limit=None):
                        if message.author.id == sub.author_id:
                            await feedback_ui.author_replied(self.bot, guild, sub.id)
                            break
                except Exception:
                    log.exception("Could not check %s for a missed reply", sub.code)

    async def _expire_unanswered(self) -> None:
        cutoff = int(time.time()) - FEEDBACK_NEEDS_INFO_EXPIRE_SECONDS
        days = FEEDBACK_NEEDS_INFO_EXPIRE_SECONDS // 86400
        for sub in await self.bot.feedback.expired_needs_info(cutoff):
            try:
                await feedback_ui.expire_needs_info(self.bot, sub, days)
            except Exception:
                log.exception("Could not close %s", sub.code)

    async def _remind(self) -> None:
        """Every 5 days per channel: list posts that are 3 or more days old.

        From 5 days the claimer of a post is pinged, or, if nobody claimed it, Senior Moderator (first review) /
        Head Administrator (high staff review). Claims only exist at first review.
        """
        now = int(time.time())
        rounds = (
            (SETTING_STAFF, "pending", SETTING_REMIND_STAFF, "senior_moderator", "Pending reviews"),
            (SETTING_HIGH, "high_review", SETTING_REMIND_HIGH, "head_admin", "Pending high staff reviews"),
        )
        for guild in self.bot.guilds:
            for channel_key, status, remind_key, tier, title in rounds:
                channel_id = await self.bot.db.get_setting(guild.id, channel_key)
                last = await self.bot.db.get_setting(guild.id, remind_key) or 0
                if not channel_id or now - last < FEEDBACK_REMIND_INTERVAL_SECONDS:
                    continue
                waiting = await self.bot.feedback.waiting(guild.id, status, now - FEEDBACK_REMIND_FROM_DAYS * 86400)
                aged = [(s, (now - s.status_changed_at) // 86400) for s in waiting]
                # 3-7 days first, so a backlog of older posts can't push them out of the list
                aged.sort(key=lambda item: item[1] > FEEDBACK_REMIND_UNTIL_DAYS)
                if not aged:
                    continue
                channel = await self.bot.modlog.resolve_channel(guild, channel_id)
                if channel is None:
                    continue

                overdue = [s for s, days in aged if days >= FEEDBACK_REMIND_PING_DAYS]
                users = sorted({s.claimed_by for s in overdue if s.claimed_by})
                roles: list[int] = []
                if any(not s.claimed_by for s in overdue):
                    roles = sorted(self.bot.permissions.settings.tier_roles.get(tier, ()))
                    if not roles:
                        log.warning("Feedback reminder: no role is configured for the %s tier, so nobody is pinged for it", tier)

                lines = []
                for number, (s, days) in enumerate(aged[:20], start=1):
                    card_channel, card_message = s.card("staff" if status == "pending" else "high")
                    url = f"https://discord.com/channels/{guild.id}/{card_channel}/{card_message}" if card_message else s.url()
                    claimer = f" · claimed by <@{s.claimed_by}>" if s.claimed_by else ""
                    age = f"older than {FEEDBACK_REMIND_UNTIL_DAYS} days" if days > FEEDBACK_REMIND_UNTIL_DAYS else f"{days} days"
                    lines.append(f"{number}. [{s.code}]({url}) - {age}{claimer}")
                if len(aged) > 20:
                    lines.append(f"… and {len(aged) - 20} more")

                mentions = [f"<@&{r}>" for r in roles] + [f"<@{u}>" for u in users]
                try:
                    await channel.send(
                        content=" ".join(mentions) or None,
                        embed=embeds.info_embed("\n".join(lines), title=f"⏰ {title}"),
                        allowed_mentions=discord.AllowedMentions(
                            everyone=False,
                            roles=[discord.Object(id=r) for r in roles],
                            users=[discord.Object(id=u) for u in users[:100]],
                        ),
                    )
                    await self.bot.db.set_setting(guild.id, remind_key, now)
                except discord.HTTPException:
                    log.warning("Could not post the feedback reminder in %s", channel_id, exc_info=True)


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(FeedbackCog(bot))
