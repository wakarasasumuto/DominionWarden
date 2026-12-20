"""Base views shared by every interactive message."""
from __future__ import annotations

import logging

import discord

from utils.embeds import error_embed
from utils.responses import respond

log = logging.getLogger(__name__)


class OwnedView(discord.ui.View):
    """A view only the invoking staff member may use.

    * Other users get an ephemeral refusal (protection against unauthorised
      button presses).
    * On timeout all components are disabled on the original message.
    """

    def __init__(self, owner_id: int, *, timeout: float | None = 180) -> None:
        super().__init__(timeout=timeout)
        self.owner_id = owner_id
        self.origin: discord.Interaction | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await respond(interaction, embed=error_embed("These controls belong to someone else."))
            return False
        return True

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True  # type: ignore[attr-defined]
        if self.origin is not None:
            try:
                await self.origin.edit_original_response(view=self)
            except discord.HTTPException:
                pass

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        log.error("Error in view component %r", item, exc_info=error)
        await respond(interaction, embed=error_embed("Something went wrong while handling that button."))


class ConfirmView(OwnedView):
    """Two-button confirmation prompt.  ``value`` is True/False, or None on timeout."""

    def __init__(self, owner_id: int, *, confirm_label: str = "Confirm", timeout: float = 60) -> None:
        super().__init__(owner_id, timeout=timeout)
        self.value: bool | None = None
        self.confirm_button.label = confirm_label

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.value = True
        await interaction.response.defer()
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.value = False
        await interaction.response.defer()
        self.stop()
