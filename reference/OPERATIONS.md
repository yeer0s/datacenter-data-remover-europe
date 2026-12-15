# Operations

## Contents

1. First-run checklist
2. A dedicated mailbox
3. App passwords
4. What each folder in `$BR_HOME` holds
5. The EDAA opt-out hub
6. How to file a complaint with the pack
7. Drafted erasure letters (`draft_erasure_on_silence`)
8. Limiting the run: `[scope] only` and `[scope] international`
9. Who can reach the mail password
10. Known limits

## 1. First-run checklist

Owner decisions that shape this checklist are in `reference/DECISIONS.md`.

The human does these steps, in order, in a terminal where `BR_AGENT` is not set.

1. `python -m brokerrights init`. This creates `$BR_HOME` (default `~/.brokerrights`), `config.toml`, `safety.toml` and the database, and loads the packaged broker list.
2. Edit `config.toml`:
   - set `[mail] from_address`, the SMTP and IMAP hosts and users (the shipped values are placeholders on `example.org`; a send is refused while they stay);
   - set `[mail] trusted_authserv_id` to your provider's authserv-id (the first word of the `Authentication-Results` header on a received mail). While it is empty, no reply can pass sender authentication and every reply goes to human review (health code H019);
   - set `[routine] inbound = "imap"` so the program reads the mailbox. Keep `"maildrop"` only if you will drop `.eml` files into `inbox-drop/` by hand; with `maildrop` the program sees no replies you do not drop (health code H020).
3. `python -m brokerrights subject add --label me --name "Full Name" --country PT --email you@your-domain.example` (human-only).
4. `python -m brokerrights auto --json`: a dry run. It writes `.eml` files to `outbox/` and sends nothing. Read them. A dry run (and `--offline`) changes no setting, task or consent: it never closes a draft task, whatever the settings say. It writes only the run log row, `reports/`, `outbox/`, the log, the `pages/` views and the simulation of the send step (drafted letters, their `dry-run` messages and receipts, the follow-up dates the time step moves, the daily-backup stamp). `tests/test_wp26_dry_purity.py` lists these exclusions and proves nothing else changes.

A dry run works in a temporary copy of the home (a `br-dry-*` folder in the system temp area) and deletes it at the end. If the process is killed in the middle, that copy stays. The next dry run start sweeps such leftovers: only real folders named `br-dry-*` in the temp area that were last changed more than a day ago (a younger one may belong to a run still going); read-only receipt files are made writable first, and a failed sweep never stops the run. Nothing else in the temp area is touched.
5. `python -m brokerrights samples`: renders each letter template for you to read.
6. `python -m brokerrights samples approve --lang en`, and one `--lang xx` for each other language that someone who reads it has checked. A language that is not approved is never sent.
7. `python -m brokerrights consent`: shows what will be sent, to how many brokers, with which caps, and asks you to type `SEND <n>`. Any later change to `safety.toml` blocks sending until you consent again.
8. The first `python -m brokerrights auto --send` is run by the human, in a terminal without `BR_AGENT`, with the password set for that one command. Watch what it does.

The numbered steps are run by the person, in a terminal, without `BR_AGENT`. When an agent runs a command from this file, it puts `BR_AGENT=1` in front of that command, on the same line (PowerShell: `$env:BR_AGENT='1'; ...`).
9. `python -m brokerrights scheduler-setup` (human-only; type `INSTALL SCHEDULER`) writes a random token to `$BR_HOME/scheduler.token`, records its SHA-256 in a hash-chained `scheduler_setup` receipt, and prints the task line with `BR_HOME` and `BR_SCHEDULER_TOKEN_FILE=<path>` added (or a wrapper `.cmd` when the Windows line would pass 261 characters). It does not register anything: you register the printed line yourself in step 10. Run it again to rotate: after the typed phrase it replaces the token and records a new receipt (the old token stops working), and you update the task line. A real send passes only for a person at a terminal, or for the scheduled task whose `BR_SCHEDULER_TOKEN_FILE` names the file that matches the hash in the latest receipt; `status` shows which as `send_proof` (`person`, `scheduler` or `none`) and "scheduler proof set up on <date>". The proof stops accidental sends and an agent that follows its instructions; it is not a wall against a process running as you. Keep `BR_SMTP_PASSWORD` out of your login shell and the agent's environment: set it only for the scheduled task or one command. The agent never sets `BR_SCHEDULER_TOKEN_FILE`, and under `BR_AGENT` it never counts.
10. Create the scheduler task from the line step 9 printed (see Scheduling in `SKILL.md`). The printed line does not set the password, and Task Scheduler has no per-task environment: on Windows the password sits in a user-wide variable (every program running as you, an agent included, inherits it) or in a wrapper file your account can read. This tool cannot prevent that; see section 9. Do not put the password in your login shell.

