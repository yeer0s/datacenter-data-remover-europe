-- R43 (F3, new in v0.4.2): migration 0011 gave its retry mark back to a lost letter that a person ordered by hand on a
-- held case (tasks letter), and so revived it.  If the person corrected the class of a reply AGAIN after ordering it,
-- that second correction cancelled every unsent letter of the case (followup._cancel_unsent_letters) except this one:
-- it had lost its mark, so the hold did not see it as waiting.  0011 is not changed (a home at 11 would never run it
-- again); a home at 10 runs 0011 and then this file in the same call.
-- A real second correction is told from the first hold by its receipt: every class correction stores a receipt of kind
-- human_decision on the message (classify.set_class: ref_table 'messages', ref_id = the message id, meta
-- {"class", "decision": "classify_set", "message_id", "previous"}), written as canonical JSON (sorted keys, no spaces,
-- util.canonical_json).  That receipt alone is not proof: it is also written for a message not handled yet (the next
-- run handles it under the new class, no hold) and for the same class set again.  So it counts only when the message
-- belongs to the letter's case, the case is held, the message was already handled when the receipt was written, the
-- class set differs from the previous one, and the receipt is not older than the letter (the correction came after the
-- letter was ordered: the first hold always comes before a letter a person orders on the held case).
-- The meta is read with instr and substr, not with a JSON function: those are built into SQLite only from 3.38, and
-- on Linux and macOS Python uses the system's SQLite.  Class names are plain words (classify.CLASSES and the stored
-- classes), so the value of each key ends at the next double quote.  A receipt whose previous class is null is not a
-- correction of a handled message.
-- Every letter the hold cancels and has not gone is cancelled, in whatever state a run since the upgrade left it
-- (planned, drafted, or failed with tries left), not only one that still carries the 0011 mark: a run may have tried
-- or redrafted it since.  sending, send_unknown and sent are left alone: the letter may have gone, and a letter already
-- sent cannot be called back.
UPDATE requests SET state = 'cancelled',
       state_reason = 'held: a person corrected the class of a reply (after this letter was ordered; migration 0012)'
 WHERE (state IN ('planned', 'drafted') OR (state = 'failed' AND attempts < 3))
   AND EXISTS (
     SELECT 1 FROM receipts r
       JOIN messages m ON m.id = CAST(r.ref_id AS INTEGER)
       JOIN cases c ON c.id = m.case_id
      WHERE r.kind = 'human_decision' AND r.ref_table = 'messages'
        AND instr(r.meta_json, '"decision":"classify_set"') > 0
        AND m.case_id = requests.case_id AND c.held_at IS NOT NULL
        AND m.handled_at IS NOT NULL AND m.handled_at <= r.created_at
        AND r.created_at >= requests.created_at
        AND instr(r.meta_json, '"class":"') > 0 AND instr(r.meta_json, '"previous":"') > 0
        AND substr(r.meta_json, instr(r.meta_json, '"class":"') + 9,
                   instr(substr(r.meta_json, instr(r.meta_json, '"class":"') + 9), '"') - 1)
            <> substr(r.meta_json, instr(r.meta_json, '"previous":"') + 12,
                      instr(substr(r.meta_json, instr(r.meta_json, '"previous":"') + 12), '"') - 1));
