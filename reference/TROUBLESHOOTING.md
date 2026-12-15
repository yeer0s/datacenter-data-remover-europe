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
| H008 | warn | too many in-scope broker addresses are dead | run `refresh`, work the `dead_address` tasks |
| H009 | warn | many human tasks are open | the human works `tasks list` |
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
| H023 | warn | an open case has no open deadline, no pending request and no open human task, so nothing would ever follow it up | run `cases show` on each such case; close it only if nothing is left to do, otherwise re-open its deadline; report it as a bug if it happened without your doing |
| H024 | warn | a response deadline is paused for an ID demand and no `more_info` task is open or done, no ID reply is waiting, so nothing will restart the clock | run `cases show` on the case; today only two things end it: an ID reply (`id_wall_reply`) that is sent, or closing the case with `cases close REF --reason TEXT`. A case in `complaint_filed` is closed for health and never raises H023 or H024; `cases close` on it is allowed and recorded. `tasks done` on a dismissed task is refused, and the program creates no new `more_info` task, so there is no task to finish |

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
