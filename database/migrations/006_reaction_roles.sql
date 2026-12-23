-- Reaction-role panels: one row per posted message. `data` is the panel as JSON (text, mode, buttons).
CREATE TABLE IF NOT EXISTS reaction_panels (
    message_id INTEGER PRIMARY KEY,
    guild_id   INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    data       TEXT    NOT NULL,
    created_by INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reaction_panels_guild ON reaction_panels (guild_id, created_at);
