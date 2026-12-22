-- R23: a case is HELD once a person corrected the class of a reply that was already handled.
-- held_at (UTC ISO instant) is set by followup.note_class_correction and never cleared: a held case sends no letter and
-- builds no complaint pack by itself, and is not counted as silent.
ALTER TABLE cases ADD COLUMN held_at TEXT;
