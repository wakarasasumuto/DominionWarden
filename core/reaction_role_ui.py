"""The reaction-role builder (private to its author) and the persistent buttons on posted panels."""
from __future__ import annotations

import asyncio
import logging
import re
import weakref
from typing import TYPE_CHECKING, Callable, cast

import discord

from core.errors import ModerationError
from core.reaction_roles import (
    MAX_BUTTONS, MAX_PANELS, MODES, STYLES, Panel, ReactionRoleStore, RoleButton, check_assignable,
    parse_color, parse_emoji, parse_style, parse_url, staff_role_ids, unsafe_reason,
)
from utils import embeds
from utils.responses import respond
from utils.views import OwnedView

if TYPE_CHECKING:
    from bot import ModBot

log = logging.getLogger(__name__)

_member_locks: "weakref.WeakValueDictionary[tuple[int, int], asyncio.Lock]" = weakref.WeakValueDictionary()


async def _report(interaction: discord.Interaction, error: Exception) -> None:
    if isinstance(error, ModerationError):
        await respond(interaction, embed=embeds.error_embed(error.message))
        return
    log.error("Unhandled error in a reaction-role component", exc_info=error)
    await respond(interaction, embed=embeds.error_embed("Something went wrong. Please try again in a moment."))


# ── buttons on the posted panel ──────────────────────────────────────
class RoleToggle(discord.ui.DynamicItem[discord.ui.Button], template=r"rr:role:(?P<role>[0-9]+)"):
    def __init__(self, button: RoleButton) -> None:
        super().__init__(discord.ui.Button(
            label=button.label or None, emoji=button.emoji or None,
            style=STYLES.get(button.style, discord.ButtonStyle.secondary), custom_id=f"rr:role:{button.role_id}",
        ))
        self.role_id = button.role_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str], /) -> "RoleToggle":
        return cls(RoleButton(int(match["role"]), item.label or "role"))

    async def callback(self, interaction: discord.Interaction) -> None:
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
            key = (interaction.guild_id or 0, interaction.user.id)
            lock = _member_locks.get(key)
            if lock is None:
                lock = _member_locks[key] = asyncio.Lock()
            async with lock:  # fast double clicks are handled one after another
                text = await toggle_role(cast("ModBot", interaction.client), interaction, self.role_id)
            await respond(interaction, embed=embeds.success_embed(text))
        except discord.Forbidden:
            await _report(interaction, ModerationError("I couldn't change your roles. Ask staff to check my **Manage Roles** permission and role position."))
        except Exception as exc:  # noqa: BLE001 - always answer the member
            await _report(interaction, exc)


async def toggle_role(bot: "ModBot", interaction: discord.Interaction, role_id: int) -> str:
    guild, member = interaction.guild, interaction.user
    if guild is None or not isinstance(member, discord.Member) or interaction.message is None:
        raise ModerationError("This only works inside the server.")
    stored = await ReactionRoleStore(bot.db).get(guild.id, interaction.message.id)
    if stored is None or stored.panel.button_for(role_id) is None:
        raise ModerationError("This button is no longer active.")
    role = guild.get_role(role_id)
    if role is None:
        raise ModerationError("That role no longer exists. Please tell the staff.")
    member = await guild.fetch_member(member.id)  # current roles, not the ones cached at click time
    has = member.get_role(role_id) is not None
    mode = stored.panel.mode
    if has and mode == "add":
        return f"You already have {role.mention}."
    reason = f"Reaction role (panel {stored.message_id})"
    staff = await staff_role_ids(bot, guild.id)
    # Re-checked on every click: a role can gain permissions after the panel was posted.
    problem = unsafe_reason(role, staff)
    if problem:
        raise ModerationError(f"{role.mention} can't be changed right now: {problem}. Please tell the staff.")
    if has:
        await member.remove_roles(role, reason=reason)
        return f"Removed {role.mention}."
    removed: list[discord.Role] = []
    if mode == "single":
        ids = {b.role_id for b in stored.panel.buttons} - {role_id}
        removed = [r for r in member.roles if r.id in ids and unsafe_reason(r, staff) is None]
    await member.add_roles(role, reason=reason)
    if removed:
        await member.remove_roles(*removed, reason=reason)
    extra = f" (replaced {', '.join(r.mention for r in removed)})" if removed else ""
    return f"You now have {role.mention}{extra}."


