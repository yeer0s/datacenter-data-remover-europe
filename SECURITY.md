# Security & privacy

## The threat this project is designed against

A request to a data broker names you and your email addresses. The design assumption is that **your data stays on your machine** except for the letters you consented to send, from your own mailbox, to the brokers on the list.

## Guarantees, and how they are enforced

| Guarantee | Enforcement |
|---|---|
| Nothing is sent without your typed consent | `consent` is human-only and asks you to type `SEND <n>`; consent is tied to the hash of `safety.toml` and to your values, so a change voids it |
| An agent cannot send | `auto --send` refuses when `BR_AGENT` is set; the send function itself checks consent, approved language, the run lock and test mode |
| No dependencies | Python standard library only |
| No telemetry | There is none. The only network use is mail to brokers (SMTP, IMAP), and an optional broker-list refresh and DNS check that carry no personal data |
| Secrets stay out of files | The mail password is read from the environment of the scheduler task only, masked in logs, never accepted as an argument |
| Real sending needs proof | `scheduler-setup` (human-only) writes a random token file for the person's scheduled task; a real send passes only for a person at a terminal or for that task. Same-user file access is outside the threat model |
| Unseen erasure | With `draft_erasure_on_silence`, an erasure letter is only drafted; `cases release-erasure` (human-only) sends exactly the draft the person read |
| Caps | Per-day and per-broker send caps, a pause on bounce spikes, and a kill switch (`stop`), all in `safety.toml` |
| No ID, no attachments | Never sent: ID document, date of birth, postal address, phone, photo |
| Broker text is untrusted | Wrapped in `<<UNTRUSTED … <<END UNTRUSTED>>`; links are never opened; injection signs force human review |

Verify yourself:

```bash
python -m unittest discover -s tests -t .
python tools/leakcheck.py
python tools/e2e_dryrun.py
```

## What these checks do not stop

The gates stop mistakes, over-eager agents and instructions hidden in a broker's reply. **They are not a wall against a hostile process running as your own user**, which can unset flags, edit the database or read the password wherever you stored it. The one real separation is the mail password living only in the scheduler task's environment. Details: `reference/SAFETY.md`.

## Reporting a problem

Open an issue without personal data. For a vulnerability, open an issue that says only that you found one, with no details, and ask for a private channel.
