-- When a ticket was claimed (used by /modstats for the weekly count).
ALTER TABLE tickets ADD COLUMN claimed_at INTEGER;
