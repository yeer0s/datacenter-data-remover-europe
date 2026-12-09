# Datacenter Data remover Europe

**Exercise your GDPR rights against European data brokers, from your own mailbox, with a human holding every gate.** A local, offline-first Python tool (`brokerrights`, standard library only) plus an agent skill (`eu-broker-rights`) for ONE person in the EU/EEA. It sends Art. 15 access requests by email (the lawful "exposure scan"), reads replies, tracks the Art. 12(3) deadline, sends one reminder, sends Art. 17 erasure and Art. 21 objection letters, prepares a complaint pack that **you** file with your authority (CNPD in Portugal and the other EU authorities listed in `data/authorities.json`), and keeps hash-chained receipts in a local SQLite database.

The repository name is the owner's wording. What it does is remove your personal data from **data brokers** (people-search, marketing-list and similar companies), not from data centres.

> **Status, honestly.** It has **never been run against a real broker**; no mail has ever been sent by it. The legal quotes in `reference/LEGAL.md` and `data/laws/` were **not compared with the official texts** (20 of 39 are marked UNVERIFIED). The **Portuguese letter wording has not been read by a native speaker**; the other languages (DE, ES, FR, IT, NL, EN) have not been reviewed by native speakers either. The code was written by AI models and reviewed by AI models, not by a lawyer or a security auditor. **This is not legal advice.** Use it only for your own data.

## What it never does

- Never sends without your typed consent (`consent`, a human-only command).
- Never auto-sends from an agent: `auto --send` refuses when the agent flag `BR_AGENT` is set; only a scheduler task you create does real sending.
- Never solves CAPTCHAs, never fills or submits web forms, never scrapes people-search sites. A form becomes a task for you.
- Never sends an ID document, date of birth, postal address or phone number. A letter carries your name and up to three email addresses.
- Never opens a link in a broker's reply. Broker text is wrapped as untrusted and never treated as instructions.
- Never files a complaint for you; it prepares the pack.

## The human-only gates, and why

`subject add`, `consent` and `samples approve` (and `resume`, `unlock`, `tasks done`, and others listed in `SKILL.md`) refuse to run when `BR_AGENT` is set or when there is no interactive terminal. They exist so that a mistaken command, an over-eager agent or a prompt hidden in a broker's reply cannot register someone, approve a letter language or start sending. **They are not a wall against a hostile process running as your own user**; `reference/SAFETY.md` says exactly what they do and do not stop.

## Scope

EU/EEA residents, one person per home folder. The packaged list has 1,258 broker records: 214 in scope (EU), 531 of unknown scope and 513 outside the EU. Unknown and non-EU brokers are left out by default and added one at a time (`reference/DECISIONS.md`; the figures there, 936 and 521, are from the research list before filtering). Letters exist in PT, EN, DE, ES, FR, IT and NL.

## For a local model or agent (read this first)

Give it this repository and tell it to follow **`docs/PIPELINE.md`**: numbered steps, exact commands, which steps are handed to you, exit codes and hard limits. `SKILL.md` is the same skill in Anthropic skill format (put this folder in your skills directory).

**A model must not run the Quick start block below**: it contains a human-only step. Follow `docs/PIPELINE.md` instead.

## Quick start

Needs Python 3.11 or later. Nothing to install.

```
git clone https://github.com/yeer0s/datacenter-data-remover-europe
cd datacenter-data-remover-europe
python -m brokerrights init
python -m brokerrights health --json
# human step, in a real terminal:
python -m brokerrights subject add --label me --name "Full Name" --country PT --email you@example.org
python -m brokerrights auto --json      # dry run: writes .eml drafts, sends nothing
python -m brokerrights samples          # example letters to read
```

Then follow `reference/OPERATIONS.md` (mailbox, review, consent, first send, scheduler).

## Tests

```
python -m unittest discover -s tests -t .
```

No test uses the network except to `127.0.0.1`. `python tools/e2e_dryrun.py`, `python tools/skill_lint.py` and `python tools/leakcheck.py` are further checks.

## Origin and licence

MIT, see `LICENSE`. Reused work and its licences: `NOTICE.md` and `LICENSES/`. The design draws on seven public repositories; data from sources with non-commercial or share-alike terms is not included. This repository is a snapshot of a private build (commit `09df302` of 2026-12-09) and may lag it. Free, by mowei.pt.
