-- R42: v0.3.1 to v0.4.1 lost a letter that waited for its tempfail retry when a redraft (drafting.redraft_if_unapproved,
-- or "redrafted: template changed" in mailer.send_drafted) wrote its own state_reason over 'tempfail ...': the retry is
-- selected by state_reason LIKE 'tempfail%', so the letter was never tried again and no task was opened.
-- Only the tempfail branch of mailer._record_result ever sets requests.state = 'failed', and no other write changes a
-- failed row's state without also setting a new state, so every failed row was refused for now by the mail server (a 4xx
-- answer or no connection) on its last attempt: no server accepted it, and trying it again cannot send it twice.  Such a
-- row whose reason no longer starts with 'tempfail' gets the mark back, with its old reason kept after it.  attempts is
-- kept, so the limit of three attempts and the dead_address task work as before.
-- R42d (review F1): a HELD case sends no letter by itself.  The hold (followup._cancel_unsent_letters) cancels a failed
-- letter with tries left only when it carries the mark, so a letter that had lost it before the hold was left failed.
-- Such a letter, written before the hold, is cancelled now with the hold's own reason, as the hold would have done, and
-- is not given its mark back.  A letter written after the hold was ordered by a person (a held case plans nothing by
-- itself) and gets its mark back below like any other.  Every reader that counts a failed letter as waiting needs the
-- mark, so the case already counted that letter as gone: no other row changes.
UPDATE requests SET state = 'cancelled', state_reason = 'held: a person corrected the class of a reply'
 WHERE state = 'failed' AND attempts < 3 AND (state_reason IS NULL OR state_reason NOT LIKE 'tempfail%')
   AND EXISTS (SELECT 1 FROM cases WHERE cases.id = requests.case_id AND cases.held_at IS NOT NULL
               AND requests.created_at <= cases.held_at);
-- R42e (G4 a): a letter can be in a case twice only when a person ordered it by hand (tasks letter: objection_dm or
-- withdraw_consent) from two tasks that name different requests: the UNIQUE key of requests holds the parent, every
-- other kind has one parent per letter it follows (a reminder, ID answer or readdress letter of each parent, one first
-- letter per round), and a second erasure letter is never planned (_erasure_letter_exists counts a failed one).  A lost
-- letter with a later letter of the same case and kind that is not cancelled was ordered again: it is cancelled, so
-- only the later order goes, never both.
UPDATE requests SET state = 'cancelled',
       state_reason = 'superseded: a later ' || kind || ' letter of this case was ordered (migration 0011)'
 WHERE state = 'failed' AND attempts < 3 AND (state_reason IS NULL OR state_reason NOT LIKE 'tempfail%')
   AND kind IN ('objection_dm', 'withdraw_consent')
   AND EXISTS (SELECT 1 FROM requests later WHERE later.case_id = requests.case_id AND later.kind = requests.kind
               AND later.id > requests.id AND later.state <> 'cancelled');
-- R42e (G4 b): the send gate (mailer.silence_gate) checks a reminder, an erasure letter and a readdress letter of a
-- reminder; it lets an ID answer and any other readdress letter go whatever happened since.  A case answered with no
-- data or an erasure claim is closed, and closing cancelled every failed letter.  What is left: the broker answered
-- the request in substance (data, or a refusal: a reply classified data_provided or refused, not waiting for review)
-- after the lost letter was written.  Then the ID answer to that request, or a readdress letter of a letter of its
-- chain, is pointless (an ID answer would send proof of identity for nothing) and is cancelled with that reason.  The
-- reply is attributed by the one rule (followup._reply_request: the request its In-Reply-To names, else the latest
-- letter sent before it), and one request is one chain (followup._chain_root: a reminder, ID answer or readdress
-- letter follows its parent).  A letter by hand, the erasure letter and the first letter keep their retry: an answer
-- to another request does not answer them, and they were never received, so nothing answered them.  If the cancelled
-- ID answer leaves a date paused, health H024 names it, as it already did while the letter had lost its mark.
WITH RECURSIVE chain(id, top) AS (
  SELECT id, id FROM requests
  UNION
  SELECT chain.id, parent.id FROM chain
    JOIN requests child ON child.id = chain.top
    JOIN requests parent ON parent.case_id = child.case_id AND parent.ref = child.parent_ref
   WHERE child.kind IN ('reminder', 'id_wall_reply', 'readdress')
)
UPDATE requests SET state = 'cancelled',
       state_reason = 'answered: the broker answered ' || parent_ref
                      || ' in substance (data or a refusal) after this letter was lost (migration 0011)'
 WHERE state = 'failed' AND attempts < 3 AND (state_reason IS NULL OR state_reason NOT LIKE 'tempfail%')
   AND kind IN ('id_wall_reply', 'readdress')
   AND EXISTS (
     SELECT 1 FROM messages x
       JOIN requests p ON p.case_id = requests.case_id AND p.ref = requests.parent_ref
       JOIN chain pc ON pc.id = p.id
       JOIN chain ac ON ac.top = pc.top
      WHERE x.case_id = requests.case_id AND x.direction = 'in' AND x.needs_review = 0
        AND x.classification IN ('data_provided', 'refused')
        AND x.received_at > requests.created_at
        AND ac.id = COALESCE(
              (SELECT r.id FROM requests r WHERE r.id = x.request_id AND x.match_method = 'in_reply_to'),
              (SELECT r.id FROM requests r WHERE r.case_id = x.case_id AND r.sent_at IS NOT NULL
                  AND r.sent_at < x.received_at ORDER BY r.sent_at DESC, r.id DESC LIMIT 1)));
UPDATE requests SET state_reason = 'tempfail (mark restored by migration 0011; was: ' || COALESCE(state_reason, '') || ')'
  WHERE state = 'failed' AND (state_reason IS NULL OR state_reason NOT LIKE 'tempfail%');
