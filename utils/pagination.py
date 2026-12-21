"""Generic embed paginator with Previous / Next buttons."""
from __future__ import annotations

import math
from typing import Sequence, TypeVar

import discord

from utils.views import OwnedView

T = TypeVar("T")


def chunk(items: Sequence[T], size: int) -> list[Sequence[T]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def page_count(total: int, per_page: int) -> int:
    return max(1, math.ceil(total / per_page))


class Paginator(OwnedView):
    """Browse a fixed list of embeds."""

    def __init__(self, pages: Sequence[discord.Embed], owner_id: int, *, timeout: float = 180) -> None:
        super().__init__(owner_id, timeout=timeout)
        self.pages = list(pages)
        self.index = 0
        self._sync()

    def _sync(self) -> None:
        self.previous.disabled = self.index <= 0
        self.next.disabled = self.index >= len(self.pages) - 1
        self.counter.label = f"{self.index + 1}/{len(self.pages)}"

    @discord.ui.button(emoji="◀️", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.index = max(0, self.index - 1)
        self._sync()
        await interaction.response.edit_message(embed=self.pages[self.index], view=self)

    @discord.ui.button(label="1/1", style=discord.ButtonStyle.secondary, disabled=True)
    async def counter(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()

    @discord.ui.button(emoji="▶️", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.index = min(len(self.pages) - 1, self.index + 1)
        self._sync()
        await interaction.response.edit_message(embed=self.pages[self.index], view=self)

    async def start(self, interaction: discord.Interaction) -> None:
        """Send the first page (the interaction must already be deferred)."""
        ephemeral = not interaction.extras.get("public_defer")
        if len(self.pages) == 1:
            await interaction.followup.send(embed=self.pages[0], ephemeral=ephemeral)
            return
        self.origin = interaction
        await interaction.followup.send(embed=self.pages[0], view=self, ephemeral=ephemeral)
