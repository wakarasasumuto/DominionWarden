"""/staff - the staff line-up, grouped by tier.

Members are found through the tier roles from ``.env`` (ROLE_DEVELOPER, ROLE_HEAD_ADMIN,
ROLE_ADMINISTRATOR,
ROLE_SENIOR_MODERATOR, ROLE_MODERATOR, ROLE_TRIAL_MODERATOR). Somebody with several tier roles
is listed once, under their highest tier.

Besides the one-off ``/staff`` reply there is a *live board*: ``/channel staff #channel`` posts the same
line-up once and the bot keeps editing that single message whenever somebody gains, loses or changes a
tier role (promotion, demotion, joining or leaving the team), is removed from the server, or a tier role
is deleted. A slow background refresh repairs anything missed while the bot was offline.
"""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Iterable, Mapping

import discord
from discord import app_commands
from discord.ext import commands, tasks

from config import TIER_LABELS, TIER_ORDER
from utils import embeds
from utils.responses import respond

if TYPE_CHECKING:
    from bot import ModBot

log = logging.getLogger(__name__)

# guild_settings keys of the live board (values are Discord IDs)
BOARD_CHANNEL_KEY = "staff_board.channel"
BOARD_MESSAGE_KEY = "staff_board.message"
BOARD_REFRESH_DELAY = 5.0  # seconds: a burst of role changes (e.g. a restructure) becomes ONE edit
BOARD_SAFETY_REFRESH_MINUTES = 10  # catches anything missed while the bot was offline

DESCRIPTION_BUDGET = 3900  # an embed description holds 4096 characters
SEPARATOR = ", "
MORE_RESERVE = 24  # room for " … and 123 more"


def build_lineup(members: Iterable[discord.Member], tier_roles: Mapping[str, frozenset[int]]) -> dict[str, list[discord.Member]]:
    """Each (non-bot) member once, under the highest tier they hold; sorted by name."""
    lineup: dict[str, list[discord.Member]] = {tier: [] for tier in TIER_ORDER}
    for member in members:
        if member.bot:
            continue
        role_ids = {role.id for role in member.roles}
        for tier in TIER_ORDER:
            if role_ids & tier_roles.get(tier, frozenset()):
                lineup[tier].append(member)
                break
    for people in lineup.values():
        people.sort(key=lambda m: m.display_name.lower())
    return lineup


def _fit(member_lists: list[list[str]], budget: int) -> list[str]:
    """One text per tier: the mentions joined by commas, shortened ("… and 12 more") only if the team is huge.

    The space is shared fairly: small tiers keep everything, big ones split what is left.
    """
    needs = [len(SEPARATOR.join(m)) for m in member_lists]
    allowed = [0] * len(member_lists)
    remaining, left = max(budget, 0), len(member_lists)
    for i in sorted(range(len(member_lists)), key=lambda i: needs[i]):
        allowed[i] = min(needs[i], remaining // left)
        remaining -= allowed[i]
        left -= 1
    texts: list[str] = []
    for mentions, need, room in zip(member_lists, needs, allowed):
        if need <= room:
            texts.append(SEPARATOR.join(mentions))
            continue
        shown: list[str] = []
        used = 0
        for mention in mentions:
            cost = len(mention) + (len(SEPARATOR) if shown else 0)
            if used + cost > room - MORE_RESERVE:
                break
            shown.append(mention)
            used += cost
        texts.append(SEPARATOR.join(shown) + f" … and {len(mentions) - len(shown)} more")
    return texts


def staff_embed(guild: discord.Guild, lineup: Mapping[str, list[discord.Member]], tier_roles: Mapping[str, frozenset[int]]) -> discord.Embed:
    """

    @Role - 3
    @a, @b, @c

    for every tier. Roles that no longer exist are skipped (the rank is then shown by name).
    """
    headers: list[str] = []
    for tier in TIER_ORDER:
        role_line = " ".join(f"<@&{rid}>" for rid in sorted(tier_roles.get(tier, ())) if guild.get_role(rid) is not None)
        headers.append(f"{role_line or '**' + TIER_LABELS[tier] + '**'} - {len(lineup.get(tier, []))}")

    member_lists = [[m.mention for m in lineup.get(tier, [])] for tier in TIER_ORDER]
    budget = DESCRIPTION_BUDGET - sum(len(h) for h in headers) - 4 * len(TIER_ORDER)
    texts = _fit(member_lists, budget)

    sections: list[str] = []
    for tier, header, text, mentions in zip(TIER_ORDER, headers, texts, member_lists):
        if mentions:
            body = text
        elif tier_roles.get(tier) and any(guild.get_role(r) is not None for r in tier_roles[tier]):
            body = "*Nobody yet*"
        else:
            body = "*No role configured*"
        sections.append(f"{header}\n{body}")

    total = sum(len(people) for people in lineup.values())
    embed = embeds.info_embed("\n\n".join(sections), title="Staff team")
    embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else None)
    embed.set_footer(text=f"{total} staff member{'' if total == 1 else 's'}")
    return embed


