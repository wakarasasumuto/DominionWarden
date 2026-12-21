-- Tickets. Channel / role / category settings live in guild_settings (keys "ticket.*").
CREATE TABLE IF NOT EXISTS ticket_counters (
    guild_id    INTEGER PRIMARY KEY,
    last_number INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS tickets (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id     INTEGER NOT NULL,
    number       INTEGER NOT NULL,                     -- #0001, #0002 ... per server
    user_id      INTEGER NOT NULL,
    type         TEXT    NOT NULL,                     -- support (Discord Support) | report (Ingame Support) | partner (Report a Staff)
    channel_id   INTEGER,
    status       TEXT    NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed')),
    claimed_by   INTEGER,
    created_at   INTEGER NOT NULL,
    closed_at    INTEGER,
    closed_by    INTEGER,
    close_reason TEXT,
    answers      TEXT    NOT NULL DEFAULT '{}',        -- JSON: the form answers
    UNIQUE (guild_id, number)
);
CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets (guild_id, status);
CREATE INDEX IF NOT EXISTS idx_tickets_user ON tickets (guild_id, user_id, status);
CREATE INDEX IF NOT EXISTS idx_tickets_channel ON tickets (channel_id);
