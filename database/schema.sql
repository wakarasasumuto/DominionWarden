-- Schema version 1 (applied once while PRAGMA user_version = 0).
-- Later changes go into database/migrations/NNN_description.sql (NNN >= 2).

-- Per-server settings (the log channel here overrides LOG_CHANNEL_ID from .env).
CREATE TABLE IF NOT EXISTS guild_config (
    guild_id       INTEGER PRIMARY KEY,
    log_channel_id INTEGER,
    updated_at     INTEGER NOT NULL
);

-- One sequential counter per server; never reused, even when cases are deleted.
CREATE TABLE IF NOT EXISTS case_counters (
    guild_id     INTEGER PRIMARY KEY,
    last_case_id INTEGER NOT NULL DEFAULT 0
);

-- Every moderation action (and every warning) is a case.
-- `action` is intentionally NOT constrained so future modules (automod) can add actions.
CREATE TABLE IF NOT EXISTS cases (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id     INTEGER NOT NULL,
    case_id      INTEGER NOT NULL,
    target_id    INTEGER,                          -- NULL for purge / slowmode
    moderator_id INTEGER NOT NULL,
    action       TEXT    NOT NULL,
    reason       TEXT    NOT NULL DEFAULT 'No reason provided',
    created_at   INTEGER NOT NULL,                 -- unix seconds (UTC)
    expires_at   INTEGER,                          -- unix seconds, NULL = none / permanent
    active       INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    metadata     TEXT    NOT NULL DEFAULT '{}',    -- JSON
    UNIQUE (guild_id, case_id)
);
CREATE INDEX IF NOT EXISTS idx_cases_target ON cases (guild_id, target_id, case_id DESC);
CREATE INDEX IF NOT EXISTS idx_cases_action ON cases (guild_id, action, active);

-- Currently applied timeouts. expires_at NULL = permanent (the scheduler keeps renewing it).
CREATE TABLE IF NOT EXISTS active_mutes (
    guild_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    case_id    INTEGER NOT NULL,
    expires_at INTEGER,
    applied_at INTEGER NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_active_mutes_expiry ON active_mutes (expires_at);

-- Extra role grants on top of the tiers defined in config.py.
CREATE TABLE IF NOT EXISTS command_permissions (
    guild_id   INTEGER NOT NULL,
    permission TEXT    NOT NULL,
    role_id    INTEGER NOT NULL,
    PRIMARY KEY (guild_id, permission, role_id)
);

-- Immutable trail of case management (edits, revokes, deletions) - survives case deletion.
CREATE TABLE IF NOT EXISTS case_audit (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    case_id    INTEGER NOT NULL,
    actor_id   INTEGER NOT NULL,
    action     TEXT    NOT NULL,
    old_value  TEXT,
    new_value  TEXT,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_case_audit_case ON case_audit (guild_id, case_id);
