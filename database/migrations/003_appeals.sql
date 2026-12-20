-- Appeals: a punished member appeals from the DM the bot sent them; staff decide in a channel.
-- The appeals channel itself is stored in guild_settings under the key "channel.appeals".
CREATE TABLE IF NOT EXISTS appeals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id      INTEGER NOT NULL,
    user_id       INTEGER NOT NULL,
    case_id       INTEGER NOT NULL,                 -- the ban / mute case being appealed
    kind          TEXT    NOT NULL CHECK (kind IN ('ban', 'mute')),
    answers       TEXT    NOT NULL DEFAULT '{}',    -- JSON: the member's answers to the form
    status        TEXT    NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'accepted', 'denied')),
    channel_id    INTEGER,                          -- where the staff message was posted
    message_id    INTEGER,
    created_at    INTEGER NOT NULL,
    decided_by    INTEGER,
    decided_at    INTEGER,                          -- the 14-day cooldown counts from here when denied
    decision_note TEXT
);
CREATE INDEX IF NOT EXISTS idx_appeals_user ON appeals (guild_id, user_id, status);