def panel_view(panel: Panel) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for button in panel.buttons:
        view.add_item(RoleToggle(button))
    return view


# ── modals ───────────────────────────────────────────────────────────
class _Modal(discord.ui.Modal):
    def __init__(self, builder: "Builder", title: str) -> None:
        super().__init__(title=title, timeout=840)
        self.builder = builder

    def field(self, label: str, value: str = "", *, max_length: int, required: bool = False,
              placeholder: str = "", long: bool = False) -> discord.ui.TextInput:
        item = discord.ui.TextInput(
            label=label, default=value or None, max_length=max_length, required=required, placeholder=placeholder or None,
            style=discord.TextStyle.paragraph if long else discord.TextStyle.short,
        )
        self.add_item(item)
        return item

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await _report(interaction, error)


class TextModal(_Modal):
    def __init__(self, builder: "Builder") -> None:
        super().__init__(builder, "Edit embed")
        p = self.panel = builder.panel
        self.title_in = self.field("Title", p.title, max_length=256)
        self.body_in = self.field("Body (paste anything, markdown works)", p.body, max_length=4000, long=True)
        self.color_in = self.field("Colour (hex)", f"#{p.color:06X}", max_length=7)
        self.image_in = self.field("Image link (optional)", p.image, max_length=500)
        self.footer_in = self.field("Footer (optional)", p.footer, max_length=200)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        title, body = self.title_in.value.strip(), self.body_in.value.strip()
        if not title and not body:
            raise ModerationError("The embed needs a title or a body.")
        color, image = parse_color(self.color_in.value), parse_url(self.image_in.value)
        p = self.panel
        p.title, p.body, p.color, p.image, p.footer = title, body, color, image, self.footer_in.value.strip()
        await self.builder.refresh(interaction)


class ButtonModal(_Modal):
    def __init__(self, builder: "Builder", button: RoleButton) -> None:
        super().__init__(builder, "Edit button")
        self.button = button
        self.label_in = self.field("Button text", button.label, max_length=80)
        self.emoji_in = self.field("Emoji (optional)", button.emoji, max_length=60, placeholder="🎮 or <:name:id>")
        self.style_in = self.field("Colour: blue, grey, green or red", button.style, max_length=5)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        label = self.label_in.value.strip()
        emoji, style = parse_emoji(self.emoji_in.value), parse_style(self.style_in.value)
        if not label and not emoji:
            raise ModerationError("A button needs text or an emoji.")
        self.button.label, self.button.emoji, self.button.style = label, emoji, style
        await self.builder.refresh(interaction)


# ── the builder ──────────────────────────────────────────────────────
class _Button(discord.ui.Button["Builder"]):
    def __init__(self, label: str, action: Callable, *, row: int, style=discord.ButtonStyle.secondary, disabled=False) -> None:
        super().__init__(label=label, row=row, style=style, disabled=disabled)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.action(interaction)


class _Select(discord.ui.Select["Builder"]):
    def __init__(self, action: Callable, **kwargs) -> None:
        super().__init__(**kwargs)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.action(interaction, self.values)


class _RoleSelect(discord.ui.RoleSelect["Builder"]):
    def __init__(self, action: Callable) -> None:
        super().__init__(placeholder="Add roles (each becomes a button)", min_values=1, max_values=25, row=1)
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.action(interaction, list(self.values))


