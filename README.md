<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/yeer0s/datacenter-data-remover-europe/main/docs/images/datacenter-wide-dark-1k.svg">
    <img alt="Datacenter Data remover Europe" src="https://raw.githubusercontent.com/yeer0s/datacenter-data-remover-europe/main/docs/images/datacenter-wide-light-1k.svg" width=55%>
  </picture>
</p>

<p align="center">
  <a href="https://github.com/yeer0s/datacenter-data-remover-europe/actions/workflows/tests.yml"><img src="https://github.com/yeer0s/datacenter-data-remover-europe/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green.svg" alt="MIT"></a>
  <img src="https://img.shields.io/badge/deps-stdlib%20only-00a8a8" alt="no dependencies">
  <img src="https://img.shields.io/badge/GDPR-art.%2015%20%C2%B7%2017%20%C2%B7%2021-orange" alt="GDPR">
  <a href="https://mowei.pt"><img src="https://img.shields.io/badge/by-mowei.pt-111111" alt="mowei.pt"></a>
  <a href="https://buymeacoffee.com/letsmoweis"><img src="https://img.shields.io/badge/%E2%98%95-buy%20me%20a%20coffee-FFDD00" alt="Buy me a coffee"></a>
  <a href="https://ko-fi.com/letsmowei"><img src="https://img.shields.io/badge/ko--fi-support-FF5E5B" alt="Ko-fi"></a>
</p>

<h3 align="center">
  Your data is held by brokers you never met.<br>
  Ask them what they hold. Ask them to stop.<br>
  From your own mailbox, with you holding every gate.
</h3>

<p align="center">
  <b>A local GDPR routine for data-broker removal in the EU/EEA, for AI agents and local models.</b><br>
  Access, erasure and objection letters · deadline tracking · hash-chained receipts ·<br>
  complaint packs you file yourself · standard library only.<br>
  <sub><a href="README.pt.md">🇵🇹 Ler em português</a></sub>
</p>

