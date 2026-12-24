"""/ticket - panel, list, stats, force-close and the configuration commands.

The buttons themselves live in core/ticket_ui.py and are registered here so they keep
working after a restart.
"""
from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from config import TICKET_DELETE_AFTER_SECONDS
from core.checks import ensure_channel_permissions, require_permission
from core.errors import ModerationError
from core.ticket_ui import ClaimButton, CloseButton, DeleteButton, OpenButton, ReopenButton, close_ticket, panel_view
from core.tickets import SETTING_CATEGORY, SETTING_LOG, TICKET_TYPES, type_setting
from utils import embeds
from utils.duration import format_duration
from utils.pagination import Paginator, chunk
from utils.responses import respond

if TYPE_CHECKING:
    from bot import ModBot

log = logging.getLogger(__name__)

PER_PAGE = 10
DEFAULT_PANEL_TITLE = "Contact the team"
DEFAULT_PANEL_TEXT = "Choose what you need below. A private channel is created for you and the team."
STATUS_CHOICES = [
    app_commands.Choice(name="Open", value="open"),
    app_commands.Choice(name="Closed", value="closed"),
    app_commands.Choice(name="All", value="all"),
]


class TicketCog(commands.GroupCog, name="ticket", description="Tickets"):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot
        super().__init__()

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(OpenButton, ClaimButton, CloseButton, DeleteButton, ReopenButton)
        self.delete_old_tickets.start()

    async def cog_unload(self) -> None:
        self.delete_old_tickets.cancel()
        self.bot.remove_dynamic_items(OpenButton, ClaimButton, CloseButton, DeleteButton, ReopenButton)

    # ── auto delete ──────────────────────────────────────────────────
    @tasks.loop(hours=1)
    async def delete_old_tickets(self) -> None:
        cutoff = int(time.time()) - TICKET_DELETE_AFTER_SECONDS
        for guild in self.bot.guilds:
            try:
                for ticket in await self.bot.tickets.closed_with_channel(guild.id):
                    channel = guild.get_channel(ticket.channel_id)
                    if channel is not None:
                        if ticket.closed_at is None or ticket.closed_at > cutoff:
                            continue
                        try:
                            await channel.delete(reason=f"Ticket {ticket.code} was closed 7 days ago")
                        except discord.HTTPException:
                            log.warning("Could not auto-delete ticket %s", ticket.code, exc_info=True)
                            continue
                    await self.bot.tickets.release_channel(ticket.id)
            except Exception:
                log.exception("Auto-deleting closed tickets failed")

    @delete_old_tickets.before_loop
    async def _before_delete_old_tickets(self) -> None:
        await self.bot.wait_until_ready()

    # ── panel ────────────────────────────────────────────────────────
    @app_commands.command(name="panel", description="Post the ticket panel with the buttons members use to open tickets")
    @app_commands.describe(channel="Where to post it (default: this channel)", title="Panel title", description="Panel text")
    @app_commands.guild_only()
    @require_permission("ticket.config")
    async def panel(
        self,
        interaction: discord.Interaction,
        channel: Optional[discord.TextChannel] = None,
        title: Optional[app_commands.Range[str, 1, 100]] = None,
        description: Optional[app_commands.Range[str, 1, 1000]] = None,
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            raise ModerationError("Pick a text channel for the panel.")
        ensure_channel_permissions(target, guild, "view_channel", "send_messages", "embed_links")
        embed = embeds.ticket_panel_embed(title or DEFAULT_PANEL_TITLE, description or DEFAULT_PANEL_TEXT, list(TICKET_TYPES.values()))
        message = await target.send(embed=embed, view=panel_view())
        await self.bot.modlog.log_bot(
            guild, actor=interaction.user, title="Ticket panel posted",
            fields=[("Channel", target.mention, True), ("Message", f"[Jump]({message.jump_url})", True)],
        )
        await respond(interaction, embed=embeds.success_embed(f"The panel was posted in {target.mention}: [jump to it]({message.jump_url})."))

    # ── list / stats ─────────────────────────────────────────────────
    @app_commands.command(name="list", description="Show tickets")
    @app_commands.describe(status="Which tickets to show (default: open)", user="Only tickets opened by this member")
    @app_commands.choices(status=STATUS_CHOICES)
    @app_commands.guild_only()
    @require_permission("ticket")
    async def list(
        self,
        interaction: discord.Interaction,
        status: Optional[app_commands.Choice[str]] = None,
        user: Optional[discord.User] = None,
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        wanted = status.value if status else "open"
        tickets = await self.bot.tickets.list(guild.id, status=None if wanted == "all" else wanted, user_id=user.id if user else None)
        if not tickets:
            await respond(interaction, embed=embeds.info_embed("No tickets found."))
            return
        lines = []
        for t in tickets:
            if t.status == "open":
                where = f"<#{t.channel_id}>" if t.channel_id else "no channel"
                claim = f"claimed by {embeds.mention(t.claimed_by)}" if t.claimed_by else "unclaimed"
                lines.append(f"**{t.code}** · {t.label} · {embeds.mention(t.user_id)} · {where} · {claim}")
            else:
                lines.append(f"**{t.code}** · {t.label} · {embeds.mention(t.user_id)} · closed {embeds.ts(t.closed_at or t.created_at, 'R')}")
        title = {"open": "Open tickets", "closed": "Closed tickets", "all": "All tickets"}[wanted]
        parts = chunk(lines, PER_PAGE)
        pages = []
        for i, part in enumerate(parts, start=1):
            embed = embeds.info_embed("\n".join(part), title=title)
            embed.set_footer(text=f"Page {i}/{len(parts)} · {len(tickets)} ticket{'s' if len(tickets) != 1 else ''}")
            pages.append(embed)
        await Paginator(pages, interaction.user.id).start(interaction)

    @app_commands.command(name="stats", description="Ticket statistics")
    @app_commands.guild_only()
    @require_permission("ticket")
    async def stats(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        assert guild is not None
        s = await self.bot.tickets.stats(guild.id)
        embed = embeds.info_embed(title="Ticket statistics")
        embed.add_field(name="Open", value=str(s["open"]), inline=True)
        embed.add_field(name="Closed", value=str(s["closed"]), inline=True)
        embed.add_field(name="Opened in the last 7 days", value=str(s["week"]), inline=True)
        embed.add_field(name="Average time to close", value=format_duration(s["avg_seconds"]) if s["avg_seconds"] is not None else "No closed tickets yet", inline=False)
        if s["by_type"]:
            embed.add_field(
                name="By type",
                value="\n".join(f"{TICKET_TYPES[k].label if k in TICKET_TYPES else k.title()}: {n}" for k, n in s["by_type"].items()),
                inline=True,
            )
        if s["claimers"]:
            embed.add_field(name="Most tickets claimed", value="\n".join(f"{embeds.mention(uid)}: {n}" for uid, n in s["claimers"]), inline=True)
        await respond(interaction, embed=embed)

    # ── force close ──────────────────────────────────────────────────
    @app_commands.command(name="forceclose", description="Close a ticket without the owner's consent (run it inside the ticket, or give the number)")
    @app_commands.describe(reason="Saved in the transcript", number="Ticket number (default: the ticket you are in)")
    @app_commands.guild_only()
    @require_permission("ticket")
    async def forceclose(
        self,
        interaction: discord.Interaction,
        reason: Optional[app_commands.Range[str, 1, 500]] = None,
        number: Optional[app_commands.Range[int, 1, 1_000_000]] = None,
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        if number is not None:
            ticket = await self.bot.tickets.by_number(guild.id, number)
        else:
            ticket = await self.bot.tickets.by_channel(interaction.channel_id) if interaction.channel_id else None
            if ticket is None:
                raise ModerationError("This isn't a ticket channel. Run the command inside a ticket or give the ticket number.")
        if ticket is None or ticket.guild_id != guild.id:
            raise ModerationError("I couldn't find that ticket.")
        if ticket.status != "open":
            raise ModerationError(f"Ticket {ticket.code} is already closed.")
        await respond(interaction, embed=embeds.success_embed(f"Closing ticket {ticket.code}. The channel will be locked.", title="Ticket closing"))
        await close_ticket(self.bot, guild, ticket, interaction.user, reason or "Force-closed by staff")

    # ── configuration ────────────────────────────────────────────────
    @app_commands.command(name="log", description="Set the channel for ticket events and transcripts (omit to turn off)")
    @app_commands.describe(channel="Staff channel for the ticket log")
    @app_commands.guild_only()
    @require_permission("ticket.config")
    async def log_channel(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None) -> None:
        guild = interaction.guild
        assert guild is not None
        if channel is not None:
            perms = channel.permissions_for(guild.me)
            missing = [n for n in ("view_channel", "send_messages", "embed_links", "attach_files") if not getattr(perms, n)]
            if missing:
                raise ModerationError(f"In {channel.mention} I still need: " + ", ".join(f"`{m.replace('_', ' ').title()}`" for m in missing) + ".")
        await self.bot.db.set_setting(guild.id, SETTING_LOG, channel.id if channel else None)
        await self.bot.modlog.log_bot(
            guild, actor=interaction.user, title="Ticket log " + ("set" if channel else "turned off"),
            fields=[("Channel", channel.mention if channel else "Disabled", True)],
        )
        await respond(interaction, embed=embeds.success_embed(f"Ticket events and transcripts go to {channel.mention}." if channel else "The ticket log is off."))

    @app_commands.command(name="category", description="Set the default category for ticket channels (omit to clear)")
    @app_commands.describe(category="Category that new ticket channels are created in")
    @app_commands.guild_only()
    @require_permission("ticket.config")
    async def category(self, interaction: discord.Interaction, category: Optional[discord.CategoryChannel] = None) -> None:
        guild = interaction.guild
        assert guild is not None
        if category is not None and not category.permissions_for(guild.me).manage_channels:
            raise ModerationError(f"I need **Manage Channels** in the category **{category.name}**.")
        await self.bot.db.set_setting(guild.id, SETTING_CATEGORY, category.id if category else None)
        await self.bot.modlog.log_bot(
            guild, actor=interaction.user, title="Default ticket category " + ("set" if category else "cleared"),
            fields=[("Category", category.name if category else "None", True)],
        )
        await respond(interaction, embed=embeds.success_embed(f"New tickets are created in **{category.name}**." if category else "Tickets are created at the top of the channel list unless a type has its own category."))

    async def _configure(
        self, interaction: discord.Interaction, kind: str,
        role: Optional[discord.Role], category: Optional[discord.CategoryChannel], reset: bool,
    ) -> None:
        guild = interaction.guild
        assert guild is not None
        known = TICKET_TYPES[kind]
        changes: list[str] = []
        if reset:
            await self.bot.db.set_setting(guild.id, type_setting(kind, "role"), None)
            await self.bot.db.set_setting(guild.id, type_setting(kind, "category"), None)
            changes.append("role and category cleared")
        if role is not None:
            if role.is_default():
                raise ModerationError("Pick a real staff role, not @everyone.")
            await self.bot.db.set_setting(guild.id, type_setting(kind, "role"), role.id)
            changes.append(f"role set to {role.mention}")
        if category is not None:
            if not category.permissions_for(guild.me).manage_channels:
                raise ModerationError(f"I need **Manage Channels** in the category **{category.name}**.")
            await self.bot.db.set_setting(guild.id, type_setting(kind, "category"), category.id)
            changes.append(f"category set to **{category.name}**")
        if changes:
            await self.bot.modlog.log_bot(
                guild, actor=interaction.user, title=f"{known.label} tickets configured",
                description="; ".join(changes),
            )
        role_id = await self.bot.db.get_setting(guild.id, type_setting(kind, "role"))
        category_id = await self.bot.db.get_setting(guild.id, type_setting(kind, "category"))
        default_id = await self.bot.db.get_setting(guild.id, SETTING_CATEGORY)
        shown = guild.get_channel(category_id) if category_id else None
        fallback = guild.get_channel(default_id) if default_id else None
        embed = embeds.success_embed("; ".join(changes).capitalize() + "." if changes else "Current settings (pass a role and/or category to change them).", title=f"{known.label} tickets")
        embed.add_field(name="Staff role", value=f"<@&{role_id}>" if role_id else "Not set", inline=True)
        embed.add_field(
            name="Category",
            value=shown.name if shown else (f"{fallback.name} (default)" if fallback else "Not set"),
            inline=True,
        )
        await respond(interaction, embed=embed)

    @app_commands.command(name="discord", description="Configure Discord Support tickets: staff role and category")
    @app_commands.describe(role="Role that handles Discord Support tickets", category="Category for Discord Support ticket channels", reset="Clear this type's role and category")
    @app_commands.guild_only()
    @require_permission("ticket.config")
    async def discord_support(
        self, interaction: discord.Interaction, role: Optional[discord.Role] = None,
        category: Optional[discord.CategoryChannel] = None, reset: bool = False,
    ) -> None:
        await self._configure(interaction, "support", role, category, reset)

    @app_commands.command(name="ingame", description="Configure Ingame Support tickets: staff role and category")
    @app_commands.describe(role="Role that handles Ingame Support tickets", category="Category for Ingame Support ticket channels", reset="Clear this type's role and category")
    @app_commands.guild_only()
    @require_permission("ticket.config")
    async def ingame_support(
        self, interaction: discord.Interaction, role: Optional[discord.Role] = None,
        category: Optional[discord.CategoryChannel] = None, reset: bool = False,
    ) -> None:
        await self._configure(interaction, "report", role, category, reset)

    @app_commands.command(name="staffreport", description="Configure Report a Staff tickets: staff role and category")
    @app_commands.describe(role="Role that handles staff reports", category="Category for staff report ticket channels", reset="Clear this type's role and category")
    @app_commands.guild_only()
    @require_permission("ticket.config")
    async def staff_report(
        self, interaction: discord.Interaction, role: Optional[discord.Role] = None,
        category: Optional[discord.CategoryChannel] = None, reset: bool = False,
    ) -> None:
        await self._configure(interaction, "partner", role, category, reset)

    # ── housekeeping ─────────────────────────────────────────────────
    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        """A ticket channel deleted by hand must not stay 'open' (it would count against the member's limit)."""
        try:
            ticket = await self.bot.tickets.by_channel(channel.id)
            if ticket is None:
                return
            if ticket.status != "open":
                await self.bot.tickets.release_channel(ticket.id)
                return
            if not await self.bot.tickets.close(ticket.id, self.bot.user.id, "Channel was deleted"):  # type: ignore[union-attr]
                return
            await self.bot.tickets.release_channel(ticket.id)
            log_id = await self.bot.db.get_setting(channel.guild.id, SETTING_LOG)
            if log_id:
                await self.bot.modlog.send(
                    channel.guild,
                    embeds.event_embed(
                        f"Ticket {ticket.code} channel deleted", color=embeds.COLORS["config"],
                        description="The channel was deleted without closing the ticket, so no transcript was saved.",
                        fields=[("Type", ticket.label, True), ("Opened by", embeds.mention(ticket.user_id), True)],
                    ),
                    channel_id=log_id,
                )
        except Exception:
            log.exception("Error while handling a deleted ticket channel")


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(TicketCog(bot))
