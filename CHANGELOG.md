# Changelog

All notable changes to Datacenter Data remover Europe. Versions follow [Semantic Versioning](https://semver.org/).

**Pre-1.0, and never run against a real broker.** Every version below was tested only against a fake local mail server. Nothing has been sent to a real data broker, the legal quotes were not compared with the official texts, and the Portuguese wording has not been read by a native speaker. Each entry lists the known issues that version had, as found by later reviews.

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
