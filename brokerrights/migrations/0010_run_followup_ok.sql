-- R35: followup_ok is 1 when the run's followup step returned without an error in a send run (routine._mark_followup).
-- The steps list in summary_json names a failed step too, so it cannot tell.  0: the run stopped before followup (preflight
-- or the send gate), its followup failed, it was a dry run (a throwaway copy), or it ran before this migration.  The refusal
-- of a stuck letter's task advises cases close only after a run with followup_ok = 1 that started after the case last
-- changed (tasks._run_reached_followup).
ALTER TABLE runs ADD COLUMN followup_ok INTEGER NOT NULL DEFAULT 0 CHECK (followup_ok IN (0, 1));