## 2. A dedicated mailbox

Use a mailbox made for this. Brokers reply to it, the replies are untrusted text, and the program stores and reads them. Do not use the mailbox you use for banking or work. An agent never sees what a broker wrote: read replies in that mailbox, or run `python -m brokerrights cases show <ref> --reply` at a terminal to see the real text and links marked as untrusted.

With a dedicated mailbox, check the identifier mailboxes for broker replies before filing a complaint. Letters invite replies to the subject's own addresses too, and the program does not read those. A reply may sit there that would change the facts of a complaint.

## 3. App passwords

Gmail and Fastmail style providers need an app password (a password made for one program, with two-step login kept on for the account). Create one for this tool and give it only to the account that runs the scheduler task (section 9). Outlook is not supported: its mail login does not accept this program's plain SMTP and IMAP password login.

## 4. What each folder in `$BR_HOME` holds

| Path | Holds |
|---|---|
| `brokerrights.db` | the database: subjects, brokers, requests, cases, tasks, receipts index |
| `config.toml` | mail and routine settings (human edits) |
| `safety.toml` | caps and ceilings (human edits; the program never rewrites it) |
| `receipts/` | write-once evidence files, each hash-chained |
| `outbox/` | `.eml` files a dry run planned |
| `pages/` | the generated pages: forms and lookup URLs for a human to check by hand |
| `reports/` | run reports, `brokerrights.log` (rotating) and the scheduler's log |
| `complaints/` | complaint packs |
| `backups/` | database backups, taken before each migration |
| `upstream/` | copies of broker-list sources used by `refresh` |
| `inbox-drop/` | `.eml` files dropped by hand when `inbound = "maildrop"` |
| `KILL` | present means every external action is paused |
| `run.lock` | present while a run is active |

Keep the home folder on an encrypted disk (health code H016).

## 5. The EDAA opt-out hub

For online behavioural advertising there is a one-stop opt-out hub run by the European Digital Advertising Alliance: `youronlinechoices.eu`. It is listed in the glamrock data-brokers list (licence CC0) and credited in `NOTICE.md`. It does not replace the GDPR letters: it covers advertising cookies, not the data a broker already holds.

The `adchoices` command is the separate, human-only step for it. The opt-out is a preference cookie in the browser used for it, so it is not part of `auto`, not a request, and not counted in caps, reports or broker statistics; no broker is contacted. In the run report, `receipts.rows` counts only the receipts of requests; `receipts.chain_rows` counts the whole chain (the adchoices receipt included) and is the count that belongs to `receipts.head`.

- `python -m brokerrights adchoices` (guided, the default) opens the page `https://www.youronlinechoices.com/pt/your-ad-choices` in your browser and prints the steps: press "Rejeitar" on the cookie banner, press "Desactivar todas as empresas", wait for the companies to turn off, check that none shows an error. Then type `OPT-OUT DONE`. One receipt is stored: "done by the person, not checked".
- `python -m brokerrights adchoices --automated --profile-dir DIR [--browser chrome|edge]` drives your own browser profile so the cookie lands in the browser you use. It needs the optional Playwright library and an installed Chrome or Edge, and the browser must be closed (a profile in use is locked). It never installs anything. If the library, the browser or the profile folder is missing or locked, it says what is missing and falls back to guided. It stops at once if a CAPTCHA or bot check shows up. It loads the page once and presses the all-off button once, then reads each company's final state (`off`, `still_on`, `problem`) and stores one receipt with the counts and the names that are not off. It waits (up to 60 seconds) until every company is final: a company still loading counts as not final. A company that shows an error counts as a problem once it stops loading. It does not press the page's "Retry all failed".
- `python -m brokerrights adchoices status` shows the last run and the date six months later. `health` shows code H021 only when a receipt exists and is older than 6 months.

Limits, printed on every run: interest-based adverts only; this browser on this device only; clearing cookies undoes it; blocking third-party cookies can make it fail; it is not an erasure request.

## 6. How to file a complaint with the pack

