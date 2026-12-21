-- Feedback: suggestions and bug reports posted in forum channels, reviewed by staff, approved by high staff
-- and worked off by the developer. Channels live in guild_settings under "feedback.*".
CREATE TABLE IF NOT EXISTS feedback_counters (
    guild_id    INTEGER NOT NULL,
    kind        TEXT    NOT NULL CHECK (kind IN ('suggestion', 'bug')),
    last_number INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, kind)
);

CREATE TABLE IF NOT EXISTS feedback (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id          INTEGER NOT NULL,
    kind              TEXT    NOT NULL CHECK (kind IN ('suggestion', 'bug')),
    number            INTEGER NOT NULL,                 -- S-0001 / B-0001, counted per server and kind
    thread_id         INTEGER NOT NULL UNIQUE,          -- the forum post
    author_id         INTEGER NOT NULL,
    title             TEXT    NOT NULL,
    content           TEXT    NOT NULL DEFAULT '',
    status            TEXT    NOT NULL DEFAULT 'pending',
    rating            INTEGER CHECK (rating BETWEEN 1 AND 5),   -- priority (suggestions) / severity (bugs)
    claimed_by        INTEGER,
    duplicate_of      INTEGER,                          -- feedback.id of the original
    note              TEXT,                             -- the latest reason / message from staff
    status_message_id INTEGER,                          -- the bot's status message inside the forum post
    staff_channel_id  INTEGER, staff_message_id INTEGER,
    high_channel_id   INTEGER, high_message_id  INTEGER,
    dev_channel_id    INTEGER, dev_message_id   INTEGER,
    created_at        INTEGER NOT NULL,
    updated_at        INTEGER NOT NULL,
    status_changed_at INTEGER NOT NULL,
    UNIQUE (guild_id, kind, number)
);
CREATE INDEX IF NOT EXISTS idx_feedback_status ON feedback (guild_id, status);

CREATE TABLE IF NOT EXISTS feedback_votes (
    submission_id INTEGER NOT NULL REFERENCES feedback (id) ON DELETE CASCADE,
    user_id       INTEGER NOT NULL,
    value         INTEGER NOT NULL CHECK (value IN (1, -1)),
    PRIMARY KEY (submission_id, user_id)
);

-- Every decision, kept for /feedback info.
CREATE TABLE IF NOT EXISTS feedback_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    submission_id INTEGER NOT NULL REFERENCES feedback (id) ON DELETE CASCADE,
    at            INTEGER NOT NULL,
    actor_id      INTEGER,
    action        TEXT    NOT NULL,
    note          TEXT
);
CREATE INDEX IF NOT EXISTS idx_feedback_events ON feedback_events (submission_id);
