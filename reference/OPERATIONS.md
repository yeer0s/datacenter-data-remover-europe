# Operations

## Contents

1. First-run checklist
2. A dedicated mailbox
3. App passwords
4. What each folder in `$BR_HOME` holds
5. The EDAA opt-out hub
6. How to file a complaint with the pack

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
9. Create the scheduler task (see Scheduling in `SKILL.md`). The password is held by that task only, never by the login shell the agent inherits.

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

## 6. How to file a complaint with the pack

1. A complaint pack is prepared for a case where a controller refused, stayed silent past the deadline, or answered wrongly. See it with `python -m brokerrights complaint list` and `complaint show REF`.
2. The pack folder in `complaints/` holds the letter to the authority, the case timeline and copies of the receipts. Read it. Check the identifier mailboxes for replies first (section 2).
3. Open the authority's page (the pack names it, from `data/authorities.json`) and file there, in the authority's own form or by its own address. The program never files.
4. Keep the authority's reference number, then run `python -m brokerrights complaint mark-filed REF --authority-ref TEXT` (human-only).