1. A complaint pack is prepared for a case where a controller refused, stayed silent past the deadline, or answered wrongly. See it with `python -m brokerrights complaint list` and `complaint show REF`.
2. The pack folder in `complaints/` holds the letter to the authority, the case timeline and copies of the receipts. Read it. Check the identifier mailboxes for replies first (section 2).
3. Open the authority's page (the pack names it, from `data/authorities.json`) and file there, in the authority's own form or by its own address. The program never files.
4. Keep the authority's reference number, then run `python -m brokerrights complaint mark-filed REF --authority-ref TEXT` (human-only).

## 7. Drafted erasure letters (`draft_erasure_on_silence`)

When a broker stays silent after the reminder, the erasure letter normally goes out with the next `auto --send`, before you have seen it. The setting `[routine] draft_erasure_on_silence` (default `false`) changes that: with `true` the letter is written to `outbox/drafts/<case-ref>.eml` and nothing is queued.

- The setting is part of your consent. Turning it on or off makes the old consent stop matching; run `consent` again. **Upgrading from a version without this setting also voids every existing consent**, because the setting is now part of the consent hash: after the upgrade `auto --send` refuses until the person runs `consent` again. The consent screen shows it as "unseen erasure letters: sent automatically" or "drafted for you to release".
- A draft opens a task of kind `erasure_draft`. `tasks list` shows its close command: `cases release-erasure <case-ref>` sends the draft; `tasks done <id> --outcome discarded` throws it away and queues nothing. Any other outcome is refused.
- `python -m brokerrights cases release-erasure <case-ref>` (human-only) checks that the letter it queues matches the draft you read (the same recipient, the same reference, for example `BR-ABCDEFGH-03`, and the same text) and queues nothing otherwise. The queued request is rendered again when `auto --send` sends it, so the draft file is not the sent file: if the broker's address stops being active or the template changes between the release and the send, the letter goes to the broker's other active address. If the text, the subject or the language changed, the send refuses: nothing is sent, the request is cancelled and the draft task is open again with a note, so a released letter is never silently redrafted. Read the new draft and run `release-erasure` again. The date and the Message-ID may differ from the draft. The sent letter is saved in `outbox/` and its receipt; compare it with the draft there. The next `auto --send` sends it. It prints "erasure letter queued" only when a letter was planned; if one already exists it says "nothing new was queued".
- If the broker's address, the template or the case's reference sequence changed after the draft was written, release refuses and queues nothing. It closes the old task, writes a new draft and opens a new task. Read the new draft, then run `release-erasure` again. The subject line and the letter's language are part of the check; the letter's date is not, so a draft released on a later day is still the same letter.
- The draft is written in the broker's language only when you approved the samples for it; otherwise it is written in EN and the task says "drafted in EN because <lang> samples are not approved". Release queues that same language.
- If you turn `draft_erasure_on_silence` off while a draft task is open, the next run closes the task with the note "setting turned off; draft discarded" and queues nothing; `release-erasure` for that case then refuses with the same note.

Closed cases send nothing (one rule for every draft and send selector): a case in any `closed_*` stage or in `complaint_filed` is closed for sending. `complaint_filed` counts as closed on purpose: once a complaint is filed, nothing automatic goes to a broker. Every path that closes a case (`cases close`, a `no_data` or "erased" reply, `complaint mark-filed`, a form marked not possible) cancels its planned, drafted and failed requests, including a released erasure draft. A send never changes the stage of a closed case. FIX85: health uses the same open-case predicate, so a filed case raises neither H023 nor H024; a person may still run `cases close REF --reason TEXT` on a `complaint_filed` case (it becomes `closed_by_human` and a receipt records it), while a `closed_*` case never moves.

## 8. Limiting the run: `[scope] only` and `[scope] international`

Both settings are in `config.toml`, section `[scope]`, and both are part of your consent: change one, then run `consent` again.

