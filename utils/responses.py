"""Safe interaction replies."""
from __future__ import annotations

import logging
from typing import Any

import discord

log = logging.getLogger(__name__)


async def respond(interaction: discord.Interaction, **kwargs: Any) -> None:
    """Reply to an interaction whether or not it has been acknowledged yet.

    Replies are ephemeral by default.  ``None`` values are dropped so callers
    can pass optional ``embed=`` / ``view=`` arguments freely.  Failures (for
    example an expired interaction) are logged, never raised.
    """
    kwargs.setdefault("ephemeral", True)
    payload = {k: v for k, v in kwargs.items() if v is not None}
    try:
        if interaction.response.is_done():
            await interaction.followup.send(**payload)
        else:
            await interaction.response.send_message(**payload)
        if interaction.extras.get("public_defer"):
            interaction.extras["public_sent"] = True
    except discord.HTTPException:
        log.warning("Could not respond to interaction %s", interaction.id, exc_info=True)


async def respond_error(interaction: discord.Interaction, **kwargs: Any) -> None:
    """Reply with an error that only the invoking user can see.

    If the command was acknowledged as a *public* reply and nothing has been posted yet,
    the empty "thinking..." message is removed first so the error stays private.
    """
    extras = interaction.extras
    if extras.get("public_defer") and not extras.get("public_sent"):
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            pass
        extras["public_defer"] = False
    await respond(interaction, **kwargs)