class Builder(OwnedView):
    """Holds the draft. ``editing`` is (channel_id, message_id) when changing a posted panel."""

    def __init__(self, bot: "ModBot", owner_id: int, channel: discord.abc.Messageable, panels: list[Panel],
                 editing: tuple[int, int] | None = None) -> None:
        super().__init__(owner_id, timeout=840)
        self.bot = bot
        self.channel = channel
        self.panels = panels
        self.editing = editing
        self.index = 0
        self.selected: int | None = None  # role id of the button being worked on
        self.busy = False
        self._layout()

    @property
    def panel(self) -> Panel:
        return self.panels[self.index]

    def content(self) -> str:
        where = "Editing a posted panel" if self.editing else f"Embed {self.index + 1} of {len(self.panels)} • posts in <#{self.channel.id}>"  # type: ignore[attr-defined]
        lines = [f"**{where}**", f"Mode: {MODES[self.panel.mode]}"]
        lines += [f"{b.emoji} {embeds.truncate(b.label, 30)} → <@&{b.role_id}> ({b.style})" for b in self.panel.buttons]
        if not self.panel.buttons:
            lines.append("*No roles yet. Add some with the menu below.*")
        lines.append("-# Preview below. The builder closes after 14 minutes without use.")
        return embeds.truncate("\n".join(lines), 2000)

    def _layout(self) -> None:
        self.clear_items()
        panel = self.panel
        if len(self.panels) > 1:
            self.add_item(_Select(self.switch, row=0, options=[
                discord.SelectOption(label=f"Embed {i + 1}: {embeds.truncate(p.title or 'untitled', 60)}", value=str(i), default=i == self.index)
                for i, p in enumerate(self.panels)
            ]))
        self.add_item(_RoleSelect(self.add_roles))
        if panel.buttons:
            self.add_item(_Select(self.choose, row=2, placeholder="Choose a button to edit or remove", options=[
                discord.SelectOption(label=embeds.truncate(b.label or b.emoji, 90), value=str(b.role_id), default=b.role_id == self.selected)
                for b in panel.buttons
            ]))
        none = panel.button_for(self.selected or 0) is None
        self.add_item(_Button("Edit text", self.edit_text, row=3, style=discord.ButtonStyle.primary))
        self.add_item(_Button("Edit button", self.edit_button, row=3, disabled=none))
        self.add_item(_Button("Remove button", self.remove_button, row=3, disabled=none))
        self.add_item(_Button("Change mode", self.change_mode, row=3))
        if not self.editing:
            self.add_item(_Button("Add embed", self.add_panel, row=4, disabled=len(self.panels) >= MAX_PANELS))
            self.add_item(_Button("Remove embed", self.remove_panel, row=4, disabled=len(self.panels) <= 1))
        self.add_item(_Button("Save" if self.editing else "Post", self.publish, row=4, style=discord.ButtonStyle.success))
        self.add_item(_Button("Cancel", self.cancel, row=4, style=discord.ButtonStyle.danger))

    async def refresh(self, interaction: discord.Interaction) -> None:
        if self.is_finished():
            raise ModerationError("This builder is closed. Run the command again.")
        self._layout()
        self.origin = interaction
        await interaction.response.edit_message(content=self.content(), embed=self.panel.embed(), view=self)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        await _report(interaction, error)

    # ── actions ──────────────────────────────────────────────────────
    async def switch(self, interaction: discord.Interaction, values: list[str]) -> None:
        self.index, self.selected = int(values[0]), None
        await self.refresh(interaction)

    async def add_roles(self, interaction: discord.Interaction, roles: list[discord.Role]) -> None:
        new = [r for r in roles if self.panel.button_for(r.id) is None]
        if len(self.panel.buttons) + len(new) > MAX_BUTTONS:
            raise ModerationError(f"One embed can have at most {MAX_BUTTONS} buttons.")
        await check_assignable(self.bot, cast(discord.Member, interaction.user), new)
        self.panel.buttons += [RoleButton(r.id, r.name[:80]) for r in new]
        if len(new) == 1:
            self.selected = new[0].id
        await self.refresh(interaction)

    async def choose(self, interaction: discord.Interaction, values: list[str]) -> None:
        self.selected = int(values[0])
        await self.refresh(interaction)

    async def edit_text(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(TextModal(self))

    async def edit_button(self, interaction: discord.Interaction) -> None:
        button = self.panel.button_for(self.selected or 0)
        if button is None:
            raise ModerationError("Choose a button first.")
        await interaction.response.send_modal(ButtonModal(self, button))

    async def remove_button(self, interaction: discord.Interaction) -> None:
        self.panel.buttons = [b for b in self.panel.buttons if b.role_id != self.selected]
        self.selected = None
        await self.refresh(interaction)

    async def change_mode(self, interaction: discord.Interaction) -> None:
        modes = list(MODES)
        self.panel.mode = modes[(modes.index(self.panel.mode) + 1) % len(modes)]
        await self.refresh(interaction)

    async def add_panel(self, interaction: discord.Interaction) -> None:
        if len(self.panels) < MAX_PANELS:
            self.panels.append(Panel())
            self.index, self.selected = len(self.panels) - 1, None
        await self.refresh(interaction)

    async def remove_panel(self, interaction: discord.Interaction) -> None:
        if len(self.panels) > 1:
            del self.panels[self.index]
            self.index, self.selected = 0, None
        await self.refresh(interaction)

    async def cancel(self, interaction: discord.Interaction) -> None:
        self.stop()
        await interaction.response.edit_message(content="Cancelled. Nothing was changed.", embed=None, view=None)

    async def publish(self, interaction: discord.Interaction) -> None:
        if self.busy:
            raise ModerationError("Already working on it.")
        self.busy = True
        try:
            member = cast(discord.Member, interaction.user)
            guild = member.guild
            if not await self.bot.permissions.has_permission(member, "reactionroles"):
                raise ModerationError("You no longer have permission to do this.")
            if not guild.me.guild_permissions.manage_roles:
                raise ModerationError("I need the **Manage Roles** permission before the buttons can work.")
            for number, panel in enumerate(self.panels, start=1):
                if not panel.buttons:
                    raise ModerationError(f"Embed {number} has no roles yet.")
                roles = [guild.get_role(b.role_id) for b in panel.buttons]
                if any(r is None for r in roles):
                    raise ModerationError(f"Embed {number} has a deleted role. Remove that button first.")
                await check_assignable(self.bot, member, cast("list[discord.Role]", roles))
            await interaction.response.defer()
            links = await (self._save_edit(interaction) if self.editing else self._post(interaction))
        finally:
            self.busy = False
        self.stop()
        verb = "Updated" if self.editing else "Posted"
        await interaction.edit_original_response(content=f"{verb}: " + "  ".join(links), embed=None, view=None)
        await self.bot.modlog.log_bot(
            guild, actor=member, title=f"Reaction roles {verb.lower()}", fields=[("Messages", "\n".join(links), False)],
        )

    async def _post(self, interaction: discord.Interaction) -> list[str]:
        store = ReactionRoleStore(self.bot.db)
        links: list[str] = []
        total = len(self.panels)
        while self.panels:
            panel = self.panels[0]
            try:
                message = await self.channel.send(embed=panel.embed(), view=panel_view(panel))
            except discord.HTTPException as exc:
                self.index, self.selected = 0, None
                self._layout()
                await interaction.edit_original_response(content=self.content(), embed=self.panel.embed(), view=self)
                raise ModerationError(
                    f"Posted {len(links)} of {total}. Discord rejected the next one; check the emoji, image link and my "
                    "permissions. The unposted embeds are still in the builder."
                ) from exc
            try:
                await store.save(message.id, interaction.guild_id or 0, message.channel.id, panel, interaction.user.id)
            except ModerationError:
                await message.delete()  # never leave buttons that do nothing
                raise
            links.append(message.jump_url)
            self.panels.pop(0)  # so a retry can't post it twice
        return links

    async def _save_edit(self, interaction: discord.Interaction) -> list[str]:
        assert self.editing is not None
        channel_id, message_id = self.editing
        store = ReactionRoleStore(self.bot.db)
        if await store.get(interaction.guild_id or 0, message_id) is None:
            raise ModerationError("That panel was deleted while you were editing it.")
        message = self.channel.get_partial_message(message_id)  # type: ignore[attr-defined]
        try:
            await message.edit(embed=self.panel.embed(), view=panel_view(self.panel))
        except discord.HTTPException as exc:
            raise ModerationError("Discord rejected the change. Check the emoji, image link and my permissions.") from exc
        await store.save(message_id, interaction.guild_id or 0, channel_id, self.panel, interaction.user.id)
        return [message.jump_url]
