"""Async SQLite access layer.

* One connection, all access serialised through a lock so a multi-statement
  transaction can never be interleaved with another coroutine's statements.
* ``transaction()`` gives atomic multi-step changes (BEGIN IMMEDIATE ... COMMIT).
* sqlite errors are logged and re-raised as ``DatabaseError``.
"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Iterator, Sequence

import aiosqlite

from core.errors import DatabaseError

log = logging.getLogger(__name__)

_DB_MESSAGE = "A database error occurred. It has been logged - please try again or contact the bot owner."


@contextmanager
def _translate_errors() -> Iterator[None]:
    try:
        yield
    except aiosqlite.Error as exc:
        log.exception("Database error")
        raise DatabaseError(_DB_MESSAGE) from exc


class Session:
    """Statement helpers bound to a connection (no locking - the caller holds it)."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self._conn = conn

    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Run a statement and return the affected row count."""
        with _translate_errors():
            async with self._conn.execute(sql, params) as cur:
                return cur.rowcount

    async def insert(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Run an INSERT and return the new row id."""
        with _translate_errors():
            async with self._conn.execute(sql, params) as cur:
                return cur.lastrowid or 0

    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> aiosqlite.Row | None:
        with _translate_errors():
            async with self._conn.execute(sql, params) as cur:
                return await cur.fetchone()

    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[aiosqlite.Row]:
        with _translate_errors():
            async with self._conn.execute(sql, params) as cur:
                return list(await cur.fetchall())


class Database:
    def __init__(self, path: Path, schema_path: Path | None = None, migrations_dir: Path | None = None) -> None:
        here = Path(__file__).resolve().parent
        self.path = path
        self.schema_path = schema_path or here / "schema.sql"
        self.migrations_dir = migrations_dir or here / "migrations"
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._settings_cache: dict[tuple[int, str], int | None] = {}

    # ── lifecycle ────────────────────────────────────────────────────
    async def connect(self) -> None:
        if self._conn is not None:
            return
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        with _translate_errors():
            # isolation_level=None -> autocommit; transactions are managed explicitly.
            conn = await aiosqlite.connect(self.path, isolation_level=None)
            conn.row_factory = aiosqlite.Row
            await conn.execute("PRAGMA journal_mode = WAL")
            await conn.execute("PRAGMA synchronous = NORMAL")
            await conn.execute("PRAGMA foreign_keys = ON")
            await conn.execute("PRAGMA busy_timeout = 5000")
        self._conn = conn
        await self._migrate()
        log.info("Database ready at %s", self.path)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _require(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise DatabaseError("The database is not connected.")
        return self._conn

    async def _run_script(self, script: str, version: int) -> None:
        conn = self._require()
        try:
            await conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {version};\nCOMMIT;")
        except aiosqlite.Error:
            try:
                await conn.execute("ROLLBACK")
            except aiosqlite.Error:
                pass
            raise

    async def _migrate(self) -> None:
        conn = self._require()
        with _translate_errors():
            async with conn.execute("PRAGMA user_version") as cur:
                row = await cur.fetchone()
            version = int(row[0]) if row else 0
            if version == 0:
                log.info("Initialising database schema")
                await self._run_script(self.schema_path.read_text(encoding="utf-8"), 1)
                version = 1
            if self.migrations_dir.is_dir():
                for path in sorted(self.migrations_dir.glob("*.sql")):
                    prefix = path.name.split("_", 1)[0]
                    if not prefix.isdigit():
                        continue
                    number = int(prefix)
                    if number <= version:
                        continue
                    log.info("Applying migration %s", path.name)
                    await self._run_script(path.read_text(encoding="utf-8"), number)
                    version = number

    # ── query helpers (each takes the lock) ──────────────────────────
    async def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        async with self._lock:
            return await Session(self._require()).execute(sql, params)

    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> aiosqlite.Row | None:
        async with self._lock:
            return await Session(self._require()).fetchone(sql, params)

    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[aiosqlite.Row]:
        async with self._lock:
            return await Session(self._require()).fetchall(sql, params)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Session]:
        """Atomic block: commits on success, rolls back on any exception."""
        conn = self._require()
        async with self._lock:
            with _translate_errors():
                await conn.execute("BEGIN IMMEDIATE")
            try:
                yield Session(conn)
            except BaseException:
                try:
                    await conn.execute("ROLLBACK")
                except aiosqlite.Error:
                    log.exception("Rollback failed")
                raise
            else:
                try:
                    await conn.execute("COMMIT")
                except aiosqlite.Error as exc:
                    log.exception("Commit failed")
                    try:
                        await conn.execute("ROLLBACK")
                    except aiosqlite.Error:
                        pass
                    raise DatabaseError(_DB_MESSAGE) from exc

    # ── guild configuration ──────────────────────────────────────────
    async def get_log_channel(self, guild_id: int) -> int | None:
        row = await self.fetchone("SELECT log_channel_id FROM guild_config WHERE guild_id = ?", (guild_id,))
        return int(row["log_channel_id"]) if row and row["log_channel_id"] is not None else None

    async def set_log_channel(self, guild_id: int, channel_id: int | None) -> None:
        await self.execute(
            "INSERT INTO guild_config (guild_id, log_channel_id, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(guild_id) DO UPDATE SET log_channel_id = excluded.log_channel_id, "
            "updated_at = excluded.updated_at",
            (guild_id, channel_id, int(time.time())),
        )

    # ── generic guild settings (log channels, ticket roles, ...) ─────
    async def get_setting(self, guild_id: int, key: str) -> int | None:
        cache_key = (guild_id, key)
        if cache_key in self._settings_cache:
            return self._settings_cache[cache_key]
        row = await self.fetchone("SELECT value FROM guild_settings WHERE guild_id = ? AND key = ?", (guild_id, key))
        value = int(row["value"]) if row and row["value"] is not None else None
        self._settings_cache[cache_key] = value
        return value

    async def set_setting(self, guild_id: int, key: str, value: int | None) -> None:
        """Store a value; ``None`` removes the setting."""
        if value is None:
            await self.execute("DELETE FROM guild_settings WHERE guild_id = ? AND key = ?", (guild_id, key))
        else:
            await self.execute(
                "INSERT INTO guild_settings (guild_id, key, value) VALUES (?, ?, ?) "
                "ON CONFLICT(guild_id, key) DO UPDATE SET value = excluded.value",
                (guild_id, key, value),
            )
        self._settings_cache[(guild_id, key)] = value
