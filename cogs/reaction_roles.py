"""/reaction-role - build, post, edit and remove button role panels."""
from __future__ import annotations

from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands

from core.checks import ensure_channel_permissions, require_permission
from core.errors import ModerationError
from core.reaction_role_ui import Builder, RoleToggle
from core.reaction_roles import Panel, ReactionRoleStore, StoredPanel, parse_message_id
from utils import embeds
from utils.pagination import Paginator, chunk
from utils.responses import respond

if TYPE_CHECKING:
    from bot import ModBot


class ReactionRoleCog(commands.GroupCog, name="reaction-role", description="Button role panels"):
    def __init__(self, bot: "ModBot") -> None:
        self.bot = bot
        self.store = ReactionRoleStore(bot.db)
        super().__init__()

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(RoleToggle)  # keeps posted buttons working after a restart

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(RoleToggle)

    async def _open(self, interaction: discord.Interaction, builder: Builder) -> None:
        builder.origin = interaction
        await interaction.edit_original_response(content=builder.content(), embed=builder.panel.embed(), view=builder)

    async def _find(self, interaction: discord.Interaction, text: str) -> StoredPanel:
        stored = await self.store.get(interaction.guild_id or 0, parse_message_id(text))
        if stored is None:
            raise ModerationError("I have no reaction-role panel for that message.")
        return stored

    async def panel_choices(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        if interaction.guild is None or not await self.bot.permissions.has_permission(interaction.user, "reactionroles"):
            return []
        choices = []
        for stored in await self.store.list(interaction.guild.id):
            channel = interaction.guild.get_channel_or_thread(stored.channel_id)
            name = f"{stored.panel.title or 'untitled'} (#{getattr(channel, 'name', 'unknown')})"
            if current.lower() in name.lower() or current in str(stored.message_id):
                choices.append(app_commands.Choice(name=embeds.truncate(name, 100), value=str(stored.message_id)))
        return choices[:25]

    @app_commands.command(name="create", description="Build up to 3 role embeds with buttons, preview them and post")
    @app_commands.describe(channel="Where to post (default: this channel)")
    @app_commands.guild_only()
    @require_permission("reactionroles")
    async def create(self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None) -> None:
        guild = interaction.guild
        assert guild is not None
        target = channel or interaction.channel
        if not isinstance(target, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
            raise ModerationError("Panels can't be posted here. Choose a text channel.")
        send = "send_messages_in_threads" if isinstance(target, discord.Thread) else "send_messages"
        ensure_channel_permissions(target, guild, "view_channel", send, "embed_links")
        await self._open(interaction, Builder(self.bot, interaction.user.id, target, [Panel()]))

    @app_commands.command(name="edit", description="Change the text, roles or buttons of a posted panel")
    @app_commands.describe(panel="Pick from the list, or paste the message link")
    @app_commands.autocomplete(panel=panel_choices)
    @app_commands.guild_only()
    @require_permission("reactionroles")
    async def edit(self, interaction: discord.Interaction, panel: str) -> None:
        guild = interaction.guild
        assert guild is not None
        stored = await self._find(interaction, panel)
        channel = guild.get_channel_or_thread(stored.channel_id)
        if channel is None:
            raise ModerationError("I can't see that panel's channel any more (or the thread is archived).")
        builder = Builder(self.bot, interaction.user.id, channel, [stored.panel], (stored.channel_id, stored.message_id))  # type: ignore[arg-type]
        await self._open(interaction, builder)

    @app_commands.command(name="delete", description="Delete a panel (members keep the roles they already have)")
    @app_commands.describe(panel="Pick from the list, or paste the message link")
    @app_commands.autocomplete(panel=panel_choices)
    @app_commands.guild_only()
    @require_permission("reactionroles")
    async def delete(self, interaction: discord.Interaction, panel: str) -> None:
        guild = interaction.guild
        assert guild is not None
        stored = await self._find(interaction, panel)
        channel = guild.get_channel_or_thread(stored.channel_id)
        if channel is not None:
            try:
                await channel.get_partial_message(stored.message_id).delete()  # type: ignore[union-attr]
            except discord.NotFound:
                pass
        await self.store.delete(stored.message_id)
        await self.bot.modlog.log_bot(
            guild, actor=interaction.user, title="Reaction-role panel deleted",
            fields=[("Panel", stored.panel.title or "untitled", True), ("Channel", f"<#{stored.channel_id}>", True)],
        )
        await respond(interaction, embed=embeds.success_embed("Panel deleted."))

    @app_commands.command(name="list", description="Show every reaction-role panel in this server")
    @app_commands.guild_only()
    @require_permission("reactionroles")
    async def list_panels(self, interaction: discord.Interaction) -> None:
        panels = await self.store.list(interaction.guild_id or 0)
        if not panels:
            await respond(interaction, embed=embeds.info_embed("No panels yet. Make one with `/reaction-role create`."))
            return
        lines = [
            f"[{discord.utils.escape_markdown(embeds.truncate(s.panel.title or 'untitled', 60))}]({s.jump_url}) in <#{s.channel_id}>: "
            f"{len(s.panel.buttons)} role(s), {s.panel.mode}"
            for s in panels
        ]
        parts = chunk(lines, 10)
        pages = []
        for i, part in enumerate(parts, start=1):
            embed = embeds.info_embed("\n".join(part), title="Reaction-role panels")
            embed.set_footer(text=f"Page {i}/{len(parts)}")
            pages.append(embed)
        await Paginator(pages, interaction.user.id).start(interaction)

    # Forget panels whose message or channel is gone.
    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        await self.store.delete(payload.message_id)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        for message_id in payload.message_ids:
            await self.store.delete(message_id)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        await self.store.delete_channel(channel.id)


async def setup(bot: "ModBot") -> None:
    await bot.add_cog(ReactionRoleCog(bot))