class StaffCog(commands.Cog):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot
        self._pending: dict[int, asyncio.Task[None]] = {}  # guild id -> queued refresh
        self._locks: dict[int, asyncio.Lock] = {}  # one refresh per server at a time
        self._last_rendered: dict[int, tuple[str | None, str | None]] = {}  # what the board currently shows

    async def cog_load(self) -> None:
        self._safety_refresh.start()

    async def cog_unload(self) -> None:
        self._safety_refresh.cancel()
        for task in self._pending.values():
            task.cancel()
        self._pending.clear()

    # ── /staff (one-off, unchanged) ──────────────────────────────────
    @app_commands.command(name="staff", description="Show the staff team, grouped by rank")
    @app_commands.guild_only()
    @app_commands.checks.cooldown(1, 30.0)  # per member: keeps the channel from being flooded
    async def staff(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        assert guild is not None
        if not guild.chunked:
            await guild.chunk()
        tier_roles = self.bot.settings.tier_roles
        lineup = build_lineup(guild.members, tier_roles)
        await respond(interaction, embed=staff_embed(guild, lineup, tier_roles))

    # ── live board ───────────────────────────────────────────────────
    def _lock(self, guild_id: int) -> asyncio.Lock:
        return self._locks.setdefault(guild_id, asyncio.Lock())

    def _tier_role_ids(self) -> frozenset[int]:
        ids: set[int] = set()
        for role_ids in self.bot.settings.tier_roles.values():
            ids |= role_ids
        return frozenset(ids)

    async def set_board_channel(self, guild: discord.Guild, channel: discord.TextChannel | None) -> bool:
        """Start the board in ``channel`` (or stop it with ``None``). Returns False if the post failed."""
        db = self.bot.db
        async with self._lock(guild.id):
            old_channel_id = await db.get_setting(guild.id, BOARD_CHANNEL_KEY)
            old_message_id = await db.get_setting(guild.id, BOARD_MESSAGE_KEY)
            if old_channel_id is not None and old_message_id is not None:  # take the old board down
                old_channel = guild.get_channel(old_channel_id)
                if isinstance(old_channel, discord.TextChannel):
                    try:
                        await old_channel.get_partial_message(old_message_id).delete()
                    except discord.HTTPException:
                        pass
            await db.set_setting(guild.id, BOARD_MESSAGE_KEY, None)
            await db.set_setting(guild.id, BOARD_CHANNEL_KEY, channel.id if channel else None)
            self._last_rendered.pop(guild.id, None)
        if channel is None:
            return True
        return await self.refresh_board(guild, force=True)

    def schedule_refresh(self, guild_id: int, delay: float = BOARD_REFRESH_DELAY) -> None:
        """Queue a board refresh. Events arriving while one is queued are folded into it."""
        task = self._pending.get(guild_id)
        if task is not None and not task.done():
            return
        self._pending[guild_id] = asyncio.create_task(self._delayed_refresh(guild_id, delay))

    async def _delayed_refresh(self, guild_id: int, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            self._pending.pop(guild_id, None)  # events from now on queue a new refresh
            guild = self.bot.get_guild(guild_id)
            if guild is not None:
                await self.refresh_board(guild)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Staff board refresh failed for guild %s", guild_id)

    async def refresh_board(self, guild: discord.Guild, *, force: bool = False) -> bool:
        """Edit the board so it matches the current roles (posting it if the message is gone).

        Does nothing (and makes no API call) if the line-up is the same as what is already shown.
        """
        db = self.bot.db
        async with self._lock(guild.id):
            channel_id = await db.get_setting(guild.id, BOARD_CHANNEL_KEY)
            if channel_id is None:
                return False
            channel = guild.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel):
                log.warning("Staff board channel %s of guild %s is gone - turning the board off", channel_id, guild.id)
                await db.set_setting(guild.id, BOARD_CHANNEL_KEY, None)
                await db.set_setting(guild.id, BOARD_MESSAGE_KEY, None)
                self._last_rendered.pop(guild.id, None)
                return False
            perms = channel.permissions_for(guild.me)
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                log.warning("Can't update the staff board in #%s (guild %s): missing View Channel / Send Messages / Embed Links", channel.name, guild.id)
                return False

            if not guild.chunked:
                await guild.chunk()
            tier_roles = self.bot.settings.tier_roles
            embed = staff_embed(guild, build_lineup(guild.members, tier_roles), tier_roles)
            total_text = embed.footer.text or ""
            embed.set_footer(text=f"{total_text} · updates automatically")

            signature = (embed.description, embed.footer.text)
            message_id = await db.get_setting(guild.id, BOARD_MESSAGE_KEY)
            if not force and message_id is not None and self._last_rendered.get(guild.id) == signature:
                return True
            embed.timestamp = discord.utils.utcnow()  # shows when the line-up last changed

            try:
                if message_id is not None:
                    try:
                        await channel.get_partial_message(message_id).edit(embed=embed)
                        self._last_rendered[guild.id] = signature
                        return True
                    except discord.NotFound:
                        pass  # somebody deleted the board - post a fresh one below
                message = await channel.send(embed=embed)
            except discord.HTTPException:
                log.warning("Could not update the staff board in guild %s", guild.id, exc_info=True)
                return False
            await db.set_setting(guild.id, BOARD_MESSAGE_KEY, message.id)
            self._last_rendered[guild.id] = signature
            return True

    @tasks.loop(minutes=BOARD_SAFETY_REFRESH_MINUTES)
    async def _safety_refresh(self) -> None:
        for guild in self.bot.guilds:
            try:
                await self.refresh_board(guild)
            except Exception:
                log.exception("Staff board safety refresh failed for guild %s", guild.id)

    @_safety_refresh.before_loop
    async def _before_safety_refresh(self) -> None:
        await self.bot.wait_until_ready()  # the first run right after startup also fixes an outdated board

    # ── events that change the line-up ───────────────────────────────
    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        tier_ids = self._tier_role_ids()
        before_tiers = {r.id for r in before.roles} & tier_ids
        after_tiers = {r.id for r in after.roles} & tier_ids
        renamed = before.display_name != after.display_name  # the list is sorted by name
        if before_tiers != after_tiers or (renamed and after_tiers):
            self.schedule_refresh(after.guild.id)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        if {r.id for r in member.roles} & self._tier_role_ids():
            self.schedule_refresh(member.guild.id)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        if role.id in self._tier_role_ids():
            self.schedule_refresh(role.guild.id)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        await self._board_message_deleted(payload.guild_id, {payload.message_id})

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        await self._board_message_deleted(payload.guild_id, set(payload.message_ids))  # e.g. /purge in that channel

    async def _board_message_deleted(self, guild_id: int | None, message_ids: set[int]) -> None:
        if guild_id is None:
            return
        board_id = await self.bot.db.get_setting(guild_id, BOARD_MESSAGE_KEY)
        if board_id is not None and board_id in message_ids:
            await self.bot.db.set_setting(guild_id, BOARD_MESSAGE_KEY, None)
            self._last_rendered.pop(guild_id, None)
            self.schedule_refresh(guild_id, delay=1.0)


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(StaffCog(bot))
