# Troubleshooting

## Contents

1. Health codes
2. Exit codes

## 1. Health codes

Run `python -m brokerrights health --json`. Each finding has a code, a severity and a fix. A fix that says set, restore, delete, run `consent`, run `samples approve` or edit a file is for the person to do; an agent reports it and does not apply it. (`brokers refresh` in some fix texts means the command `refresh`, which uses the network.)

| Code | Severity | What it means | What to do |
|---|---|---|---|
| H001 | error | the database failed its integrity check | restore the newest file in `backups/` (see `db check`) |
| H002 | error | the receipt chain is broken | tell the human; do not edit receipts; the first bad sequence number is in the message |
| H003 | error | `safety.toml` or `config.toml` is invalid, or a subject's values changed since consent | undo the change, or the human runs `consent` again |
| H004 | warn | a subject has no valid consent | the human runs `consent` before the first send |
| H005 | warn | a secret is present in an agent shell (names only), or `BR_SMTP_PASSWORD` is not set here | unset secrets in the agent's shell; only the scheduler task holds them |
| H006 | warn | the broker list is old or has no refresh date | run `refresh` |
| H007 | warn | no authority entry for a subject's country | add an authority entry before a complaint pack is needed |
| H008 | warn | too many in-scope broker addresses are dead | run `refresh`, work the `dead_address` tasks of a contact; a `dead_address` task about a letter the program could not send closes as usual while something else follows its case; only when it is refused, do as the H009 row says, see OPERATIONS "A letter the broker's mailbox keeps refusing" |
| H009 | warn | many human tasks are open | the human works `tasks list`; a `dead_address` task of a letter that never left is refused while nothing else follows its case: first work the other open tasks of that case (the refusal and `tasks list` name them; for example answering a `more_info` task lets its paused date run again); then let the next real run happen (`auto --send` or the scheduled daily run) after fixing what `health` shows stops a run before the follow-up step (H014, H004, H005, H015, H022, or an error finding), check that the latest run report names no failed step (H010 also warns when runs keep failing), and try the task again (wait for that run also when no other task was named: a task just worked can leave a complaint pack or a letter that only that run makes; a run without `--send` does not count); close the case only when the refusal itself names `cases close` (the program checks its own run records, R35; it never names it while it names another task, nor while it says the complaint pack the case is owed could not be built; no other sentence of the refusal is a signal to close, R37): then run `cases show REF`, write to the broker yourself, close the case with `cases close REF --reason TEXT` (a closed case cannot be opened again), then finish the task |
| H010 | warn | no successful `auto` run lately | check the scheduler task and the latest report |
| H011 | warn | low free disk space | free space (500 MB advised) |
| H012 | warn | the legal register's review date has passed, or it cannot be read | have it reviewed; restore `data/laws/eu-gdpr.json` |
| H013 | warn | `run.lock` is stale | the human runs `unlock` |
| H014 | info | `KILL` is present, sending is paused | find the cause; the human runs `resume` |
| H015 | warn | templates changed since the last sample review | `samples`, read them, the human runs `samples approve` |
| H016 | info | reminder to keep the home on an encrypted disk | turn on BitLocker, FileVault or LUKS |
| H017 | warn | actions left in `unknown`/`claimed`, or requests in `sending`/`send_unknown` | the next run turns crash leftovers into `send_unknown`; settle each through `tasks` |
| H018 | info | receipt files of cases closed over 36 months ago remain | the human may run `receipts purge --closed-before DATE` |
| H019 | warn | `trusted_authserv_id` is empty, so every reply goes to review | set it in `config.toml` |
| H020 | warn | `inbound` is `maildrop`; no mailbox is read | set `inbound = "imap"` and the IMAP keys |
| H021 | warn | the advertising opt-out was last run more than 6 months ago (never shown when it was never run) | the human runs `adchoices` again |
| H022 | warn | the last scheduled send was refused: no valid scheduler proof | the human runs `scheduler-setup`, updates the task line it prints (`BR_HOME`, `BR_SCHEDULER_TOKEN_FILE`) |
| H023 | warn | an open case has no open deadline, no pending request and no open human task, so nothing would ever follow it up (R42: a case in stage `new` counts too, for example one whose first letter was left `failed` without its `tempfail` mark by v0.3.1 to v0.4.1; a `new` case whose first letter the scope check cancelled does not count, because the run plans it again once the broker is back in scope) | run `cases show` on each such case; close it only if nothing is left to do, otherwise follow it yourself (no command re-opens a deadline); report it as a bug if it happened without your doing |
| H024 | warn | a response deadline is paused for an ID demand and no `more_info` task is open or done, no ID reply is waiting, so nothing will restart the clock | run `cases show` on the case; today these end it: an ID reply (`id_wall_reply`) that is sent for this pause, unless a `more_info` task of this pause was dismissed (R42e: then no ID reply ends it; R42: one that reached the broker before the pause began answered an earlier pause and does not end this one), a web form of that request that you submit (`tasks done` on its `web_form` task: the form opens a new date that runs; R43d: when the old date was later than a month from the form, the days it was paused up to the form are added to it), or closing the case with `cases close REF --reason TEXT`; if a `dead_address` task of the case is refused, close it only once that refusal names `cases close`. A case in `complaint_filed` is closed for health and never raises H023 or H024; `cases close` on it is allowed and recorded. `tasks done` on a dismissed task is refused, and the program creates no new `more_info` task, so there is no task to finish. R42b: in a home used with v0.3.1 to v0.4.1, a date that version restarted under a `more_info` task is paused again by v0.4.2 while the task is open; if you then dismiss the task, H024 names that date too. R43: in such a home, a web form's date that ran while only the request's ID answer was on its way (no `more_info` task) was NOT paused again by v0.4.2; v0.4.3 pauses it from the form's day on its first run, and restarts it when the ID answer reached the broker and a `more_info` task about the same letter that was open when the form was submitted is done (R43b; R43c: a task closed before the form, even on its day, does not count); if that ID answer is cancelled instead, or that task was dismissed, H024 names that date too |
| H025 | warn | R44: a response date that a pause or a web form changed waits for a person to confirm it, and no `confirm_date` task is open for it (it was dismissed, or no run has opened it yet); the message names each case and request. Until a person confirms, no reminder, erasure letter on silence or "no reply" complaint pack of that request is made or sent. A case with such a date never raises H023 | let the next real run happen (`python -m brokerrights auto --send` or the scheduled daily run): it opens the task again. Then `tasks list`, check the date with `cases show REF --reply` (the task explains how the date was worked out and how to work out the right one), and run yourself at a terminal `tasks done ID --outcome confirmed` if the date is right, or `tasks done ID --outcome corrected --date YYYY-MM-DD` with the right date. Dismissing the task confirms nothing: the next run opens it again |
| H026 | warn | R45 (rule 1): the program never re-sends a reminder or an erasure letter planned on silence to a new address by itself; it opens a `new_address` task for the person instead, and that task was dismissed. The message names each case and letter as `CASE (LETTER)`. Nothing else shows that the letter was not re-sent. An open `new_address` task for the same letter, or one opened after the dismissed task and done, ends the finding, and so does closing the case; a task of the same letter done before the dismissed one was opened does not (R46). Held cases are left to their hold task | run `python -m brokerrights cases show REF --reply` to check the new address. If you want the letter re-sent, write it yourself to that address from your own mailbox, quoting the letter's reference. When nothing is left to do for the case, close it with `python -m brokerrights cases close REF --reason TEXT` (a closed case cannot be opened again) |

