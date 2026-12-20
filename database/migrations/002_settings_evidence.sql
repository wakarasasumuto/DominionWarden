-- Generic per-guild settings (channel / role / category IDs) and stored evidence.
CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id INTEGER NOT NULL,
    key      TEXT    NOT NULL,
    value    INTEGER,
    PRIMARY KEY (guild_id, key)
);

CREATE TABLE IF NOT EXISTS case_evidence (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id     INTEGER NOT NULL,
    case_id      INTEGER NOT NULL,
    filename     TEXT    NOT NULL,
    content_type TEXT    NOT NULL,
    size         INTEGER NOT NULL,
    path         TEXT    NOT NULL,
    created_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_case_evidence_case ON case_evidence (guild_id, case_id);
