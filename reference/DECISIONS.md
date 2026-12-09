# Decisions

Owner decisions of 2026-12-08 and what enforces each one.

| id | question | decision | date | enforced by |
|----|----------|----------|------|-------------|
| Q01 | Sending mailbox | A dedicated mailbox. The `[mail]` values stay placeholders on `example.org` until the human sets them. | 2026-12-08 | Human step: the human edits `config.toml`; a send is refused while the placeholders stay. |
| Q03 | Identifiers in letters | Name and email addresses only; no postal address, no city. | 2026-12-08 | Human step at `subject add`. |
| Q07 | The 936 `unknown` and 521 US/other brokers | Left out. Add one at a time with `brokers include`. | 2026-12-08 | `[scope] include_unknown = false` and `include_non_eu = false` in `brokerrights/defaults/config.toml`. |
| Q04 | Portuguese wording | The owner reads the PT samples before `samples approve --lang en --lang pt`. | 2026-12-08 | Human step. |
| EDAA | `youronlinechoices.eu` | Disabled in the seed: it is a cookie opt-out hub, not a data broker. | 2026-12-08 | `DISABLED_BY_DEFAULT` in `tools/build_seed.py`; the seed loader applies `enabled` to new rows only. The human can switch it on with `brokers include`. |
| F9, F12 | Review findings: sending must not move a case out of escalation; consent screen wording | Fixed before the first real run. | 2026-12-08 | Commits FIX6 and FIX7. |