- `only = ["<broker id>", ...]` narrows `auto` to exactly those brokers. An id that does not exist, or that is switched off or excluded, is named in a warning of every run, and new requests to it are skipped; the other brokers in the list and every other case carry on (`consent` still refuses). The ids come from `python -m brokerrights brokers list`.
- `international = true` (default `false`) adds the brokers whose country is outside the EU/EEA (for example the UK and Switzerland). Their letters carry the sentence "to the extent that Regulation (EU) 2016/679 applies"; letters to `eu` group brokers, including those with no country but an EU region in the source list, do not. Brokers with no country and no EU region stay `unclassified` and out; classify one with `brokers include <id> --country <CC>`.
- `python -m brokerrights auto --offline` prints one line with the counts, for example `scope: eu=158 international=off(42 excluded) unclassified=13 excluded; not in only: 0`.
- Drafted erasure letters and `cases release-erasure` are in section 7.
- To work in batches, set `max_new_requests_per_day` in `safety.toml` (see `SAFETY.md`, section 2), not a rotating `only`: changing `only` pauses the cases of the brokers it drops, so the first batch would be paused. A first real run pauses nothing, because no case is open yet.
- Nothing is ever sent to a broker outside the scope or switched off, for a new request, a reminder or an erasure letter. A case that is already open is paused, not cancelled: the next real run marks it paused and lists it with the case reference, the broker id and the way out ("to resume: put the broker back in scope or run `cases resume <ref>`; to close: `cases close <ref> --reason TEXT`"). A `cases resume` while the broker is still out of scope is paused again on the next run. A paused case fires no reminder or escalation and its unsent letters are held, not cancelled. When the broker is back in scope and switched on, the next real run resumes the case and moves its follow-up dates forward by the days it was paused. A dry run (`auto` without `--send`, or `--offline`) only says which cases would be paused and writes nothing. `brokers disable` of a broker with an open case needs a person at a terminal; `consent` lists the open cases a narrower `only` or `international = false` would pause.

## 9. Who can reach the mail password

On Windows and with cron, a program running as you can reach the mail password. Task Scheduler and cron give a task no environment of its own, so the password sits in a user-wide variable, a wrapper file or the crontab, and every program running as you can read those. This tool cannot prevent that.

Keeping the password out of any agent's environment (not set user-wide, and not in a file the agent is told about) is the person's job.

A separate operating-system account is possible in principle, but it is NOT documented or tested here: the database is in WAL mode, so even `status` needs write access to `BR_HOME`, and the person's own human-only commands and the agent's dry runs need access to it too. No recipe is published until it has been tried end to end.

## 10. Known limits

- Restoring an old backup, moving `BR_HOME`, or upgrading from a FIX28/FIX29 set-up leaves the send proof at `none` until you run `python -m brokerrights scheduler-setup` again; health finding H022 names the fix.
- A receipt row written by hand into the database passes the proof; see `SAFETY.md`, section 8.
- A home written by the unpublished 9a48e5a build and mid-case in a readdress chain would not replay: that build keyed silence incidents by the reminder ref, later builds by the chain root, and no migration rewrites old keys. No published release wrote such a home, so nothing is migrated; the existence checks stay.
- Open item (m6, cosmetic): when an extension reopens the reminder window, the old missed window row is dated open again instead of a new window being created, and the stage reason of a case that already has its erasure letter queued can still read `silence_access`. No letter, date or complaint pack depends on either; it is recorded here, not fixed.

## A dismissed ID-demand task (FIX68)

