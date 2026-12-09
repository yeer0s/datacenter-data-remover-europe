# Test fixtures

Every fixture here is created by the work package that first needs it (PLAN.md
section 6.0 rule 12).  A test reads only a fixture that exists at its own step;
it never reads a file a later work package creates.

## `brokers.fixture.jsonl`

Nine synthetic broker records for the end-to-end dry run (WP09).  Each line is
one record in the same shape as `data/brokers.seed.jsonl`; all domains use
`*.example`.  The records deliberately cover every branch `plan_new` has to
take:

| id | contact | what it exercises |
|---|---|---|
| `d-pt-people-example` | `dpo@pt-people.example` (DPO preferred) | a normal first letter |
| `d-pt-alias-example` | the same DPO address | the shared-address guard (M12): never written twice |
| `d-es-lists-example` | `privacy@es-lists.example` | a broker without an approved language (falls back to English) |
| `d-de-adr-example` | `privacy@de-adr.example` (the DPO contact needs a re-check) | the active-contact rule |
| `d-fr-mkt-example` | `https://fr-mkt.example/optout` (form only) | a `web_form` human task and a `form_pending` request |
| `d-bounce-broker-example` | `privacy-bounce@bounce-broker.example` | the fake SMTP server rejects it (hard bounce) |
| `d-uk-search-example` | `privacy@uk-search.example` | a non-PT broker in scope |
| `d-us-people-example` | `privacy@us-people.example` | out of scope, never planned |
| `d-unknown-example` | `privacy@unknown.example` | unknown scope, never planned |

`tests/test_wp09_routine.py` imports this file with
`brokers.import_seed(path=...)` after clearing the packaged seed, so the
fixture list is the only broker set a routine test sees.

All names, addresses and domains are placeholders (`Pessoa Exemplo`,
`person@example.org`, `*.example`); no real broker or person appears here.