> **Pre-release (v0.3.1). Not for use with a real mailbox yet. Testing with a real mailbox has never been done.** Open defects are listed in [Known issues in this version](#known-issues-in-this-version).

---

:fire: ***News*** :fire:

- **[Dec 2026]** First public release: the `brokerrights` package and the `eu-broker-rights` skill, with a step-by-step pipeline for local models in `docs/PIPELINE.md`
- **[Dec 2026]** v0.3.1 (pre-release) — fixes for the fourteen defects listed for v0.3.0, nineteen open items listed ([changelog](CHANGELOG.md))
- **[Dec 2026]** v0.3.0 (pre-release) — the agent sees no broker text, dry runs on a throwaway copy, one deadline function, fourteen known defects listed ([changelog](CHANGELOG.md))
- **[Dec 2026]** v0.2.1 — a "Known issues in this version" block, `incidents list` marked person-only, CI line-ending fix ([changelog](CHANGELOG.md))
- **[Dec 2026]** v0.2.0 — broker groups, draft-only erasure, `adchoices`, `scheduler-setup`, house-style files
- **[Dec 2026]** v0.1.1 — `docs/PIPELINE.md` hardened after a second-model review
- **[Dec 2026]** v0.1.0 — first public release
- **[Dec 2026]** Broker groups (`eu` always on, `international` optional, an `only` list), draft-only erasure on silence with a human release, a human-only `scheduler-setup` that proves a scheduled task may send, and a guided `adchoices` step for the advertising opt-out
- **[Dec 2026]** Honest status: **never run against a real broker**, legal quotes **not compared with the official texts**, Portuguese wording **not read by a native speaker**

---

## Your personal data is none of a broker's business

People-search and marketing-list companies hold your name, your addresses and your habits. The GDPR gives you the right to ask what they hold (Art. 15), to have it erased (Art. 17) and to object (Art. 21). Doing that for hundreds of companies by hand is why almost nobody does.

**This tool does the paperwork and leaves every decision to you.** The repository name is the owner's wording; what it removes is data held by **data brokers**, not by data centres.

- **One person, one mailbox.** Letters go from your own dedicated mailbox. A broker's reply comes back to you.
- **Access first.** The first letter is an Art. 15 access request: the lawful "exposure scan". Erasure and objection follow from what comes back.
- **Deadline-aware.** It tracks the Art. 12(3) one-month deadline, sends one reminder, and prepares a complaint pack for your authority (CNPD in Portugal and the others in `data/authorities.json`). **You** file it.
- **Receipts.** Every message is recorded in a hash-chained local SQLite database, so the evidence is tamper-evident.

## Install

```bash
git clone https://github.com/yeer0s/datacenter-data-remover-europe.git
cp -r datacenter-data-remover-europe ~/.claude/skills/eu-broker-rights     # Claude Code / Claude Desktop
cd datacenter-data-remover-europe
python -m brokerrights init
```

No `pip install`. No `requirements.txt`. Python 3.11+ standard library and nothing else.

**Using a local model or any agent with a shell?** Give it `docs/PIPELINE.md`: numbered steps, exact commands, which steps are handed to you, exit codes and hard limits. **A model must not run the human-only commands below.**

## Verify every claim yourself

```bash
python -m unittest discover -s tests -t .      # the whole suite, no network but 127.0.0.1
python tools/e2e_dryrun.py                     # a full dry run against a fake local mail server
python tools/leakcheck.py                      # no personal data in the repository
python tools/skill_lint.py                     # the skill package is consistent
```

## What it does

```
python -m brokerrights health --json
python -m brokerrights subject add --label me --name "Full Name" --country PT --email you@example.org   # you, in a terminal
python -m brokerrights auto --json        # dry run: writes .eml drafts, sends nothing
python -m brokerrights samples            # example letters to read
python -m brokerrights consent            # you type SEND <n>
```

Then the first real `auto --send` is run by you, and a daily scheduler task does the rest. Steps and mailbox setup: `reference/OPERATIONS.md`.

## Why trust this one

- **It never sends without your typed consent.** `subject add`, `consent` and `samples approve` are human-only: they refuse when the agent flag is set or there is no terminal.
- **It never solves CAPTCHAs, never submits web forms, never scrapes.** A form becomes a task for you.
- **It never sends an ID document, date of birth, postal address or phone number.** A letter carries your name and up to three email addresses.
- **It never opens a link in a broker's reply.** Broker text is wrapped as untrusted, and an injection sign forces human review.
- **It never files a complaint for you.**
- **Stated precisely:** the gates stop mistakes and injected text, not a hostile process running as your own user. See [SECURITY.md](SECURITY.md).
- **Licences are clean:** only MIT and CC0 broker data is included; non-commercial and share-alike sources were left out. See `NOTICE.md`.

Scope: EU/EEA residents, one person per home folder. 1,258 broker records in the packaged list, in groups: **167 `eu`** (always on), **83 `international`** (GB, CH; off by default, `[scope] international = true`) and 1,008 with no country (left out until you give one a country with `brokers include <id> --country <CC>`). `[scope] only = [...]` limits a run to chosen brokers; scope applies to new requests, and cases already open keep running. Letters in PT, EN, DE, ES, FR, IT and NL.

**Erasure can be draft-only.** With `draft_erasure_on_silence = true`, a silent broker gets an erasure letter written to `outbox/drafts/` and a task for you; it is sent only after you run `cases release-erasure`, and what goes out is exactly the draft you read.

**Advertising cookies, separately.** `python -m brokerrights adchoices` is a guided, human-only step on the EDAA opt-out hub (`--automated` needs a typed phrase). It sets a preference cookie in **one browser on one device**, covers interest-based advertising only, contacts no broker, and is **not a GDPR erasure**.

## Known issues in this version

**Pre-release (v0.3.1). Not for use with a real mailbox yet. Testing with a real mailbox has never been done.** The defects listed for v0.3.0 have fixes in this version ([changelog](CHANGELOG.md)). These are open:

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

**Never run by anyone:** a real SMTP server or mailbox, the live EDAA page, `adchoices --automated`, scheduler setup outside temporary homes, POSIX file modes locally, the legal quotes against the official texts, a native read of `README.pt.md`.

## ⚠️ Not legal advice, and not yet field-tested

**It has never been run against a real broker. The legal quotes were not compared with the official texts (20 of 39 are marked UNVERIFIED). The Portuguese wording, and every other language, has not been read by a native speaker. The code was written and reviewed by AI models, not by a lawyer or a security auditor.** Read every letter before you approve its language.

Full terms: **[DISCLAIMER.md](DISCLAIMER.md)**.

## Free, and staying free

MIT licensed. No paid tier, no email wall, no telemetry.

Built by **[mowei.pt](https://mowei.pt)** — free comparison tools and plain-Portuguese guides for **energy, telecoms, insurance, banking, credit and grants**.

<p align="center">
  <a href="https://mowei.pt"><img src="docs/images/mowei-banner.svg" alt="mowei.pt — ferramentas gratuitas" width=80%></a>
</p>

<p align="center">
  <a href="https://mowei.pt"><b>&#127477;&#127481; mowei.pt &mdash; ferramentas gratuitas</b></a>
  &nbsp;&middot;&nbsp;
  <a href="https://buymeacoffee.com/letsmoweis"><img src="https://img.shields.io/badge/%E2%98%95-Buy%20me%20a%20coffee-FFDD00?style=for-the-badge" alt="Buy me a coffee"></a>
  &nbsp;&middot;&nbsp;
  <a href="https://ko-fi.com/letsmowei"><img src="https://img.shields.io/badge/Ko--fi-support-FF5E5B?style=for-the-badge&logo=ko-fi&logoColor=white" alt="Ko-fi"></a>
</p>

Support is entirely optional and always will be — the project is complete without it.

## Contributing

In order of value: **[a wrong broker contact or letter sentence](../../issues/new?template=wrong-broker-contact.yml)**, a native-speaker review of a language in `brokerrights/templates/`, and a legal citation checked against the official text. See [CONTRIBUTING.md](CONTRIBUTING.md). Every PR keeps all checks at exit `0`.

## License

[MIT](LICENSE) — use it, fork it, ship it commercially. Third-party sources and their licences: [NOTICE.md](NOTICE.md). A link back to [mowei.pt](https://mowei.pt) is appreciated, never required.