When a broker asks for ID, the response deadline is paused until the `more_info` task is **done** (`tasks done`) or an ID reply has been sent. A task you **dismiss** does not resume the deadline, on purpose: dismissing says "I will not do this", and the program must not restart a legal clock on a guess. The deadline then stays paused with nothing waiting, and H023 cannot see it, because it still has an open deadline. Decision: the program does not resume it; health finding H024 names every such deadline instead. What works today: the ID reply the program plans on its own is sent (that restarts the clock), or you close the case with `cases close REF --reason TEXT`. A dismissed task cannot be reopened (`tasks done` refuses it) and the program does not create a new `more_info` task, so there is no task to finish after a dismissal. FIX74: a `more_info` task answers only the pause it was opened for (the task records that pause's start date), so a task you finished for an earlier pause never restarts a later one. A letter that failed with a temporary error (`tempfail`) and still has retries left counts as waiting, for the restart and for H024; once the retries are used up it no longer does. A refusal that arrives during a pause is still compared with the due date from before the pause: it is not treated as in time on the strength of the suspended clock. That is safe on purpose: the deadline stays open and is told as `paused`, the refusal still escalates the case, and the date is never moved on a guess.

## Which request a reply answers (FIX73)

A reply answers one request, never the whole case. The program attributes it by reference first: the In-Reply-To chain recorded at ingest links the reply to one request, and a reminder counts as part of the letter it follows. A reply with no such link is attributed by date window: it answers the request that was sent before it and whose next request of the case (outside its own reminder chain) was sent after it. So a late reply to the access request never marks the erasure deadline met and never cancels the erasure reminder, and the complaint says for each request separately whether a reply came in time, late or not at all.

**Closed cases and readdress letters (FIX83).** A closed case (any `closed_*` stage, or `complaint_filed`) gets no new task, no moved deadline and no planned letter: one check, `drafting.case_id_is_open`, is used by every place that creates one. A `new_address` task you finish on a closed case is refused (dismiss it instead), and a `not_sent` answer on a closed case cancels the letter instead of re-queuing it. The send step runs the silence gate before the recipient check, so an obsolete letter never opens a `new_address` task. A `readdress` letter inherits the gate of its parent: when the parent is a reminder (a letter that exists because of silence) the readdress goes only when that reminder would go, and is cancelled when the original request was answered; a readdress of any other letter is not held.

## A letter the broker's mailbox keeps refusing (FIX89)

A letter that fails with a temporary error (`tempfail`, for example 451) is tried again on each run, up to three attempts. When the third attempt fails too, nothing retries it any more, so the program opens a `dead_address` task for that case (task key: the letter's reference). Without it the case would have no deadline, no letter and no task, and only health finding H023 would notice. Work it like any other `dead_address` task: fix the address (`tasks done`) or dismiss it with a reason.

## The model test: two tiers (FIX77, FIX88, FIX89)

`tests/model_invariants.py` plays random sequences of events (runs, time, replies, reviews, human acts, a mailbox going down) against a temporary copy of the product and checks invariants I1 to I19, the human-act rules R1 to R5 and the commutation check C1 after every step. Since FIX97 the suite tier is strict: it runs the round-14 model (`run(round14=True)`) over the seed ranges 1..40, 1001..1040, 2001..2040, 3001..3040 and 4001..4040 (depth 12) and finds no violation there; any violation fails the test. That is a statement about those ranges only; the long tier runs other seeds. The round-14 model adds C1 (a late review and a review on arrival must leave the same open obligations, except for letters already sent), I13 to I17 (one erasure letter per chain, the stage against its letters), I18 (a data reply must count for the request it answers), I19 (closing a case must not turn a missed deadline into a cancelled one), R5 (an unexpected exit code or step error from a run is a violation) and the R2 check that an illegal human act the product accepts is a violation. The review's scenarios (`ROUND14_FINDINGS`, `ROUND14_PART2`) are fixed sequences that must not fire. Since FIX106 the same strict run also judges the round-15 checks I20 to I23 (a reminder window read like the reply that answers it, one release of a held erasure letter that queues something, no letter planned on a closed case, the stage of a case whose erasure letter went out) in every random sequence, and the seven fixed `ROUND15_FINDINGS` sequences must not fire. When the two runs of a commutation pair sent different letters, they are compared on the access-silence pack only, and only when the late review is a substantive reply (data_provided, refused, no_data, erasure_confirmed; an extension notice moves a date, so the letters it leaves behind legitimately differ). Since FIX109 the product withdraws the ready silence pack for every one of those classes, and since FIX111 the random tier judges the compare for all of them, together with I24 and I25 (a round-16 run: `run(round16=True)`, which the suite tier uses); the twelve `ROUND16_FINDINGS` stay as fixed sequences that must not fire. Seed ranges actually run with this model (FIX106): the five suite-tier ranges above, and, as long-tier runs, 1..60 and 5001..5100 (depth 12). On a 24-worker machine the suite tier takes about 95 seconds (76 s for the 200 sequences, 18 s for the mutation check; the default is `min(24, cpu_count)`); the figure on 2 workers (`BR_MODEL_WORKERS=2`) was last measured before FIX97 at about 105 seconds and has not been measured since.

- **Suite tier**, part of `python -m unittest discover -s tests -t .`: 200 sequences of up to 12 steps, the fixed regression sequences, the refusal and reach checks, and `tools/mutate_check.py` (thirty product mutations, each must be killed). It prints its measured wall-clock at the end and stays under about three minutes on a many-core machine (`python -m unittest tests.test_wp27_model`).
- **Long tier**, a separate command, never part of discover: `python tests/model_invariants.py --seeds 3000 --base-seed N` (change `N` for a new range). It prints a progress line every 20 sequences, then the summary; add `--report` for the findings and the reach statistics. It takes tens of minutes.
- `python tools/mutate_check.py` breaks the product thirty ways on a temporary copy (never the real files) and exits 1 if any break is not caught by its named test.