The run report can also say `held REF: a more_info task of this request's pause is open` (R42b). A reminder, an erasure letter on silence or a "no reply" complaint pack of that request waits, because the broker asked for more information and your `more_info` task is still open: a home used with v0.3.1 to v0.4.1 restarted that date too early. Answer the broker, then `tasks done ID --outcome answered_by_human`; the date restarts from that day and nothing goes out before the new date has passed. The next run normally pauses the date again, and the report then says `the response date is paused` instead.

The run report can also say `held REF: the response date was changed by a pause or a web form and waits for a person to confirm it` (R44). A reminder, an erasure letter on silence or a "no reply" complaint pack of that request waits for your `confirm_date` task: `tasks done ID --outcome confirmed`, or `--outcome corrected --date YYYY-MM-DD`. A letter an older version planned or drafted stays held (not cancelled); after you confirm, a held reminder goes if the confirmed date plus the grace has already passed; otherwise it is cancelled and planned again once that date has passed. A new pause, web form or extension notice voids the confirmation and the next run asks again.

## 2. Exit codes

| Exit | Name | Meaning | What to do |
|---|---|---|---|
| 0 | OK | done | report the summary |
| 1 | unexpected error | something unforeseen, or a dry-run copy could not be removed (then always exit 1, whatever the run's own code; never 10, 20, 30, 40 or 50); the log in `reports/brokerrights.log` has the detail | report the error line |
| 2 | usage | wrong arguments, or a missing subject or option | report the error line, fix the command |
| 10 | human waiting | one or more tasks need a human | `tasks list --json`, tell the human |
| 20 | paused | `KILL` exists or a cap or bounce rate paused sending | `status --json`, tell the human why |
| 30 | not ready | a setup step is missing, or a human-only command refused an agent | tell the human which step |
| 40 | safety refusal | a safety rule stopped the action | stop, tell the human, run `health --json` |
| 50 | partial | some outcomes are unknown or a step failed | tell the human which |
