"""Image evidence attached to cases.

Discord's attachment URLs expire, so evidence is downloaded when the command runs
and stored on disk (``data/evidence/<guild>/<case>-<n>.<ext>``). It is re-uploaded
whenever a case is shown (log channel, confirmation, case browser).
"""
from __future__ import annotations

import asyncio
import io
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import discord

from core.errors import ModerationError
from database.manager import Database

log = logging.getLogger(__name__)

MAX_BYTES = 8 * 1024 * 1024
EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}


@dataclass(slots=True)
class PendingEvidence:
    filename: str
    content_type: str
    data: bytes


def to_files(evidence: Iterable[PendingEvidence]) -> list[discord.File]:
    """Fresh ``discord.File`` objects (a File can only be sent once)."""
    return [discord.File(io.BytesIO(e.data), filename=e.filename) for e in evidence]


def embed_image_url(evidence: list[PendingEvidence]) -> str | None:
    return f"attachment://{evidence[0].filename}" if evidence else None


class EvidenceService:
    def __init__(self, db: Database, base_dir: Path) -> None:
        self.db = db
        self.base_dir = base_dir

    @staticmethod
    async def collect(attachments: Iterable[discord.Attachment | None]) -> list[PendingEvidence]:
        """Validate and download the images a moderator attached to a command."""
        result: list[PendingEvidence] = []
        for attachment in attachments:
            if attachment is None:
                continue
            content_type = (attachment.content_type or "").split(";")[0].strip().lower()
            if content_type not in EXTENSIONS:
                raise ModerationError("Evidence must be an image (PNG, JPG, GIF or WEBP).")
            if attachment.size > MAX_BYTES:
                raise ModerationError("Each evidence image must be 8 MB or smaller.")
            try:
                data = await attachment.read()
            except discord.HTTPException as exc:
                raise ModerationError("I couldn't download one of the evidence images. Please try again.") from exc
            result.append(PendingEvidence(f"evidence-{len(result) + 1}{EXTENSIONS[content_type]}", content_type, data))
        return result

    async def save(self, guild_id: int, case_id: int, evidence: list[PendingEvidence]) -> None:
        if not evidence:
            return
        folder = self.base_dir / str(guild_id)
        await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
        now = int(time.time())
        for item in evidence:
            path = folder / f"{case_id}-{item.filename}"
            await asyncio.to_thread(path.write_bytes, item.data)
            await self.db.execute(
                "INSERT INTO case_evidence (guild_id, case_id, filename, content_type, size, path, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (guild_id, case_id, item.filename, item.content_type, len(item.data), str(path), now),
            )

    async def load(self, guild_id: int, case_id: int) -> list[PendingEvidence]:
        rows = await self.db.fetchall(
            "SELECT filename, content_type, path FROM case_evidence WHERE guild_id = ? AND case_id = ? ORDER BY id",
            (guild_id, case_id),
        )
        items: list[PendingEvidence] = []
        for row in rows:
            try:
                data = await asyncio.to_thread(Path(row["path"]).read_bytes)
            except OSError:
                log.warning("Evidence file missing: %s", row["path"])
                continue
            items.append(PendingEvidence(row["filename"], row["content_type"], data))
        return items

    async def delete_for_case(self, guild_id: int, case_id: int) -> None:
        rows = await self.db.fetchall(
            "SELECT path FROM case_evidence WHERE guild_id = ? AND case_id = ?", (guild_id, case_id)
        )
        for row in rows:
            try:
                await asyncio.to_thread(Path(row["path"]).unlink, True)
            except OSError:
                log.warning("Could not delete evidence file %s", row["path"])
        await self.db.execute("DELETE FROM case_evidence WHERE guild_id = ? AND case_id = ?", (guild_id, case_id))
