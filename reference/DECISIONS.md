# Decisions

Owner decisions of 2026-12-08 and what enforces each one.

| id | question | decision | date | enforced by |
|----|----------|----------|------|-------------|
| Q01 | Sending mailbox | A dedicated mailbox. The `[mail]` values stay placeholders on `example.org` until the human sets them. | 2026-12-08 | Human step: the human edits `config.toml`; a send is refused while the placeholders stay. |
| Q03 | Identifiers in letters | Name and email addresses only; no postal address, no city. | 2026-12-08 | Human step at `subject add`. |
| Q07 | The 936 `unknown` and 521 US/other brokers | Left out. Add one at a time with `brokers include`. | 2026-12-08 | `[scope] include_unknown = false` and `include_non_eu = false` in `brokerrights/defaults/config.toml`. |
| Q04 | Portuguese wording | The owner reads the PT samples before `samples approve --lang en --lang pt`. | 2026-12-08 | Human step. |
| EDAA | `youronlinechoices.eu` | Disabled in the seed: it is a cookie opt-out hub, not a data broker. | 2026-12-08 | `DISABLED_BY_DEFAULT` in `tools/build_seed.py`; the seed loader applies `enabled` to new rows only. The human can switch it on with `brokers include`. |
| ADC | Advertising-cookie opt-out | Separate `adchoices` command, guided default, automation only with `--automated`. The hub's terms (`/pt/termos-e-condicoes-gerais`) have no clause against automated access and forbid unlawful use and "unnecessary overloading ... flooding, spamming"; its `robots.txt` disallows `/opt-out-interface/` and `/opt-out/` (the controls frame path is `/opt_out_interface_v2`, no literal match). The tool itself requests no URL: the person's browser loads the page, one run is one page load and one click. | 2026-12-09 | `brokerrights/adchoices.py`; `safety.require_human` and a `BR_AGENT` refusal; no other module imports it. |
| F9, F12 | Review findings: sending must not move a case out of escalation; consent screen wording | Fixed before the first real run. | 2026-12-08 | Commits FIX6 and FIX7. |
| FIX13 | In-scope brokers with no country and source region EU | 47 in-scope brokers with no country and source region EU: counted in the eu group. Other country-less brokers stay unclassified. | 2026-12-09 | `EU_REGION_REASON` in `brokerrights/brokers.py` (`broker_group`). |
