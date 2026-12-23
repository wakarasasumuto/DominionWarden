"""/config - punishment log channel and role-permission management."""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands

from config import PERMISSION_KEYS, TIER_LABELS, TIER_ORDER, TIER_PERMISSIONS
from core.appeals import APPEAL_CHANNEL_KEY
from core.checks import require_permission
from core.errors import ModerationError
from utils import embeds
from utils.pagination import Paginator, chunk
from utils.responses import respond

if TYPE_CHECKING:
    from bot import ModBot

PERMISSION_CHOICES = [app_commands.Choice(name=key, value=key) for key in PERMISSION_KEYS]


def _roles(ids: set[int] | frozenset[int]) -> str:
    return " ".join(f"<@&{i}>" for i in sorted(ids)) or "—"


class ConfigCog(commands.GroupCog, name="config", description="Configure the moderation bot"):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot
        super().__init__()

    # ── /config punishmentlog ────────────────────────────────────────
    @app_commands.command(name="punishmentlog", description="Set the punishment log channel (omit to reset to the .env default)")
    @app_commands.describe(channel="Channel that receives punishment logs")
    @app_commands.guild_only()
    @require_permission("config")
    async def punishmentlog(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None) -> None:
        guild = interaction.guild
        moderator = interaction.user
        assert guild is not None
        if channel is not None:
            perms = channel.permissions_for(guild.me)
            if not (perms.view_channel and perms.send_messages and perms.embed_links):
                raise ModerationError(f"I need **View Channel**, **Send Messages** and **Embed Links** in {channel.mention}.")
        await self.bot.db.set_log_channel(guild.id, channel.id if channel else None)
        where = channel.mention if channel else "the default from `.env`" + (
            f" (<#{self.bot.settings.log_channel_id}>)" if self.bot.settings.log_channel_id else " (none set)"
        )
        fields = [("Changed by", embeds.user_line(moderator.id, moderator.name), True), ("New channel", where, True)]
        posted = await self.bot.modlog.log_event(guild, actor=moderator, title="Punishment log channel set", fields=fields)
        await self.bot.modlog.log_bot(guild, actor=moderator, title="Punishment log channel changed", fields=fields)
        note = "" if posted else "\nI couldn't post a test message there - check the channel and my permissions."
        await respond(interaction, embed=embeds.success_embed(f"Punishment logs now go to {where}.{note}"))

    # ── /config grant | revoke ───────────────────────────────────────
    @app_commands.command(name="grant", description="Allow a role to use a command / action")
    @app_commands.describe(permission="Command or action", role="Role to grant it to")
    @app_commands.choices(permission=PERMISSION_CHOICES)
    @app_commands.guild_only()
    @require_permission("config")
    async def grant(self, interaction: discord.Interaction, permission: app_commands.Choice[str], role: discord.Role) -> None:
        await self._change_grant(interaction, permission.value, role, grant=True)

    @app_commands.command(name="revoke", description="Remove a role grant created with /config grant")
    @app_commands.describe(permission="Command or action", role="Role to revoke it from")
    @app_commands.choices(permission=PERMISSION_CHOICES)
    @app_commands.guild_only()
    @require_permission("config")
    async def revoke(self, interaction: discord.Interaction, permission: app_commands.Choice[str], role: discord.Role) -> None:
        await self._change_grant(interaction, permission.value, role, grant=False)

    async def _change_grant(self, interaction: discord.Interaction, key: str, role: discord.Role, *, grant: bool) -> None:
        guild = interaction.guild
        moderator = interaction.user
        assert guild is not None and isinstance(moderator, discord.Member)
        if role.is_default():
            raise ModerationError("You can't grant permissions to @everyone.")
        if key == "config" and not self.bot.permissions.is_superuser(moderator):
            raise ModerationError("Only the bot owner or the server owner can change who may use `/config`.")
        if grant:
            changed = await self.bot.permissions.grant(guild.id, key, role.id)
            if not changed:
                raise ModerationError(f"{role.mention} already has `{key}`.")
        else:
            changed = await self.bot.permissions.revoke(guild.id, key, role.id)
            if not changed:
                raise ModerationError(f"{role.mention} has no extra grant for `{key}` (tier permissions from the config file can't be revoked here).")
        verb = "granted" if grant else "revoked"
        await self.bot.modlog.log_bot(
            guild,
            actor=moderator,
            title=f"Permission {verb}",
            fields=[
                ("Changed by", embeds.user_line(moderator.id, moderator.name), True),
                ("Permission", f"`{key}`", True),
                ("Role", f"{role.mention} (`{role.id}`)", True),
            ],
        )
        await respond(interaction, embed=embeds.success_embed(f"`{key}` {verb} {'to' if grant else 'from'} {role.mention}."))

    # ── /config permissions ──────────────────────────────────────────
    @app_commands.command(name="permissions", description="Show which roles may use which command")
    @app_commands.guild_only()
    @require_permission("config")
    async def permissions(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        assert guild is not None
        grants = await self.bot.permissions.grants(guild.id)
        lines = []
        for key in PERMISSION_KEYS:
            tier = self.bot.permissions.tier_role_ids(key)
            extra = grants.get(key, set())
            text = f"**`{key}`** - {_roles(tier | extra)}"
            if extra:
                text += f"  *(granted: {_roles(extra)})*"
            lines.append(text)
        pages = []
        parts = chunk(lines, 8)
        for i, part in enumerate(parts, start=1):
            embed = embeds.info_embed("\n".join(part), title="Command permissions")
            embed.set_footer(text=f"Page {i}/{len(parts)} • the bot owner and server owner always have access")
            pages.append(embed)
        await Paginator(pages, interaction.user.id).start(interaction)

    # ── /config view ─────────────────────────────────────────────────
    @app_commands.command(name="view", description="Show the bot's current configuration")
    @app_commands.guild_only()
    @require_permission("config")
    async def view(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        assert guild is not None
        s = self.bot.settings
        channel_id = await self.bot.modlog.channel_id_for(guild.id)
        channel = await self.bot.modlog.resolve_channel(guild) if channel_id else None
        embed = embeds.info_embed(title="Moderation bot configuration")
        embed.add_field(
            name="Punishment log",
            value=(f"<#{channel_id}>" if channel else (f"<#{channel_id}> (unavailable)" if channel_id else "Not configured")),
            inline=False,
        )
        appeals_id = await self.bot.db.get_setting(guild.id, APPEAL_CHANNEL_KEY)
        embed.add_field(name="Appeals channel", value=f"<#{appeals_id}>" if appeals_id else "Not configured", inline=False)
        ticket_log = await self.bot.db.get_setting(guild.id, "ticket.log")
        embed.add_field(name="Ticket log", value=f"<#{ticket_log}>" if ticket_log else "Not configured", inline=False)
        embed.add_field(name="Bot owner", value=f"<@{s.owner_id}>" if s.owner_id else "Not set", inline=True)
        embed.add_field(name="Server owner bypass", value="On" if s.guild_owner_bypass else "Off", inline=True)
        for tier in TIER_ORDER:
            embed.add_field(
                name=TIER_LABELS[tier],
                value=f"{_roles(s.tier_roles.get(tier, frozenset()))}\n`{len(TIER_PERMISSIONS[tier])}` permissions",
                inline=True,
            )
        me = guild.me
        embed.add_field(
            name="My permissions",
            value="\n".join(
                f"{p.replace('_', ' ').title()}: {'yes' if getattr(me.guild_permissions, p) else 'MISSING'}"
                for p in ("ban_members", "kick_members", "moderate_members", "manage_messages", "manage_channels", "manage_roles")
            ),
            inline=False,
        )
        await respond(interaction, embed=embed)


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(ConfigCog(bot))
