"""Interactive case browser used by /modlogs, /warnings and /case.

Two screens inside one message:

* **list**   - paginated cases + a select menu to open one
* **detail** - one case with management buttons (edit reason, revoke/restore,
  delete, remove warning, clear all warnings)

Permissions are re-checked at click time, every management action is written to the
``case_audit`` table and posted to the punishment log.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Awaitable, Callable, Literal

import discord

from core.actions import resolve_user
from core.cases import Action, Case
from core.evidence import PendingEvidence, embed_image_url, to_files
from core.errors import ModerationError
from utils import embeds
from utils.pagination import page_count
from utils.responses import respond
from utils.views import ConfirmView, OwnedView

if TYPE_CHECKING:
    from bot import ModBot

log = logging.getLogger(__name__)

Kind = Literal["modlogs", "warnings"]
PER_PAGE = 5


def _button(
    label: str | None,
    style: discord.ButtonStyle,
    callback: Callable[[discord.Interaction], Awaitable[None]],
    *,
    emoji: str | None = None,
    disabled: bool = False,
    row: int | None = None,
) -> discord.ui.Button:
    btn: discord.ui.Button = discord.ui.Button(label=label, style=style, emoji=emoji, disabled=disabled, row=row)
    btn.callback = callback  # type: ignore[method-assign]
    return btn


class _CaseSelect(discord.ui.Select):
    def __init__(self, browser: "CaseBrowser", cases: list[Case]) -> None:
        options = [
            discord.SelectOption(
                label=f"#{c.case_id} • {embeds.label_action(c.action)}"[:100],
                description=embeds.truncate(c.reason, 100) or None,
                value=str(c.case_id),
            )
            for c in cases
        ]
        super().__init__(placeholder="Select a case to view or manage…", options=options, row=0)
        self.browser = browser

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.browser.open_case(interaction, int(self.values[0]))


class _EditReasonModal(discord.ui.Modal):
    def __init__(self, browser: "CaseBrowser", case: Case, permission: str) -> None:
        super().__init__(title=f"Edit reason • Case #{case.case_id}", timeout=300)
        self.browser = browser
        self.case = case
        self.permission = permission
        self.reason = discord.ui.TextInput(
            label="New reason",
            style=discord.TextStyle.paragraph,
            default=embeds.truncate(case.reason, 512),
            min_length=1,
            max_length=512,
        )
        self.add_item(self.reason)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        b = self.browser
        if not await b.require(interaction, self.permission):
            return
        new_reason = self.reason.value.strip()
        if not new_reason:
            await respond(interaction, embed=embeds.error_embed("The reason can't be empty."))
            return
        try:
            old, case = await b.bot.cases.update_reason(b.guild.id, self.case.case_id, new_reason, interaction.user.id)
        except ModerationError as exc:
            await respond(interaction, embed=embeds.error_embed(exc.message))
            return
        await b.bot.modlog.log_event(
            b.guild,
            actor=interaction.user,
            title=f"Case #{case.case_id} reason edited",
            color=embeds.COLORS["config"],
            fields=[
                ("Edited by", embeds.user_line(interaction.user.id, interaction.user.name), True),
                ("Target", embeds.user_line(case.target_id) if case.target_id else "—", True),
                ("Old reason", old, False),
                ("New reason", new_reason, False),
            ],
        )
        await b.after_change(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        log.error("Error in edit-reason modal", exc_info=error)
        await respond(interaction, embed=embeds.error_embed("Something went wrong while saving that change."))


class CaseBrowser(OwnedView):
    def __init__(
        self,
        bot: "ModBot",
        *,
        owner_id: int,
        guild: discord.Guild,
        kind: Kind,
        target_id: int | None = None,
        target_label: str = "",
        single_case_id: int | None = None,
    ) -> None:
        super().__init__(owner_id, timeout=300)
        self.bot = bot
        self.guild = guild
        self.kind: Kind = kind
        self.target_id = target_id
        self.target_label = target_label
        self.single_case_id = single_case_id
        self.cases: list[Case] = []
        self.page = 0
        self.selected: Case | None = None
        self.can: dict[str, bool] = {}
        self.users: dict[int, discord.abc.User] = {}
        self.evidence: list[PendingEvidence] = []

    # ── data ─────────────────────────────────────────────────────────
    async def _load(self) -> None:
        cases = self.bot.cases
        if self.single_case_id is not None:
            case = await cases.get(self.guild.id, self.single_case_id)
            self.cases = [case] if case else []
        elif self.kind == "warnings":
            self.cases = await cases.for_target(self.guild.id, self.target_id or 0, actions=[Action.WARN], active_only=True)
        else:
            self.cases = await cases.for_target(self.guild.id, self.target_id or 0)
        self.page = min(self.page, page_count(len(self.cases), PER_PAGE) - 1)
        if self.selected is not None:
            self.selected = next((c for c in self.cases if c.case_id == self.selected.case_id), None)
        elif self.single_case_id is not None and self.cases:
            self.selected = self.cases[0]

    async def _prepare(self) -> None:
        """Load profile pictures and evidence for the case being shown."""
        for uid in (self.target_id,):
            if uid and uid not in self.users:
                user = await resolve_user(self.bot, uid)
                if user is not None:
                    self.users[uid] = user
        if self.selected is None:
            self.evidence = []
            return
        for uid in (self.selected.target_id, self.selected.moderator_id):
            if uid and uid not in self.users:
                user = await resolve_user(self.bot, uid)
                if user is not None:
                    self.users[uid] = user
        self.evidence = await self.bot.evidence.load(self.guild.id, self.selected.case_id)

    def _files(self) -> list[discord.File]:
        return to_files(self.evidence) if self.selected is not None else []

    async def _load_permissions(self, member: discord.abc.User) -> None:
        for key in ("modlogs.edit", "modlogs.delete", "warnings.remove", "warnings.clear", "warnings.edit"):
            self.can[key] = await self.bot.permissions.has_permission(member, key)

    async def require(self, interaction: discord.Interaction, key: str) -> bool:
        """Re-check a management permission at click time."""
        if await self.bot.permissions.has_permission(interaction.user, key):
            return True
        await respond(interaction, embed=embeds.error_embed("You don't have permission to do that."))
        return False

    # ── rendering ────────────────────────────────────────────────────
    def _numbering(self, case: Case) -> int:
        """Warning number: 1 = oldest warning shown."""
        return len(self.cases) - self.cases.index(case)

    def list_embed(self) -> discord.Embed:
        total = len(self.cases)
        pages = page_count(total, PER_PAGE)
        if self.kind == "warnings":
            title, noun = f"Warnings • {self.target_label}", "active warning"
        else:
            title, noun = f"Punishment history • {self.target_label}", "case"
        embed = discord.Embed(
            title=embeds.truncate(title, 256),
            description=f"**{total}** {noun}{'' if total == 1 else 's'}. Use the menu below to open one.",
            color=embeds.COLORS["warn"] if self.kind == "warnings" else embeds.COLORS["info"],
        )
        for case in self.cases[self.page * PER_PAGE : (self.page + 1) * PER_PAGE]:
            if self.kind == "warnings":
                name = f"Warning {self._numbering(case)} • Case #{case.case_id}"
            else:
                status = "" if case.active or case.action not in {"warn", "mute", "ban"} else " (inactive)"
                name = f"{embeds.label_action(case.action)} • Case #{case.case_id}{status}"
            lines = [
                f"**Moderator:** <@{case.moderator_id}>",
                f"**Reason:** {embeds.truncate(case.reason, 300)}",
                f"**Date:** {embeds.ts(case.created_at, 'f')} ({embeds.ts(case.created_at, 'R')})",
            ]
            if case.action == "mute":
                lines.append("**Duration:** " + (embeds.format_duration(case.expires_at - case.created_at) if case.expires_at else "Permanent"))
            embed.add_field(name=name, value="\n".join(lines), inline=False)
        embed.set_footer(text=f"Page {self.page + 1}/{pages}")
        target = self.users.get(self.target_id or 0)
        if target is not None:
            embed.set_thumbnail(url=embeds.avatar_of(target))
        return embed

    def detail_embed(self) -> discord.Embed:
        assert self.selected is not None
        embed = embeds.case_embed(
            self.selected,
            target=self.users.get(self.selected.target_id or 0),
            moderator=self.users.get(self.selected.moderator_id),
            evidence_url=embed_image_url(self.evidence),
            evidence_count=len(self.evidence),
        )
        if self.kind == "warnings":
            embed.title = f"Warning {self._numbering(self.selected)} • Case #{self.selected.case_id}"
        return embed

    def current_embed(self) -> discord.Embed:
        return self.detail_embed() if self.selected else self.list_embed()

    def _render(self) -> None:
        self.clear_items()
        if self.selected is None:
            self._render_list()
        else:
            self._render_detail()

    def _render_list(self) -> None:
        pages = page_count(len(self.cases), PER_PAGE)
        chunk = self.cases[self.page * PER_PAGE : (self.page + 1) * PER_PAGE]
        if chunk:
            self.add_item(_CaseSelect(self, chunk))
        self.add_item(_button(None, discord.ButtonStyle.secondary, self._prev, emoji="◀️", disabled=self.page <= 0, row=1))
        self.add_item(_button(f"{self.page + 1}/{pages}", discord.ButtonStyle.secondary, self._noop, disabled=True, row=1))
        self.add_item(_button(None, discord.ButtonStyle.secondary, self._next, emoji="▶️", disabled=self.page >= pages - 1, row=1))
        if self.kind == "warnings" and self.can.get("warnings.clear"):
            self.add_item(_button("Clear all", discord.ButtonStyle.danger, self._clear_all, row=1))

    def _render_detail(self) -> None:
        case = self.selected
        assert case is not None
        if self.single_case_id is None:
            self.add_item(_button("Back", discord.ButtonStyle.secondary, self._back, row=0))
        if self.kind == "warnings":
            if self.can.get("warnings.edit"):
                self.add_item(_button("Edit reason", discord.ButtonStyle.primary, self._edit, row=0))
            if self.can.get("warnings.remove"):
                self.add_item(_button("Remove warning", discord.ButtonStyle.danger, self._remove_warning, row=0))
            return
        if self.can.get("modlogs.edit"):
            self.add_item(_button("Edit reason", discord.ButtonStyle.primary, self._edit, row=0))
            if case.action == Action.WARN:
                label = "Restore" if not case.active else "Revoke"
                self.add_item(_button(label, discord.ButtonStyle.secondary, self._toggle_active, row=0))
        if self.can.get("modlogs.delete"):
            self.add_item(_button("Delete", discord.ButtonStyle.danger, self._delete, row=0))

    # ── entry point ──────────────────────────────────────────────────
    async def start(self, interaction: discord.Interaction) -> None:
        """Send the browser (the interaction must already be deferred)."""
        await self._load()
        if not self.cases:
            text = (
                f"Case #{self.single_case_id} doesn't exist."
                if self.single_case_id is not None
                else f"No {'active warnings' if self.kind == 'warnings' else 'punishments'} found for {self.target_label}."
            )
            await respond(interaction, embed=embeds.info_embed(text))
            return
        await self._load_permissions(interaction.user)
        await self._prepare()
        self._render()
        self.origin = interaction
        await interaction.followup.send(embed=self.current_embed(), view=self, files=self._files(), ephemeral=True)

    # ── navigation callbacks ─────────────────────────────────────────
    async def _redraw(self, interaction: discord.Interaction) -> None:
        await self._prepare()
        self._render()
        await interaction.response.edit_message(embed=self.current_embed(), view=self, attachments=self._files())

    async def _noop(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()

    async def _prev(self, interaction: discord.Interaction) -> None:
        self.page = max(0, self.page - 1)
        await self._redraw(interaction)

    async def _next(self, interaction: discord.Interaction) -> None:
        self.page = min(page_count(len(self.cases), PER_PAGE) - 1, self.page + 1)
        await self._redraw(interaction)

    async def _back(self, interaction: discord.Interaction) -> None:
        self.selected = None
        await self._redraw(interaction)

    async def open_case(self, interaction: discord.Interaction, case_id: int) -> None:
        case = next((c for c in self.cases if c.case_id == case_id), None)
        if case is None:
            await respond(interaction, embed=embeds.error_embed("That case no longer exists."))
            return
        self.selected = case
        await self._redraw(interaction)

    async def after_change(self, interaction: discord.Interaction) -> None:
        """Reload data and redraw after an edit made from a modal/button interaction."""
        await self._load()
        if not self.cases:
            await self._finish_empty(interaction)
            return
        await self._prepare()
        self._render()
        await interaction.response.edit_message(embed=self.current_embed(), view=self, attachments=self._files())

    async def _finish_empty(self, interaction: discord.Interaction | None) -> None:
        embed = embeds.info_embed("Nothing left to show.")
        self.stop()
        if interaction is not None and not interaction.response.is_done():
            await interaction.response.edit_message(embed=embed, view=None, attachments=[])
        elif self.origin is not None:
            await self.origin.edit_original_response(embed=embed, view=None, attachments=[])

    async def _edit_origin(self) -> None:
        """Redraw the browser message after a change that went through a confirmation prompt."""
        await self._load()
        if not self.cases:
            await self._finish_empty(None)
            return
        await self._prepare()
        self._render()
        if self.origin is not None:
            try:
                await self.origin.edit_original_response(embed=self.current_embed(), view=self, attachments=self._files())
            except discord.HTTPException:
                log.warning("Could not refresh the case browser message", exc_info=True)

    # ── management callbacks ─────────────────────────────────────────
    async def _edit(self, interaction: discord.Interaction) -> None:
        key = "warnings.edit" if self.kind == "warnings" else "modlogs.edit"
        if self.selected is None or not await self.require(interaction, key):
            return
        await interaction.response.send_modal(_EditReasonModal(self, self.selected, key))

    async def _toggle_active(self, interaction: discord.Interaction) -> None:
        if self.selected is None or not await self.require(interaction, "modlogs.edit"):
            return
        target_state = not self.selected.active
        try:
            case = await self.bot.cases.set_active(self.guild.id, self.selected.case_id, target_state, interaction.user.id)
        except ModerationError as exc:
            await respond(interaction, embed=embeds.error_embed(exc.message))
            return
        await self.bot.modlog.log_event(
            self.guild,
            actor=interaction.user,
            title=f"Warning #{case.case_id} {'restored' if target_state else 'revoked'}",
            color=embeds.COLORS["config"],
            fields=[
                ("By", embeds.user_line(interaction.user.id, interaction.user.name), True),
                ("Target", embeds.user_line(case.target_id) if case.target_id else "—", True),
                ("Reason of the warning", case.reason, False),
            ],
        )
        await self.after_change(interaction)

    async def _remove_warning(self, interaction: discord.Interaction) -> None:
        if self.selected is None or not await self.require(interaction, "warnings.remove"):
            return
        case_id = self.selected.case_id
        try:
            case = await self.bot.cases.set_active(self.guild.id, case_id, False, interaction.user.id)
        except ModerationError as exc:
            await respond(interaction, embed=embeds.error_embed(exc.message))
            await self._edit_origin()
            return
        await self.bot.modlog.log_event(
            self.guild,
            actor=interaction.user,
            title=f"Warning removed • Case #{case.case_id}",
            color=embeds.COLORS["config"],
            fields=[
                ("Removed by", embeds.user_line(interaction.user.id, interaction.user.name), True),
                ("Target", embeds.user_line(case.target_id) if case.target_id else "—", True),
                ("Warning reason", case.reason, False),
            ],
        )
        self.selected = None
        await self.after_change(interaction)

    async def _confirm(self, interaction: discord.Interaction, prompt: str, label: str) -> bool:
        """Show an ephemeral confirmation.  Returns True if confirmed."""
        view = ConfirmView(self.owner_id, confirm_label=label)
        await interaction.response.send_message(prompt, view=view, ephemeral=True)
        await view.wait()
        if view.value:
            return True
        try:
            await interaction.edit_original_response(
                content="Cancelled." if view.value is False else "Timed out - nothing was changed.", view=None
            )
        except discord.HTTPException:
            pass
        return False

    async def _delete(self, interaction: discord.Interaction) -> None:
        if self.selected is None or not await self.require(interaction, "modlogs.delete"):
            return
        case_id = self.selected.case_id
        if not await self._confirm(
            interaction, f"Permanently delete **case #{case_id}**? This cannot be undone.", "Delete case"
        ):
            return
        if not await self.require_after_confirm(interaction, "modlogs.delete"):
            return
        try:
            case = await self.bot.cases.delete(self.guild.id, case_id, interaction.user.id)
            await self.bot.evidence.delete_for_case(self.guild.id, case_id)
        except ModerationError as exc:
            await interaction.edit_original_response(content=f"{exc.message}", view=None)
            return
        await self.bot.modlog.log_event(
            self.guild,
            actor=interaction.user,
            title=f"Case #{case.case_id} deleted",
            color=embeds.COLORS["config"],
            fields=[
                ("Deleted by", embeds.user_line(interaction.user.id, interaction.user.name), True),
                ("Type", embeds.label_action(case.action), True),
                ("Target", embeds.user_line(case.target_id) if case.target_id else "—", True),
                ("Original moderator", embeds.user_line(case.moderator_id), True),
                ("Original reason", case.reason, False),
            ],
        )
        await interaction.edit_original_response(content=f"Case #{case.case_id} deleted.", view=None)
        self.selected = None
        await self._edit_origin()

    async def _clear_all(self, interaction: discord.Interaction) -> None:
        if not await self.require(interaction, "warnings.clear"):
            return
        if not await self._confirm(
            interaction, f"Clear **all {len(self.cases)} active warnings** for {self.target_label}?", "Clear all"
        ):
            return
        if not await self.require_after_confirm(interaction, "warnings.clear"):
            return
        cleared = await self.bot.cases.revoke_all_warnings(self.guild.id, self.target_id or 0, interaction.user.id)
        await self.bot.modlog.log_event(
            self.guild,
            actor=interaction.user,
            title="Warnings reset",
            color=embeds.COLORS["config"],
            fields=[
                ("Cleared by", embeds.user_line(interaction.user.id, interaction.user.name), True),
                ("Target", embeds.user_line(self.target_id or 0), True),
                ("Warnings cleared", str(len(cleared)), True),
                ("Cases", ", ".join(f"#{c.case_id}" for c in cleared) or "—", False),
            ],
        )
        await interaction.edit_original_response(content=f"Cleared {len(cleared)} warning(s).", view=None)
        await self._edit_origin()

    async def require_after_confirm(self, interaction: discord.Interaction, key: str) -> bool:
        """Permissions may have changed while the prompt was open - check again before acting."""
        if await self.bot.permissions.has_permission(interaction.user, key):
            return True
        await interaction.edit_original_response(content="You no longer have permission to do that.", view=None)
        return False
