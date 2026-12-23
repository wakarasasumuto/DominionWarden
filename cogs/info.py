"""/userinfo and /modstats"""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands

from config import TIER_LABELS
from core import stats
from core.checks import require_permission, resolve_member
from utils import embeds
from utils.pagination import Paginator, chunk
from utils.responses import respond

if TYPE_CHECKING:
    from bot import ModBot

PER_PAGE = 10


class InfoCog(commands.Cog):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot

    @app_commands.command(name="userinfo", description="Show details about a user")
    @app_commands.describe(user="Who to look up (default: you)")
    @app_commands.guild_only()
    @require_permission("modlogs")
    async def userinfo(self, interaction: discord.Interaction, user: Optional[discord.User] = None) -> None:
        guild = interaction.guild
        assert guild is not None
        target = user or interaction.user
        member = await resolve_member(guild, target)
        shown = member or target

        embed = embeds.info_embed(embeds.user_line(shown.id, shown.name), title=f"User info: {shown.display_name}")
        embed.set_thumbnail(url=shown.display_avatar.url)
        embed.add_field(name="Account created", value=_when(shown.created_at), inline=True)
        embed.add_field(name="Joined server", value=_when(member.joined_at) if member else "Not in this server", inline=True)
        embed.add_field(name="Type", value="Bot" if shown.bot else "Human", inline=True)

        if member is not None:
            tier = self.bot.permissions.highest_tier(member)
            embed.add_field(name="Staff rank", value=TIER_LABELS[tier] if tier else "None", inline=True)
            timeout = _when(member.timed_out_until) if member.is_timed_out() else "No"
            embed.add_field(name="Timed out until", value=timeout, inline=True)
            embed.add_field(name="Boosting since", value=_when(member.premium_since) if member.premium_since else "No", inline=True)
            roles = [r.mention for r in reversed(member.roles) if not r.is_default()]
            text = " ".join(roles[:20]) + (f" … and {len(roles) - 20} more" if len(roles) > 20 else "")
            embed.add_field(name=f"Roles ({len(roles)})", value=text or "None", inline=False)

        cases = await self.bot.cases.for_target(guild.id, shown.id)
        counts: dict[str, int] = {}
        for case in cases:
            counts[case.action] = counts.get(case.action, 0) + 1
        warnings = await self.bot.cases.count_active_warnings(guild.id, shown.id)
        summary = " · ".join(f"{embeds.label_action(a)}: {n}" for a, n in counts.items())
        embed.add_field(name="History", value=f"Active warnings: **{warnings}**\n{summary or 'No cases'}", inline=False)
        if cases:
            recent = "\n".join(
                f"`#{c.case_id}` {embeds.label_action(c.action)} <t:{c.created_at}:R>: {embeds.truncate(c.reason, 60)}"
                for c in cases[:3]
            )
            embed.add_field(name="Recent cases", value=embeds.truncate(recent, 1024), inline=False)
        await respond(interaction, embed=embed)

    @app_commands.command(name="modstats", description="Staff activity: a leaderboard, or one staff member")
    @app_commands.describe(user="Show one person's stats", sort="Leaderboard order (default: lifetime)")
    @app_commands.choices(sort=[
        app_commands.Choice(name="Lifetime", value="total"),
        app_commands.Choice(name="Last 7 days", value="week"),
    ])
    @app_commands.guild_only()
    @require_permission("modlogs")
    async def modstats(self, interaction: discord.Interaction, user: Optional[discord.User] = None, sort: str = "total") -> None:
        guild = interaction.guild
        assert guild is not None
        bot_id = self.bot.user.id if self.bot.user else 0
        everyone = await stats.collect(self.bot.db, guild.id, exclude=frozenset({bot_id}))

        if user is not None:
            await respond(interaction, embed=_person_embed(user, everyone.get(user.id) or stats.StaffStats(user.id)))
            return

        other = "week" if sort == "total" else "total"
        ranked = sorted(everyone.values(), key=lambda s: (getattr(s, sort), getattr(s, other)), reverse=True)
        ranked = [s for s in ranked if getattr(s, sort)]
        if not ranked:
            await respond(interaction, embed=embeds.info_embed("No staff actions yet.", title="Staff leaderboard"))
            return
        lines = [f"**{i}.** <@{s.user_id}>: **{s.total}** lifetime · **{s.week}** this week" for i, s in enumerate(ranked, 1)]
        title = "Staff leaderboard (" + ("lifetime" if sort == "total" else "last 7 days") + ")"
        pages = [embeds.info_embed("\n".join(part), title=title) for part in chunk(lines, PER_PAGE)]
        await Paginator(pages, interaction.user.id).start(interaction)


def _when(moment) -> str:
    return f"<t:{int(moment.timestamp())}:D> (<t:{int(moment.timestamp())}:R>)" if moment else "Unknown"


def _person_embed(user: discord.abc.User, s: stats.StaffStats) -> discord.Embed:
    embed = embeds.info_embed(
        f"{embeds.user_line(user.id, user.name)}\n**{s.total}** lifetime · **{s.week}** in the last 7 days",
        title="Staff stats",
    )
    embed.set_thumbnail(url=user.display_avatar.url)
    for area in stats.AREAS:
        actions = s.areas.get(area)
        if actions:
            lines = [f"{a.replace('_', ' ').capitalize()}: **{t}** ({w} this week)" for a, (t, w) in actions.items()]
            embed.add_field(name=area, value=embeds.truncate("\n".join(lines), 1024), inline=False)
    return embed


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(InfoCog(bot))
