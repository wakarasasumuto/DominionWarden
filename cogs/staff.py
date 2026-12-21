"""/staff - the staff line-up, grouped by tier.

Members are found through the tier roles from ``.env`` (ROLE_DEVELOPER, ROLE_HEAD_ADMIN,
ROLE_ADMINISTRATOR,
ROLE_SENIOR_MODERATOR, ROLE_MODERATOR, ROLE_TRIAL_MODERATOR). Somebody with several tier roles
is listed once, under their highest tier.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Iterable, Mapping

import discord
from discord import app_commands
from discord.ext import commands

from config import TIER_LABELS, TIER_ORDER
from utils import embeds
from utils.responses import respond

if TYPE_CHECKING:
    from bot import ModBot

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


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(StaffCog(bot))
