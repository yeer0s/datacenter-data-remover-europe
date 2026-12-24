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

> **Pre-release (v0.4.2). Not for use with a real mailbox yet. Testing with a real mailbox has never been done.** Open defects are listed in [Known issues in this version](#known-issues-in-this-version).

---

:fire: ***News*** :fire:

- **[Dec 2026]** First public release: the `brokerrights` package and the `eu-broker-rights` skill, with a step-by-step pipeline for local models in `docs/PIPELINE.md`
- **[Dec 2026]** v0.4.2 (pre-release) — a broker's second question no longer leads to a wrong reminder, a letter waiting for its retry is no longer lost, and outside text stays out of the messages an AI agent reads; 38 open items listed, each with what to do ([changelog](CHANGELOG.md))
- **[Dec 2026]** v0.4.1 (pre-release) — the program no longer looks up the computer's network name before it sends, and a test-tool fix; 31 open items listed, each with what to do ([changelog](CHANGELOG.md))
- **[Dec 2026]** v0.4.0 (pre-release) — a corrected reply puts its case on hold, a refused letter stays visible as a task, each request gets its own reminder; 29 open items listed, each with what to do ([changelog](CHANGELOG.md))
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

**Pre-release (v0.4.2). Not for use with a real mailbox yet. Testing with a real mailbox has never been done.** These are open, most harmful first. Check every complaint pack against your own letters before you file it.

- **Major.** A `silence_erasure` complaint pack can say that a request was answered in time when it was not. This happens after a "we moved" reply when a run is interrupted while it sends the letter to the new address: nobody knows if that letter left, the pack does not list it as sent, and yet it says a reply to it was recorded in time (the reply answered your first letter). What to do: before you file a pack, delete each sentence about a letter that the same pack does not list as sent, unless you know that letter left. `cases show REF` shows such a letter as `send_unknown`, and `tasks list` has an open `unknown_outcome` task for it.
- **Major.** If a broker asks for ID a second time and the program's answer to the first demand never left, the program still builds an ID complaint pack, and its task says "after our reply". What to do: file that pack only if `cases show REF` says `id_wall_reply sent`; do not file it if it says `cancelled`, `failed` or `bounced`.
- **Major.** If you review a refusal late and then close the case by hand before the next run, a complaint pack stays ready with a false sentence saying the broker did not answer. What to do: do not file that pack.
- **Major.** A late review of a `no_data` or `erasure_confirmed` reply that arrived before the erasure letter left can leave a ready `silence_erasure` pack and an open filing task on the case that the review then closes. What to do: `complaint list` shows that pack as `ready` on a closed case; do not file it.
- **Major.** A reply you review late can leave a different complaint pack, or a different reminder date, than the same reply reviewed when it arrived: a pack the review on arrival would not leave, or the other way round. What to do: no workaround is known once it has happened. To prevent it, answer each `review_reply` task as soon as it opens (`tasks list`); with the review on arrival the difference does not arise.
- **Major.** If the two "no reply" deadlines of one case end on the same run, or building a complaint pack fails around them, one of the two may never get its pack or its task, in Portugal too. Adding an authority entry later does not bring it back. What to do: compare the missed deadlines in `cases show REF` with `complaint list`, and write a missing complaint yourself.
- **Major.** If the mail server rejects a letter and you write a second letter from its `dead_address` task (`tasks letter`) before you correct the address, it goes to the same address and is rejected again. Every rejection counts as a bounce, and once more than 1 in 5 of the last 20 letters bounced (at least 10 counted), the program stops all sending to every broker: `health` shows H014 and runs end with exit code 20. What to do: correct the address first with `brokers set-contact BROKER_ID --email ADDRESS --evidence-url URL` (person only), then write the letter. If sending has already stopped, correct the address of each broker whose letter bounced, then run `resume` (person only); nothing is sent until you do.
- **Major.** If you cancel the program's answer to an ID demand, or dismiss the ID task or a `more_info` task, that response date stays paused for good, so no reminder and no complaint pack follow. Since v0.4.2 a dismissed `more_info` task keeps the date paused whatever answer to an ID demand is on file. Health finding H024 names it. One exception: if you later submit the broker's web form for that request (`tasks done` on its `web_form` task), the form opens a new date that runs. What to do: no workaround is known; follow that case by hand.
- **Major.** If you correct the class of a reply the program has already handled (with `classify set`, or by answering its review task with another class), the case is put on hold for good: no letter and no pack follow, also after you close the hold task. The correction itself applies nothing (for example an extension or a request for more information), and the dates already recorded keep their old values. What to do: no workaround is known; follow that case by hand.
- **Major.** After a "we moved" reply, one extra letter can go to the new address even though the broker had already answered your first letter, and a reminder may follow. The legal deadline does not move. What to do: no workaround is known.
- **Major.** After a "we moved" reply, the letter the program sends to the new address is its own request with its own date. If the broker also asked for more information about your first letter and your `more_info` task is still open, the program still sends a reminder to the new address when that letter's date passes, and makes a `silence_access` complaint pack for it if the broker stays silent after the reminder, although the broker is waiting for your answer. The erasure letter of the case waits until you have finished the task and the restarted date has passed. What to do: answer the broker first, then `tasks done ID --outcome answered_by_human`. Do not file a `silence_access` pack of such a case while its `more_info` task is open, nor before the date you work out yourself: from the date of your first letter, adding the days from the broker's request for information to your answer. If a reminder you do not want waits, `cases cancel-pending REF` (person only) cancels it, but it cancels every unsent letter of the case.
- **Major.** If you cancel a first letter that was not sent yet and then finish its task, the case stays open with nothing in it; since v0.4.2 health finding H023 names it. What to do: close the case with `cases close REF --reason TEXT`.
- **Major.** v0.3.1 to v0.4.1 restarted a paused response date too early: when a broker asked both for ID and for more information, in either order, the program restarted the date on its next run once its answer to the ID demand had gone out (or while it was going out), although your `more_info` task was open. While such a task is still open, v0.4.2 sends no reminder and no erasure letter of that request and makes no "no reply" complaint pack for it, and it pauses the date again, so the date restarts on the day you finish the task. What it cannot undo: letters already sent and complaint packs already made stay, and a `more_info` task you finished or dismissed before the upgrade is not looked at again. Such a date was restarted before you finished the task, so the program counts too few days: the reminder, the erasure letter and a "no reply" pack can come earlier than they should; after a task you dismissed they can come at all, where v0.4.2 keeps a dismissed task's date paused. What to do: for a case where the broker asked both for ID and for more information, in either order, do not file a `silence_access` or `silence_erasure` pack made before the upgrade, or made after it for a task you had already finished or dismissed, until you have worked out the date yourself: from your request date, adding the days from each request of the broker to your answer. An erasure letter of such a case that was already sent before the upgrade has its own date, so its own reminder and its own `silence_erasure` pack still follow while the `more_info` task is open: do not file that pack before the date you worked out. If a reminder or an erasure letter of such a case waits that you do not want, `cases cancel-pending REF` (person only) cancels it, but it cancels every unsent letter of the case.
- **Major.** v0.3.1 to v0.4.1 did not pause the new response date that a web form you resubmitted opens (`tasks done ID --outcome submitted` on the `web_form` task) while a `more_info` task about the same letter was open, or while the program's answer to its ID demand was still on its way: the reminder, the erasure letter and a "no reply" complaint pack could follow while the broker's question was unanswered. v0.4.2 pauses that date from the day of the form, also in a home used with those versions (on the next run, or when you finish or dismiss the task), and restarts it on the day you finish the task. What it cannot undo: a date those versions already recorded as missed is not opened again, and letters already sent and packs already made stay. What to do: for such a case, do not file a `silence_access` or `silence_erasure` pack until you have worked out the date yourself: one month from the day of the form, adding the days from the form to your answer to the broker, and never earlier than the date before the form.
- **Minor.** If your own mail provider refuses the greeting the program sends when it connects (the address of your end of the connection, for example `[192.0.2.10]`, or `[127.0.0.1]` when that address cannot be read), nothing is sent, but the program does not tell you that the greeting was refused: it does not check the provider's answer to it. With `smtp_security` set to `starttls`, every real run usually stops at the send step with exit code 40 and an error that starts with `STARTTLS failed:` and says the server does not support STARTTLS; the letter goes back to `drafted`, so the same happens on every run, and it uses no place in the daily limit. Each such run still adds one to the attempt count of the letter it stopped at, so after two or more such runs, once sending works again, a single temporary failure of that letter makes it `failed` for good (its task then says 3 attempts, although only one reached the server). With `smtp_security` set to `ssl`, each letter fails with `tempfail 0` (the program gives up on the login with the error `SMTP AUTH extension not supported by server`) and uses one of its three attempts and a place in the daily limit; after the third run it is `failed` for good, with a `dead_address` task that says "tempfail 0 on every one of 3 attempts", as if the broker's address were wrong. Some providers accept the greeting and refuse each letter afterwards: then each letter is `bounced` for good, with a `dead_address` task that says the mail server rejected the letter, and counts as a bounce, so sending may stop with H014. What to do: if every letter fails like this while your mail settings are right, run `stop` (it pauses every external action) so no more attempts are used, and ask your mail provider whether it refuses that greeting; send through a provider that accepts it, then run `resume` (person only). Do not change a broker's address because of these `dead_address` tasks, even if sending stopped with H014 (the item on H014 above says to correct the addresses; here they are right); for a letter that is already `failed` or `bounced`, follow the next item.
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
- **Minor.** v0.3.1 to v0.4.1 lost a letter that waited for its retry after a temporary failure when the program rewrote it (in English, or after a template change) and the same run did not send it: no run tried it again and no task was opened. v0.4.2 gives these letters their retry back when it updates your home (migration 0011). It cancels instead such a letter written before the hold on a case on hold, a letter you ordered by hand from a task when you ordered the same kind of letter for that case again later, and an answer to an ID demand or a letter to a new address when the broker has answered that request with data or a refusal since the letter was written; `cases show REF` lists them as `cancelled`, and if a cancelled ID answer leaves a date paused, health finding H024 names it. Any other such letter goes out on the first real run after the upgrade, possibly weeks or months after it was written, with the attempts it had already used. What to do: before the first `auto --send` after the upgrade, run `auto` without `--send` and check what it would send; if you already wrote to that broker yourself, run `cases cancel-pending REF` (person only) first, which cancels every unsent letter of the case.
- **Minor.** If you review a request for more information or for ID late, its pause starts on the day the message arrived. If an earlier pause of the same date already counted some of those days, they are counted twice, so the recorded date can be later than the legal date by those days. This was found by reading the code and has not been tested. What to do: work out the legal date from your request date yourself.
- **Minor.** New in v0.4.2: while a `more_info` task with no paused date is open (the program opens one when the broker asks for more information about a date that is not running, for example one already missed), another paused date of the same case, for example the erasure letter's, does not restart when the program's answer to its ID demand is sent: it restarts only once you finish that task, on the later of the two days. The recorded date is then later than the legal date by those days, never earlier. This was found by reading the code and has not been tested. What to do: finish such a task as soon as you can, and work out the legal date from your request date yourself.
- **Minor.** When an AI agent runs the program, it reads broker names, web domains and broker ids taken from the public broker lists, and scope reasons built from them. Someone who edits such a list could write words there meant to steer an agent. v0.3.1 to v0.4.1 also quoted list lines, broker mail and web server text in warnings an agent reads; v0.4.2 no longer does. An error from your own mail provider when the program connects to your mailbox to read mail, or logs in there, is still quoted in the run report. What to do: do not let an agent act on instructions found in such text; the person-only commands still need a person.
- **Minor.** New in v0.4.1: when it connects to your mail provider, the program greets it with the address your computer uses for that connection, for example `[192.0.2.10]` or `[IPv6:2001:db8::10]` (v0.4.0 sent your computer's name or its local address). Behind a home router on IPv4 this is a private address, such as `[192.168.1.10]`, that says little about you. On IPv6, or without a home router in between, it is your public internet address. Some providers may write the greeting into the `Received:` line they add to each letter, so a broker could see that address even where the provider otherwise hides your address. This has not been checked for any provider. What to do: no setting of the program turns this off or changes the greeting. If it matters to you, ask your mail provider whether it writes the greeting into the `Received:` line, or send from a network where your computer reaches the provider over IPv4 through a home router.
- **Minor.** macOS is not supported. The CI run of v0.4.1 completed and passed on macOS, Ubuntu and Windows with Python 3.11 to 3.13 (v0.4.0's macOS jobs had stopped at their time limit), but on macOS only the automated tests have run; nobody has used the program there. What to do: do not use the program on macOS.
- **Minor.** A cosmetic date-window item (recorded in `reference/OPERATIONS.md` section 10): when an extension reopens a reminder window, the old missed row is reopened instead of a new one being created. What to do: nothing.
- **Minor.** A home folder written by an earlier unreleased build, in the middle of a case in a readdress chain, is not migrated. No published release wrote such a home. What to do: nothing, for a home made by a published release.

**Not a fault, but you may meet it:** if a broker's address changes after you release an erasure draft, the program cancels that letter instead of sending it, and opens the draft task again. What to do: run `cases release-erasure REF` again (person only). If it answers that the draft was out of date, it has written a new draft: read it (`tasks show ID` names its file), then run `cases release-erasure REF` once more. The letter goes out on the next run.

**Never tested:** a real mail server or mailbox, the live EDAA page, `adchoices --automated`, scheduler setup outside test homes, POSIX file modes, macOS (beyond the automated tests), the legal quotes against the official texts, a native read of the Portuguese README.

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
