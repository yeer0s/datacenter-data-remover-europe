-- FIX33: a case of a broker that left the scope is PAUSED, not cancelled.
-- paused_at is set by a real run only; it is cleared when the case resumes.
ALTER TABLE cases ADD COLUMN paused_at TEXT;
ALTER TABLE cases ADD COLUMN paused_reason TEXT;
