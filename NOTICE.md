# NOTICE

Brokerrights is released under the MIT licence (see `LICENSE`). It reuses ideas, patterns and data from the projects below. The full licence text for each MIT project is in `LICENSES/`. None of the upstream source files themselves are in this repository; the builder worked from the patterns quoted in the extraction notes, which is recorded as an uncertainty.

## delistd

- Upstream: delistd (broker list, reply patterns, journal design).
- Licence: MIT. Text: `LICENSES/delistd-MIT.txt`.
- Copyright (c) 2026 digisamroc (original author)
- Copyright (c) 2026 Drumandbytes OÜ (fork maintainer)
- Taken:
  - Broker-list records (MIT source entries only), adapted into `data/brokers.seed.jsonl`, and fetched again at runtime by `refresh`, each stored contact keeping `licence='MIT'` and `source='upstream:<id>'`.
  - Reply patterns in English, German and French (adapted, in `data/rules/`), and real-reply test cases (adapted, in `tests/corpus/`).
  - Reimplemented from the documented design, nothing copied: the action journal, digest-bound approvals, the dead-address overlay and bounce trust; the authority directory idea.

## f-ck (fuck_data_brokers)

- Upstream: f-ck_data_brokers ([official site](https://databrokers.dev/), [source](https://github.com/gary23w/f-ck_data_brokers)).
- Licence: MIT. Text: `LICENSES/f-ck-MIT.txt`.
- Copyright (c) 2026 The fuck_data_brokers contributors
- Taken:
  - Reply-trap phrasings quoted in the extraction notes, adapted into `tests/corpus/replies.jsonl`.
  - Reimplemented, nothing copied: the reply-classifier ideas, the inbound trust rules (read-only mailbox access, own-domain plus reference matching, spoofed senders treated as strangers), the DNS-over-HTTPS address check with a mass-dead guard, password isolation (the secret only in the environment, never supplied by the agent), the broker-list format loaded at runtime.
- Left out: its registry-derived rows, whose licence the upstream disclaims.

## auto-identity-remove

- Upstream: auto-identity-remove.
- Licence: MIT. Text: `LICENSES/auto-identity-remove-MIT.txt`.
- Copyright (c) 2026 Stephen Thorn
- Taken:
  - Locale reply patterns for PT, ES, FR, DE and IT, adapted (the Portuguese "received your request" pattern is filed as an acknowledgement).
  - Reimplemented, nothing copied: the dead-host rule (three failures over fourteen days), the breach-lookup flow.

## glamrock data-brokers

- Upstream: glamrock/data-brokers.
- Licence: CC0-1.0 (public-domain dedication). No notice is required; it is credited here as courtesy.
- Taken: broker entries kept in the seed, and the fact that the EDAA opt-out hub is `youronlinechoices.eu` (in `reference/OPERATIONS.md`).

## remove-your-data

- Upstream: remove-your-data.
- Licence: Apache-2.0. Nothing was copied, so no notice is owed. Courtesy credit for ideas that were reimplemented: negation-aware identity-request detection, a link-safety rule, a ledger of rendered text with its hash, receipt-based clocks and a `review_by` expiry on law packs.

## Not used

Data and code from sources whose licence does not allow redistribution here were left out of this repository:

- ydr (your-digital-rights/data-brokers): licence contradiction (CC BY-SA 4.0 for the site, GPL-3.0 for the API). None of its rows or fields are in `data/`.
- the Optery directory: CC BY-NC-SA (non-commercial). Nothing was taken.
- the Markup list: no licence. BADBOOL (inside auto-identity-remove): CC BY-NC-SA. Nothing was taken.

The research folder `extract/` of the original build (extraction notes on all seven repositories, and a merged list of 1,675 records that includes the ydr rows) is not published, because it carries material under those licences. `data/brokers.seed.jsonl` is the only broker data here; every record carries per-source licences (MIT or CC0-1.0). Because the merged input is not published, `tools/build_seed.py` cannot be re-run from this repository.

Three contact addresses on free-mail domains (personal-looking mailboxes of private individuals) that were present in the MIT-licensed upstream list were removed from `data/brokers.seed.jsonl` before publication.
