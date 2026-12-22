# Changelog

All notable changes to Datacenter Data remover Europe. Versions follow [Semantic Versioning](https://semver.org/).

**Pre-1.0, and never run against a real broker.** Every version below was tested only against a fake local mail server. Nothing has been sent to a real data broker, the legal quotes were not compared with the official texts, and the Portuguese wording has not been read by a native speaker. Each entry lists the known issues that version had, as found by later reviews.

## [0.4.0] — 2026-12-22 (pre-release)

Repository commit: the one tagged `v0.4.0`. Engine: product build `65d2a44`, plus the version number set to 0.4.0.

**Pre-release (v0.4.0). Not for use with a real mailbox yet. Testing with a real mailbox has never been done.**

Review result: the last review, of the texts of build 65d2a44, found no blocker and no major fault. It found three minor wording faults: two were corrected in the list below, and one stays in the program's messages and is listed. The reviews were done by the same AI model family that wrote the program; no person and no other model family reviewed this version.

Test result: at product build 65d2a44, none of the 1351 unit tests failed on Windows, nor did the end-to-end dry run against a fake local mail server; all 241 deliberate breaks were caught. A long test of 3000 random sequences did not pass clean: 11 of them hit faults that were already in v0.3.1, and all are in the list below.

### Fixed
- A "we moved" reply that arrives within about two days of the access request (or around the extended date) no longer causes two reminders for one request on the same day.
- Two reminders no longer go out for one response date.
- A silence letter is no longer sent before its date plus the grace period has passed.
- A reply that arrives just after a reminder window ends now leaves that window missed, not cancelled.
- `complaint mark-filed`, `complaint show` and `complaint list` used with the name of a withdrawn pack now apply to that pack, not to the rebuilt one.
- A broker form you resubmit after a reminder has gone out no longer stalls the case: the new date gets its reminder window and, if the broker stays silent, a complaint pack.
- The late-review cases listed for 0.3.1 (a reply to the erasure letter, or a reply threaded on the access letter, reviewed late inside the reminder window) no longer leave a ready silence pack. Other late-review cases still can; see Known issues.
- If you correct the class of a reply the program has already handled, the case no longer goes silent with no task: it is put on hold and a hold task opens (see Changed). In particular, an extension corrected to "acknowledged" no longer sends a reminder about 11 weeks late with the wrong date.
- A letter the mail server rejects outright (a 5xx answer) now opens a `dead_address` task for that letter, as a letter that failed three times on a temporary error already did.
- Health findings H023, H008 and H009 no longer give advice that does not work: no command reopens a deadline, and the task of a refused letter can be refused.

### Changed
- **A corrected class puts the case on hold.** When you correct the class of a reply the program has already handled (`classify set`, or answering its review task with another class), the case gets no automatic letter and no complaint pack from then on, also after you close the hold task. Its unsent letters are cancelled, and the hold task says what is left to do. Follow that case by hand. This differs from 0.3.1.
- **The `dead_address` task of a refused letter.** It names the letter (reference and kind) and says it was NOT sent and will not be sent again. `tasks done` and `tasks dismiss` on it are refused while that letter is unsent and nothing else follows the case: another letter of the case still waits to go; or a date of the case can still bring a reminder or a complaint pack; or a case resumed after a pause still owes its reminder; or a paused case has a date that passed during the pause and will owe its reminder when the case resumes; or a complaint pack is ready. A date whose only reminder is the refused letter does not count, so more of these tasks stay refused. The refusal first names the case's other open tasks (answering one can let the case go on); then, also when it names none, it says to let the next real run happen (`auto --send` or the scheduled daily run) after fixing what `health` shows stops a run before the follow-up step (H014, H004, H005, H015, H022, or an error finding), to check that the latest run report names no failed step (this is not a condition: most failed steps do not hold the task back; see Known issues), and to try the task again, because a task just worked can leave a complaint pack or a letter that only that run makes. The program itself decides when closing the case, which cannot be undone, is safe: the refusal names `cases close` only when its own records show a real (`--send`) run that reached the follow-up step without failing there after the case last changed, nothing else follows the case, and no other task is named. A reply of the case that no run has applied yet (for example one a failed `classify` step left unread) holds the closing back until a run applies it. While a case has a refused `dead_address` task, that the refusal names `cases close` is the only signal to close it; `health` (H009, H024) and the reference sections on a refused letter and on a paused ID date give no other. A complaint pack that could not be built holds back only its own case: while that case still waits for its pack, its refusal says so and quotes the run report's warning and the log line that give the cause, instead of naming `cases close`. To know this, the database records for each run whether its follow-up step ended without an error (migration 0010); runs from before the upgrade do not count. `tasks list` never starts that task's line with `cases close`.
- **Each request gets its own reminder.** The erasure letter, its letter to a new address, a `withdraw_consent` letter and an `objection_dm` letter by hand each count as their own request and get their own reminder, even when their dates are only days apart; one date of one request is reminded once (owner decision).
- **Two silence packs on one run.** When two "no reply" windows of one case end on the same run and your country has an authority entry, the second pack is built on the next run instead of being lost. Without an authority entry, one of the two can still be lost; see Known issues.
- **A closed case on hold at its yearly re-scan.** When the re-scan date comes, a new round-2 case opens (not on hold) and the old case stays on hold.
- CI: the suite runs with `python -u -X faulthandler -m unittest discover -s tests -t . -v`, so a hang names the test it stopped in, and a job stops after four hours; a model-test chunk that runs too long now fails with the part it was running named, instead of hanging.

### Known issues

Most harmful first.

- **Major.** A `silence_erasure` complaint pack can say that a request was answered in time when it was not. This happens after a "we moved" reply when a run is interrupted while it sends the letter to the new address: nobody knows if that letter left, the pack does not list it as sent, and yet it says a reply to it was recorded in time (the reply answered your first letter). What to do: before you file a pack, delete each sentence about a letter that the same pack does not list as sent, unless you know that letter left. `cases show REF` shows such a letter as `send_unknown`, and `tasks list` has an open `unknown_outcome` task for it.
- **Major.** If a broker asks for ID a second time and the program's answer to the first demand never left, the program still builds an ID complaint pack, and its task says "after our reply". What to do: file that pack only if `cases show REF` says `id_wall_reply sent`; do not file it if it says `cancelled`, `failed` or `bounced`.
- **Major.** If you review a refusal late and then close the case by hand before the next run, a complaint pack stays ready with a false sentence saying the broker did not answer. What to do: do not file that pack.
- **Major.** A late review of a `no_data` or `erasure_confirmed` reply that arrived before the erasure letter left can leave a ready `silence_erasure` pack and an open filing task on the case that the review then closes. What to do: `complaint list` shows that pack as `ready` on a closed case; do not file it.
- **Major.** A reply you review late can leave a different complaint pack, or a different reminder date, than the same reply reviewed when it arrived: a pack the review on arrival would not leave, or the other way round. What to do: no workaround is known once it has happened. To prevent it, answer each `review_reply` task as soon as it opens (`tasks list`); with the review on arrival the difference does not arise.
- **Major.** If the two "no reply" deadlines of one case end on the same run, or building a complaint pack fails around them, one of the two may never get its pack or its task, in Portugal too. Adding an authority entry later does not bring it back. What to do: compare the missed deadlines in `cases show REF` with `complaint list`, and write a missing complaint yourself.
- **Major.** If the mail server rejects a letter and you write a second letter from its `dead_address` task (`tasks letter`) before you correct the address, it goes to the same address and is rejected again. Every rejection counts as a bounce, and once more than 1 in 5 of the last 20 letters bounced (at least 10 counted), the program stops all sending to every broker: `health` shows H014 and runs end with exit code 20. What to do: correct the address first with `brokers set-contact BROKER_ID --email ADDRESS --evidence-url URL` (person only), then write the letter. If sending has already stopped, correct the address of each broker whose letter bounced, then run `resume` (person only); nothing is sent until you do.
- **Major.** If you cancel the program's answer to an ID demand, or dismiss the ID task, that response date stays paused for good, so no reminder and no complaint pack follow. Health finding H024 names it. What to do: no workaround is known; follow that case by hand.
- **Major.** If you correct the class of a reply the program has already handled (with `classify set`, or by answering its review task with another class), the case is put on hold for good: no letter and no pack follow, also after you close the hold task. The correction itself applies nothing (for example an extension or a request for more information), and the dates already recorded keep their old values. What to do: no workaround is known; follow that case by hand.
- **Major.** After a "we moved" reply, one extra letter can go to the new address even though the broker had already answered your first letter, and a reminder may follow. The legal deadline does not move. What to do: no workaround is known.
- **Major.** If you cancel a first letter that was not sent yet and then finish its task, the case stays open with nothing in it, and nothing warns you. What to do: close the case with `cases close REF --reason TEXT`.
- **Minor.** A letter the broker's mail server refused (three temporary failures, or one outright rejection) is never sent again, not even after you correct the address. An open `dead_address` task says so, and it can be closed only while something else still follows the case (another letter waits, or a date of the case can still bring a reminder or a pack). What to do: if something else follows the case, close the task with `tasks done` and the case goes on. If not, first work the other open tasks of that case that the refusal names, if any (for example, answering a `more_info` task lets its paused date run again). Then let the next real run of the program happen (`auto --send`, or the scheduled daily run) after fixing what `health` shows stops a run before the follow-up step (H014: KILL is present; H004: no valid consent; H005: the mail password is not set; H015: the templates changed since the last sample review; H022: no scheduler proof; or an error finding); if the latest run report names a failed step, fix its cause too if you can (see the next item); then try `tasks done` again: a task you have just worked can leave a complaint pack or a letter that only that run makes, and then the task closes. A run without `--send` does not count. Do not close the case until the refusal itself names `cases close` (no other sentence of the refusal tells you to close): the program names it only once its own records show a real run that reached the follow-up step after the case last changed, with nothing left to follow the case. If the refusal says the run could not build the complaint pack the case is owed, fix the cause named in the run report and the log, and let the next real run build it; do not close the case. When the refusal names `cases close`, write to the broker yourself, run `cases close REF --reason TEXT` (a closed case cannot be opened again), then close the task.
- **Minor.** The refusal of a `dead_address` task, health finding H009 and the reference documents (`reference/TROUBLESHOOTING.md`, `reference/OPERATIONS.md`) say to check that the latest run report names no failed step before you try the task again. That is not a condition of the program, and most failed steps do not hold the task back: only a failed follow-up step, a failed `classify` step that leaves a reply of that case unread, or a step that stopped the run before the follow-up step does; a failed later step (for example `refresh` or `pages`) does not. What to do: if the report names a failed step, fix its cause if you can, but try `tasks done` again after the next real run either way, and follow what the refusal then says.
- **Minor.** If the task of a letter the mail server refused was already closed with an earlier version of the program, the case has no deadline, no letter and no task. What to do: `cases show REF` shows the letter as failed (for example `access failed`); write to the broker yourself, or close the case with `cases close REF --reason TEXT`.
- **Minor.** If a letter was refused three times before you corrected the class of a reply, the case on hold can keep the stage `erasure_queued`, or a paused date that nothing restarts, and the hold note does not say the letter never left. What to do: no workaround is known.
- **Minor.** On a case on hold, a new request for more information or for ID from the broker still pauses the response date, and when you answer it the recorded date moves later. The program keeps no copy of the unmoved legal date, and a hold note written before may name the old date. What to do: no workaround is known; work out the legal date from your request date yourself.
- **Minor.** If the broker asks for more details twice before you answer, there is one task for both requests, and finishing it restarts the date for both. What to do: no workaround is known.
- **Minor.** If you decline a broker's request for more information (`tasks done ID --outcome declined` on the `more_info` task), the program still goes on with your request, as in v0.3.1: the next run restarts the paused date from the day you declined, the reminder goes out when that date runs out, and if the broker stays silent after the reminder, the erasure letter is queued (or drafted, if your settings ask for drafts). What to do: if you do not want them, close the case with `cases close REF --reason TEXT` (person only): it cancels every letter of the case not sent yet, and no new letter is planned on a closed case. A closed case cannot be opened again and gets no later complaint pack, so first let the next real run happen, and close the case only once `complaint list` shows the complaint pack that declining makes due. If it does not, look in `tasks list` for a `complaint_filing` task of the case that says there is no verified authority entry for the country (add the entry to `data/authorities.json` from the authority's own site first), or in the run report for the warning `complaint pack for REF failed` (fix its cause, which the program's log gives), and let the next real run build it. If the case has a refused `dead_address` task, close the case only when that refusal names `cases close`.
- **Minor.** On a case on hold, a second correction also cancels an unsent letter you ordered by hand; `cases show REF` lists it as cancelled. What to do: no workaround is known.
- **Minor.** The hold note can credit the wrong reply with a letter or a pause, and after you answer `not_sent` it says "plan one by hand", although no command does that. What to do: trust `cases show REF`, which names each cancelled letter, not that sentence.
- **Minor.** A refusal that you correct to another class keeps its refusal complaint pack. What to do: do not file that pack.
- **Minor.** After you correct the class of a reply, the review task it opened can stay open. What to do: no workaround is known.
- **Minor.** A closed case never reopens, so if you correct the class of the reply that closed it (for example to "acknowledged"), the case stays closed; the yearly re-scan opens a new round. What to do: no workaround is known; follow that case by hand until then.
- **Minor.** When the mail server rejects the erasure letter, or it fails three times on a temporary error and you close its task while another date of the case still runs, the case stage still says `erasure_queued` although no erasure letter waits. What to do: `cases show REF` lists the letter as `bounced` or `failed`; write to the broker yourself, or close the case with `cases close REF --reason TEXT`, but closing also stops what that other date would still bring (its reminder or its complaint pack). To put the stage right without closing the case, run `cases cancel-pending REF` (person only): it sets the stage back to `access_sent`, but it cancels every unsent letter of the case and the program does not send that letter again, so use it only when `cases show REF` lists no unsent letter you still want, and write to the broker yourself.
- **Minor.** If you close the task of a bounced erasure letter while another letter of the case still waits, the program goes on (a reminder, a new erasure letter, silence packs, filing tasks), but no task is left for the bounced letter. What to do: `cases show REF` lists it as `bounced`. No workaround is known.
- **Minor.** Health finding H024 says a paused date has "no open task to answer it" while a `dead_address` task is open for an ID answer the mail server refused. That task does not answer the ID demand: finishing it changes no date, and nothing sends the ID answer again. What to do: answer the broker's ID demand yourself, then run `tasks done` on the `dead_address` task and follow its refusal: close the case with `cases close REF --reason TEXT` only when the refusal names it, then close the task; H024 clears once the case is closed. If `tasks done` is accepted at once, something else still follows the case. Then leave the case open while `cases show REF` lists another letter still waiting to go (`planned`, `drafted`, `sending`, `send_unknown` or `form_pending`) or a `deadline` line that reads `open` with a date not yet passed (the paused ID date reads `open (paused)` and does not count); close the case only once none is left and a real run (`auto --send` or the scheduled daily run) has happened since. H024 stays until you close it.
- **Minor.** The test suite did not complete on macOS (the macOS jobs hung in the unit-test step). macOS is unsupported for now. What to do: do not use the program on macOS.
- **Minor.** A cosmetic date-window item (recorded in `reference/OPERATIONS.md` section 10): when an extension reopens a reminder window, the old missed row is reopened instead of a new one being created. What to do: nothing.
- **Minor.** A home folder written by an earlier unreleased build, in the middle of a case in a readdress chain, is not migrated. No published release wrote such a home. What to do: nothing, for a home made by a published release.

**Not a fault, but you may meet it:** if a broker's address changes after you release an erasure draft, the program cancels that letter instead of sending it, and opens the draft task again. What to do: run `cases release-erasure REF` again (person only). If it answers that the draft was out of date, it has written a new draft: read it (`tasks show ID` names its file), then run `cases release-erasure REF` once more. The letter goes out on the next run.

**Never tested:** a real mail server or mailbox, the live EDAA page, `adchoices --automated`, scheduler setup outside test homes, POSIX file modes, macOS, the legal quotes against the official texts, a native read of the Portuguese README.

## [0.3.1] — 2026-12-15 (pre-release)

Repository commit: the one tagged `v0.3.1`. Engine: product build `d387319`, plus the version number set to 0.3.1.

**Pre-release (v0.3.1). Not for use with a real mailbox yet. Testing with a real mailbox has never been done.**

### Fixed
- The send gate no longer cancels an erasure letter the person released by hand, or one delayed by a temporary mailbox failure, when data arrives late. (`test_fix82_a_released_erasure_is_not_cancelled_by_the_silence_gate`, `test_fix82_late_data_does_not_cancel_a_tempfailed_erasure`)
- A silence-planned erasure is no longer cancelled for good when data arrives late. (`test_fix82_late_data_makes_the_planned_erasure_data_driven_and_it_is_sent`)
- `complaint mark-filed` works on a closed case. (`test_04c_mark_filed_works_on_a_case_a_reply_already_closed`)
- A case with a filed complaint no longer leaves health warning H024 stuck. (`test_fix85_h024_and_h023_use_the_open_case_predicate_so_a_filed_case_raises_neither`)
- A reply without a reference that arrives before the erasure letter no longer marks the erasure deadline as met. (`test_fix81_an_unlinked_data_reply_before_the_erasure_letter_never_meets_its_deadline`)
- Data sent in reply to the reminder now plans the erasure. (`test_fix86_data_in_reply_to_the_reminder_plans_the_erasure`)
- A note-only stage change no longer builds a second complaint pack. (`test_fix87_a_note_never_overwrites_the_reason_or_builds_a_second_pack`)
- A reminder followed by a late-reviewed extension still escalates. (`test_fix80_a_sent_reminder_still_escalates_after_a_late_reviewed_extension`)
- An unreferenced data reply after an objection letter is credited to the access request in the complaint text. (`test_e2_effects_and_complaint_text_credit_an_unlinked_reply_to_the_same_request`)
- Complaint dates are no longer one day early west of UTC. (`test_fix100_complaint_text_keeps_the_stored_due_date_west_of_utc`)
- An extension followed by a pause keeps a follow-up window. (`test_b_a_later_pause_that_moves_the_extended_date_moves_the_window_too`)
- A "moved" reply after a timely extension no longer sends an early reminder. (`test_16b_1_a_readdress_letter_made_after_an_extension_gets_no_early_reminder`)
- The model test now fails if filed, extension or gate-cancel states are reached in under 2% of random sequences. (`test_every_key_state_is_reached_in_at_least_two_percent_of_the_sequences`)
- The test that failed on UTC-clock machines in 0.3.0 is corrected (CI: Ubuntu and Windows pass on Python 3.11, 3.12 and 3.13; macOS hangs, see Known issues). (`test_fix90_a_reply_at_the_exact_sent_at_does_not_count_one_second_later_does`)

### Known issues
- A "we moved" reply that arrives within about two days of the access request (or around the extended date) can cause two reminders for one request on the same day.
- A reply that is reviewed late and disproves the silence can leave a ready `silence_erasure` complaint pack and an open filing task, with text that contradicts itself. This holds for a reply to the erasure letter (the pack can say no reply was recorded) and for a reply threaded on the access letter; a refusal threaded on the access letter can leave a ready refusal pack and a ready silence pack. Check every pack against your own letters before you file it.
- A reply that arrives just after a reminder window ends can leave that window marked cancelled instead of missed, and the refusal text then says the time limit was cancelled.
- `complaint mark-filed` or `complaint show` used with the name of a withdrawn pack applies to the rebuilt pack.
- A cosmetic date-window item (m6, recorded in `reference/OPERATIONS.md` section 10): when an extension reopens a reminder window, the old missed row is re-opened instead of a new one being created.
- A home folder written by an earlier unreleased build, in the middle of a case in a readdress chain, is not migrated. No published release wrote such a home.
- After a reminder has gone out, a broker form that you resubmit can stall the case: no further reminder, no complaint pack, both response dates end missed and the window is cancelled. Do not resubmit a broker's form after a reminder has gone out; if you did, handle that case by hand.
- A `silence_erasure` pack can falsely say that a request was met (for example "BR-…-02 met") after a "moved" reply followed by a second data reply with a reference. Check every pack against your own letters before you file it.
- If you correct the class of a reply to one that does not answer the request (for example you answer the `erasure_data` review task with "acknowledged", or you use `classify set`), the case can go silent: no reminder, no complaint pack, no task. After such a correction, track that deadline yourself.
- A late review of a `no_data` or `erasure_confirmed` reply that arrived before the erasure letter left can leave a ready `silence_erasure` pack and an open filing task on the case that the review then closes. Check a pack against your own letters before you file it, and dismiss the task if the broker had already answered.
- Two reminders can go out for one response date, so a broker may get two reminders for the same date. No workaround is known.
- A silence letter can be sent before its date plus the grace period has passed. No workaround is known.
- If you correct the class of an extension reply to "acknowledged", a reminder can go out about 11 weeks late and cite the wrong date. No workaround is known.
- After a "we moved" reply, one extra letter to the new address can go out even though the broker had already answered the first letter, and a reminder may follow. The legal deadline does not move. No workaround is known.
- After you correct the class of a reply, the review task it opened can stay open, and a refusal that was corrected to "acknowledged" keeps its refusal pack. No workaround has been checked: look at the open tasks and the packs of that case yourself before you file anything.
- A closed case never reopens, so a reply whose closing class you correct afterwards (for example to "acknowledged") leaves the case closed. The task says so; nothing reopens it. No workaround is known.
- If you correct the class of a reply to one that has an effect (an extension or a request for more information), the correction applies nothing: the task names it and you have to act by hand. No workaround is known.
- When you correct an extension reply away, a reminder that was already sent stays dated from the extended date. No workaround has been checked: check the dates of that case yourself.
- The test suite does not complete on macOS (all three macOS jobs hung in the unit-test step, CI run 49437382802). macOS is unsupported for now. Ubuntu and Windows pass on Python 3.11, 3.12 and 3.13.
- Never run by anyone: a real SMTP server or mailbox, the live EDAA page, `adchoices --automated`, scheduler setup outside temporary homes, POSIX file modes locally, the legal quotes against the official texts, a native read of `README.pt.md`.

## [0.3.0] — 2026-12-11 (pre-release)

Fixes for the known issues below are in 0.3.1.

Repository commit: the one tagged `v0.3.0`. Engine: product build `56a3e2a`.

**Pre-release. Not for use with a real mailbox yet.** Reviews found the defects listed below, including a reminder that can go out wrongly and a complaint pack that can open early.

### Added
- **The agent sees no broker text.** One module (`brokerrights/agentview.py`) is the only door: when `BR_AGENT` is set, or stdin or stdout is not a terminal, command output and task payloads carry no excerpt, subject, link, hostname or file name from a broker reply. This replaces the 0.2.x "untrusted text" wrapping as the first layer.
- `cases resume` and a stored pause per case, so a scope pause is visible and reversible (migration 0006).
- `db repair-dangling` (human-only): repairs only what blocks the receipts-table migration, after a backup.
- A hash-chained `scheduler_setup` receipt: the send proof is checked against it (migration 0007). Health finding H022 names the fix after a restore.
- An automated model test that runs more than 3000 random sequences of dates, replies and stages against stated invariants, part of the normal suite.

### Changed
- **Dry runs run on a throwaway copy of the database.** After a dry run the outbox holds exactly that run's letters; stale copies are swept (only sentinel-marked ones, never through junctions); a copy that cannot be removed is an error exit.
- **One deadline outcome function.** Scope pauses never move a statutory date; a missed deadline stays missed; an extension cancels reminders; replies are attributed per request; a refused reply in time closes as met.
- **One case-is-open check and one close routine; one guarded stage setter.** Nothing is sent on a closed case, and closed stages are not reopened.
- Send gate: silence letters go only after the valid date plus grace; a released draft does not follow a changed recipient.
- Scope: nothing is sent outside the consented scope; open cases are paused, not cancelled, when scope changes.
- `receipts export` is now human-only. `brokers disable` is agent-allowed only for a broker with no open case.
- Scheduler: the documentation no longer claims the mail password is kept apart on Windows; Task Scheduler and cron have no per-task secret (see `reference/SAFETY.md` section 8).
- The repository now uses LF line endings for every text file (`.gitattributes`).
- `SKILL.md`: the `incidents list` annotation from 0.2.1 is gone, because the agent no longer sees broker text.

### Fixed
- Spoofed message ids, extension dates, a complaint text for a refused reply during a pause, and about thirty smaller findings from the build's own review rounds.

### Known issues
- **CI is red on Linux and Windows for this version** (the macOS jobs gave no result: they were cancelled or had not finished). One test (`test_fix73_a_late_access_reply_does_not_answer_the_erasure_request`) fails on machines whose clock is set to UTC, as the CI runners are. The fault is in the test: it uses a stale copy of the request whose send time depends on the machine's time zone, so on UTC the reply and the letter get the same timestamp. The engine rule (a reply must arrive strictly after the letter left) is as intended. A corrected test follows in the next version. This diagnosis was made on Windows and has not yet been confirmed by a green run on a UTC machine.
- When an objection letter was sent between the access request and its reminder, and the broker then sends data without a reference, the complaint text can still say that no substantive reply was recorded.
- On a computer whose clock is west of UTC (for example the Azores), a complaint text can show a deadline date one day early.
- If an accepted extension is followed by a pause for more information, the follow-up window can be cancelled and nothing follows the case up after the new date.
- After a timely extension notice, a later 'address moved' reply can make the tool send a reminder that wrongly says the legal deadline has ended, and open a complaint pack before the extended date. Fixed in the next version.
- The send gate cancels an erasure letter the person released by hand if late data arrives for the access request.
- The send gate cancels for good an erasure letter that a temporary mailbox failure delayed.
- On a closed case, `complaint mark-filed` is refused, so a really filed complaint cannot be recorded.
- `cases close` is refused on a case with a filed complaint, so one health warning (H024) never clears.
- A reply without a reference, arriving before the erasure letter, can mark the erasure deadline as met.
- Data sent in reply to the reminder plans no erasure; the case stalls.
- A note-only stage change can build a second "other" complaint pack.
- After a reminder was sent, an extension reviewed late leaves the case with no follow-up.
- A silence-planned erasure is cancelled for good when data arrives late.
- The automated model test is weak: it rarely reaches the filed-complaint, extension and gate-cancel states.
- Never run by anyone: a real SMTP server or mailbox, the live EDAA page, `adchoices --automated`, scheduler setup outside test homes, POSIX file-mode tests, legal quotes against official sources, a native read of `README.pt.md`.

## [0.2.1] — 2026-12-10

Repository commit `4958eee`. Engine: product build `2d8d0b4`, unchanged from 0.2.0.

### Added
- **Known issues in this version** block in the README (English and Portuguese).

### Changed
- `docs/PIPELINE.md`: the consent sentence no longer promises a broker count; `incidents list` is marked person-only.
- `SKILL.md`: `incidents list` is annotated "do NOT run it in this version".

### Fixed
- CI: Windows jobs failed on `test_legal_register_is_generated_and_checked` because the runner checked files out with CRLF; the workflow now keeps LF.

### Known issues
- An agent can still read broker text through `incidents list --json`; only an instruction in `SKILL.md` and `PIPELINE.md` says not to.
- Follow-ups to a case that is already open can reach brokers outside the scope the consent screen shows.
- Overlapping scope pauses can miscount a statutory deadline.

## [0.2.0] — 2026-12-09

Repository commit `3ee29a8`. Engine: product build `2d8d0b4`.

### Added
- **Broker groups** in `[scope]`: `eu` always on, `international` optional (GB, CH), an `only` list; brokers with no country stay out until `brokers include <id> --country <CC>` (167 eu, 83 international, 1,008 unclassified).
- **Draft-only erasure** (`draft_erasure_on_silence`) and `cases release-erasure`, which sends exactly the draft the person read.
- **`adchoices`**: a guided, human-only step for the advertising-cookie opt-out in one browser. Not a GDPR erasure.
- **`scheduler-setup`** (human-only): writes the scheduler token file and prints the task line; registers nothing.
- House-style files: `README.pt.md`, `DISCLAIMER.md`, `SECURITY.md`, `CONTRIBUTING.md`, a logo, issue templates, `FUNDING.yml`, and a CI workflow (offline checks only).
- `SKILL.md` frontmatter keys `license` and `homepage`.

### Changed
- `LICENSE` holder is now Mowei (https://mowei.pt). `NOTICE.md` and `LICENSES/` are unchanged.
- `SKILL.md` puts `BR_AGENT=1` on every command; redaction, reply-link and attachment-rule fixes from the build.

### Known issues
- The three issues listed under 0.2.1, found by a second-model review after this version was published.
- CI failed on Windows (line endings); fixed in 0.2.1.

## [0.1.1] — 2026-12-09

Repository commit `f5bb659`. Engine: product build `09df302`, unchanged from 0.1.0.

### Changed
- `docs/PIPELINE.md` hardened after an adversarial review by a second model: the agent flag on every command with a check that it took effect, no opening of drafts or samples, refusal text and health fixes addressed to the person, `data.exit_code` of `report last`, `python3` / `py` fallback, `--home` hand-off, a Windows scheduler caveat, approval covers all letter kinds in a language.
- README: the agent note comes first; SAFETY wording on the injection detector.

### Known issues
- Engine issues the review found and this version still had: with the agent flag unset, `subject list` printed name and emails; the refusal message read as "unset BR_AGENT"; `consent` printed the person's name and emails before the human gate; a long broker excerpt could lose its closing `<<END UNTRUSTED>>` marker; `samples` rendered only the access letter per language.

## [0.1.0] — 2026-12-09

Repository commit `2faebd8`. Engine: product build `09df302`.

### Added
- First public release: the `brokerrights` package (standard library only) and the `eu-broker-rights` skill; Art. 15 access, Art. 17 erasure and Art. 21 objection letters in PT, EN, DE, ES, FR, IT and NL; deadline tracking and one reminder; hash-chained receipts; complaint packs for the person to file; a packaged list of 1,258 broker records under MIT and CC0 only (`NOTICE.md`); `docs/PIPELINE.md` for local models.

### Known issues
- Everything listed under 0.1.1, plus the documentation gaps fixed there.
