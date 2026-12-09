# Operations

## Contents

1. First-run checklist
2. A dedicated mailbox
3. App passwords
4. What each folder in `$BR_HOME` holds
5. The EDAA opt-out hub
6. How to file a complaint with the pack
7. Drafted erasure letters (`draft_erasure_on_silence`)

## 1. First-run checklist

Owner decisions that shape this checklist are in `reference/DECISIONS.md`.

The human does these steps, in order, in a terminal where `BR_AGENT` is not set.

1. `python -m brokerrights init`. This creates `$BR_HOME` (default `~/.brokerrights`), `config.toml`, `safety.toml` and the database, and loads the packaged broker list.
2. Edit `config.toml`:
   - set `[mail] from_address`, the SMTP and IMAP hosts and users (the shipped values are placeholders on `example.org`; a send is refused while they stay);
   - set `[mail] trusted_authserv_id` to your provider's authserv-id (the first word of the `Authentication-Results` header on a received mail). While it is empty, no reply can pass sender authentication and every reply goes to human review (health code H019);
   - set `[routine] inbound = "imap"` so the program reads the mailbox. Keep `"maildrop"` only if you will drop `.eml` files into `inbox-drop/` by hand; with `maildrop` the program sees no replies you do not drop (health code H020).
3. `python -m brokerrights subject add --label me --name "Full Name" --country PT --email you@your-domain.example` (human-only).
4. `python -m brokerrights auto --json`: a dry run. It writes `.eml` files to `outbox/` and sends nothing. Read them.
5. `python -m brokerrights samples`: renders each letter template for you to read.
6. `python -m brokerrights samples approve --lang en`, and one `--lang xx` for each other language that someone who reads it has checked. A language that is not approved is never sent.
7. `python -m brokerrights consent`: shows what will be sent, to how many brokers, with which caps, and asks you to type `SEND <n>`. Any later change to `safety.toml` blocks sending until you consent again.
8. The first `python -m brokerrights auto --send` is run by the human, in a terminal without `BR_AGENT`, with the password set for that one command. Watch what it does.

The numbered steps are run by the person, in a terminal, without `BR_AGENT`. When an agent runs a command from this file, it puts `BR_AGENT=1` in front of that command, on the same line (PowerShell: `$env:BR_AGENT='1'; ...`).
9. Create the scheduler task (see Scheduling in `SKILL.md`). The password is held by that task only, never by the login shell the agent inherits.
10. `python -m brokerrights scheduler-setup` (human-only; type `INSTALL SCHEDULER`) writes a random token to `$BR_HOME/scheduler.token` (and its SHA-256 to `scheduler.token.sha256`) and prints the task line with `BR_SCHEDULER_TOKEN_FILE=<path>` added. It does not register anything: you register the printed line yourself. Run it again to rotate: after the typed phrase it replaces the token and the hash, and you update the task line. A real send passes only for a person at a terminal, or for the scheduled task whose `BR_SCHEDULER_TOKEN_FILE` names the file that matches the stored hash; `status` shows which as `send_proof` (`person`, `scheduler` or `none`). The agent never sets `BR_SCHEDULER_TOKEN_FILE`, and under `BR_AGENT` it never counts.

## 2. A dedicated mailbox

Use a mailbox made for this. Brokers reply to it, the replies are untrusted text, and the program stores and reads them. Do not use the mailbox you use for banking or work.

With a dedicated mailbox, check the identifier mailboxes for broker replies before filing a complaint. Letters invite replies to the subject's own addresses too, and the program does not read those. A reply may sit there that would change the facts of a complaint.

## 3. App passwords

Gmail and Fastmail style providers need an app password (a password made for one program, with two-step login kept on for the account). Create one for this tool and give it only to the scheduler task. Outlook is not supported: its mail login does not accept this program's plain SMTP and IMAP password login.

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

The `adchoices` command is the separate, human-only step for it. The opt-out is a preference cookie in the browser used for it, so it is not part of `auto`, not a request, and not counted in caps, reports or broker statistics; no broker is contacted.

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

- The setting is part of your consent. Turning it on or off makes the old consent stop matching; run `consent` again. The consent screen shows it as "unseen erasure letters: sent automatically" or "drafted for you to release".
- A draft opens a task of kind `erasure_draft`. `tasks list` shows its close command: `cases release-erasure <case-ref>` sends the draft; `tasks done <id> --outcome discarded` throws it away and queues nothing. Any other outcome is refused.
- `python -m brokerrights cases release-erasure <case-ref>` (human-only) queues exactly the letter you read: the same recipient, the same reference (for example `BR-ABCDEFGH-03`, as written in the draft) and the same text. The next `auto --send` sends it. It prints "erasure letter queued" only when a letter was planned; if one already exists it says "nothing new was queued".
- If the broker's address, the template or the case's reference sequence changed after the draft was written, release refuses and queues nothing. It closes the old task, writes a new draft and opens a new task. Read the new draft, then run `release-erasure` again. The letter's date is not part of this check, so a draft released on a later day is still the same letter.

## 8. Limiting the run: `[scope] only` and `[scope] international`

Both settings are in `config.toml`, section `[scope]`, and both are part of your consent: change one, then run `consent` again.

- `only = ["<broker id>", ...]` narrows `auto` to exactly those brokers. An id that does not exist, or that is switched off or excluded, makes `auto` stop with an error that names it (and `consent` refuses). The ids come from `python -m brokerrights brokers list`.
- `international = true` (default `false`) adds the brokers whose country is outside the EU/EEA (for example the UK and Switzerland). Their letters carry the sentence "to the extent that Regulation (EU) 2016/679 applies"; letters to `eu` group brokers, including those with no country but an EU region in the source list, do not. Brokers with no country and no EU region stay `unclassified` and out; classify one with `brokers include <id> --country <CC>`.
- `python -m brokerrights auto --offline` prints one line with the counts, for example `scope: eu=158 international=off(42 excluded) unclassified=13 excluded; not in only: 0`.
- Drafted erasure letters and `cases release-erasure` are in section 7.
