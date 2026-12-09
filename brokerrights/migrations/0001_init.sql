PRAGMA foreign_keys = ON;

CREATE TABLE meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- Brokers -------------------------------------------------------------------
CREATE TABLE brokers (
  id               TEXT PRIMARY KEY,           -- delistd id, else 'd-'+domain with '.'->'-', else 'n-'+normalised name
  name             TEXT NOT NULL,
  domains_json     TEXT NOT NULL,              -- JSON array of registrable domains, lower case
  country          TEXT,                       -- ISO 3166-1 alpha-2 or NULL
  scope            TEXT NOT NULL CHECK (scope IN ('in_scope','unknown_scope','out_of_scope','excluded')),
  scope_reason     TEXT NOT NULL,
  categories_json  TEXT NOT NULL DEFAULT '[]',
  language         TEXT,                       -- 'en','pt','es','fr','de','it','nl' or NULL
  lookup_policy    TEXT NOT NULL DEFAULT 'manual' CHECK (lookup_policy IN ('manual','none')),
  enabled          INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
  quarantine_until TEXT,                       -- UTC ISO; not contacted before this
  first_seen       TEXT NOT NULL,
  updated_at       TEXT NOT NULL,
  notes            TEXT
);

CREATE TABLE broker_contacts (
  id                  INTEGER PRIMARY KEY,
  broker_id           TEXT NOT NULL REFERENCES brokers(id),
  kind                TEXT NOT NULL CHECK (kind IN ('privacy_email','dpo_email','form_url','postal')),
  value               TEXT NOT NULL,
  status              TEXT NOT NULL CHECK (status IN ('active','needs_recheck','dead_candidate','dead','quarantined','replaced')),
  source              TEXT NOT NULL,           -- 'seed:<repo>', 'upstream:<id>', 'reply:moved', 'human'
  licence             TEXT NOT NULL,           -- 'MIT', 'CC0-1.0', 'own'
  evidence_url        TEXT,
  checked_on          TEXT,
  hard_bounces        INTEGER NOT NULL DEFAULT 0,
  first_hard_bounce_at TEXT,
  dns_fail_count      INTEGER NOT NULL DEFAULT 0,
  first_dns_fail_at   TEXT,
  last_dns_ok_at      TEXT,
  created_at          TEXT NOT NULL,
  updated_at          TEXT NOT NULL,
  UNIQUE (broker_id, kind, value)
);

CREATE TABLE broker_sources (
  broker_id  TEXT NOT NULL REFERENCES brokers(id),
  repo       TEXT NOT NULL,
  path       TEXT NOT NULL,
  licence    TEXT NOT NULL,
  verified   INTEGER,
  researched TEXT,
  PRIMARY KEY (broker_id, repo, path)
);

-- Subjects, consent -----------------------------------------------------------
CREATE TABLE subjects (
  id         INTEGER PRIMARY KEY,
  label      TEXT NOT NULL UNIQUE,             -- short handle, e.g. 'me'
  full_name  TEXT NOT NULL,
  country    TEXT NOT NULL,                    -- habitual residence, ISO alpha-2, EU/EEA only
  language   TEXT NOT NULL DEFAULT 'en',       -- language for pages and complaint drafts
  mandate    TEXT NOT NULL CHECK (mandate IN ('self')),
  active     INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1)),
  created_at TEXT NOT NULL
);

CREATE TABLE subject_identifiers (
  id          INTEGER PRIMARY KEY,
  subject_id  INTEGER NOT NULL REFERENCES subjects(id),
  kind        TEXT NOT NULL CHECK (kind IN ('email','name_variant')),
  value       TEXT NOT NULL,
  send_policy TEXT NOT NULL CHECK (send_policy IN ('always','never')),
  UNIQUE (subject_id, kind, value)
);

CREATE TABLE consents (
  id               INTEGER PRIMARY KEY,
  subject_id       INTEGER NOT NULL REFERENCES subjects(id),
  granted_at       TEXT NOT NULL,
  safety_sha256    TEXT NOT NULL,
  config_sha256    TEXT NOT NULL,              -- config.consent_sha256(cfg): [mail] and [scope] tables (D21)
  summary_json     TEXT NOT NULL,              -- the exact screen shown (counts, identifiers, third parties)
  summary_sha256   TEXT NOT NULL,
  third_parties_json TEXT NOT NULL,            -- e.g. ["cloudflare-dns","google-dns","github-raw"] (+"hibp" if opted in)
  revoked_at       TEXT
);

CREATE TABLE sample_reviews (
  id               INTEGER PRIMARY KEY,
  approved_at      TEXT NOT NULL,
  templates_sha256 TEXT NOT NULL,              -- drafting.templates_sha256() at approval
  approved_langs_json TEXT NOT NULL,           -- languages the human approved with --lang (WP07, E5)
  samples_json     TEXT NOT NULL               -- [{ref, lang, kind, sha256}]
);

-- Cases, requests, messages --------------------------------------------------
CREATE TABLE cases (
  id          INTEGER PRIMARY KEY,
  ref         TEXT NOT NULL UNIQUE,            -- 'BR-' + 8 chars [A-Z2-7]
  subject_id  INTEGER NOT NULL REFERENCES subjects(id),
  broker_id   TEXT NOT NULL REFERENCES brokers(id),
  round       INTEGER NOT NULL DEFAULT 1,
  stage       TEXT NOT NULL CHECK (stage IN (
                'new','access_sent','awaiting_human','erasure_queued','erasure_sent',
                'escalation_ready','complaint_filed','closed_no_data','closed_claimed_erased',
                'closed_by_human','needs_address')),
  stage_reason TEXT,
  opened_at   TEXT NOT NULL,
  updated_at  TEXT NOT NULL,
  closed_at   TEXT,
  UNIQUE (subject_id, broker_id, round)
);

CREATE TABLE requests (
  id              INTEGER PRIMARY KEY,
  ref             TEXT NOT NULL UNIQUE,        -- case ref + '-' + 2-digit sequence, e.g. BR-ABCD2345-01
  case_id         INTEGER NOT NULL REFERENCES cases(id),
  subject_id      INTEGER NOT NULL REFERENCES subjects(id),
  broker_id       TEXT NOT NULL REFERENCES brokers(id),
  kind            TEXT NOT NULL CHECK (kind IN ('access','erasure_objection','objection_dm','withdraw_consent',
                                                'reminder','id_wall_reply','readdress')),
  round           INTEGER NOT NULL,
  parent_ref      TEXT NOT NULL DEFAULT '',    -- request ref this one follows up ('' for first letters)
  contact_id      INTEGER REFERENCES broker_contacts(id),
  language        TEXT NOT NULL,
  template_id     TEXT NOT NULL,               -- '<lang>/<kind>'
  template_sha256 TEXT NOT NULL,
  body_sha256     TEXT,                        -- sha256 of rendered text (set at draft)
  state           TEXT NOT NULL CHECK (state IN ('planned','drafted','sending','sent','send_unknown',
                                                 'failed','bounced','cancelled','form_pending')),
                                               -- 'form_pending': a web-form request waiting for the human (WP09, WP14)
  state_reason    TEXT,
  attempts        INTEGER NOT NULL DEFAULT 0,
  sent_at         TEXT,
  receipt_date    TEXT,                        -- local date used for the clock (D12)
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL,
  UNIQUE (subject_id, broker_id, kind, round, parent_ref)
);

CREATE TABLE messages (
  id               INTEGER PRIMARY KEY,
  direction        TEXT NOT NULL CHECK (direction IN ('out','in')),
  dry_run          INTEGER NOT NULL DEFAULT 0 CHECK (dry_run IN (0,1)),
  request_id       INTEGER REFERENCES requests(id),
  case_id          INTEGER REFERENCES cases(id),
  broker_id        TEXT REFERENCES brokers(id),
  message_id_hdr   TEXT NOT NULL,              -- RFC 5322 Message-ID ('<sha256:...>' if missing)
  in_reply_to      TEXT,
  references_hdr   TEXT,
  subject_line     TEXT,
  from_addr        TEXT,
  to_addr          TEXT,
  date_hdr         TEXT,
  received_at      TEXT NOT NULL,              -- ingest time, or for 'out' rows the claim time (WP08 inserts the row
                                               -- before transmitting and updates it with the result), UTC
  eml_receipt_seq  INTEGER REFERENCES receipts(seq),
  size_bytes       INTEGER NOT NULL,
  auth_result      TEXT NOT NULL DEFAULT 'unknown' CHECK (auth_result IN ('pass','fail','none','unknown','self')),
  match_method     TEXT CHECK (match_method IN ('in_reply_to','ref_and_domain','domain_only','none','self_copy','bounce')),
  classification   TEXT,                       -- class from WP12, or 'stranger','self_copy'
  confidence       REAL,
  rule_ids_json    TEXT,
  needs_review     INTEGER NOT NULL DEFAULT 0 CHECK (needs_review IN (0,1)),
  excerpt          TEXT,                       -- agent-safe excerpt (WP11), max 300 chars
  links_json       TEXT,                       -- [{url_defanged, host, verdict}]
  attachments_json TEXT,                       -- [{filename_safe, content_type, size, sha256}]
  smtp_code        INTEGER,
  smtp_response    TEXT,
  created_at       TEXT NOT NULL,
  UNIQUE (direction, message_id_hdr)
);

-- Incidents (exposure database) ---------------------------------------------
CREATE TABLE incidents (
  id          INTEGER PRIMARY KEY,
  subject_id  INTEGER NOT NULL REFERENCES subjects(id),
  broker_id   TEXT REFERENCES brokers(id),
  case_id     INTEGER REFERENCES cases(id),
  kind        TEXT NOT NULL CHECK (kind IN ('data_held','no_data_claimed','claimed_erased','id_demand',
                                            'detail_demand','refusal','silence','breach','named_controller',
                                            'listing_seen')),
  source      TEXT NOT NULL CHECK (source IN ('reply','deadline','human','breach_source')),
  message_id  INTEGER REFERENCES messages(id),
  detail_json TEXT NOT NULL DEFAULT '{}',
  opened_at   TEXT NOT NULL,
  closed_at   TEXT
);

-- Deadlines -----------------------------------------------------------------
CREATE TABLE deadlines (
  id          INTEGER PRIMARY KEY,
  case_id     INTEGER NOT NULL REFERENCES cases(id),
  request_id  INTEGER REFERENCES requests(id),
  kind        TEXT NOT NULL CHECK (kind IN ('statutory_response','extended_response','reminder_window',
                                            'rescan_due')),
  start_date  TEXT NOT NULL,
  due_date    TEXT NOT NULL,
  basis       TEXT NOT NULL,                   -- e.g. 'L03;E03;E04'
  paused_from TEXT,                            -- local date when paused, NULL if running
  paused_days INTEGER NOT NULL DEFAULT 0,
  status      TEXT NOT NULL CHECK (status IN ('open','met','missed','cancelled')),
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);

-- Complaints, authorities ---------------------------------------------------
CREATE TABLE authorities (
  code           TEXT PRIMARY KEY,             -- ISO alpha-2 of the country
  country        TEXT NOT NULL,
  name           TEXT NOT NULL,
  acronym        TEXT,
  website        TEXT NOT NULL,
  complaint_url  TEXT,
  postal_address TEXT,
  email          TEXT,
  languages_json TEXT NOT NULL,
  source_urls_json TEXT NOT NULL,
  checked_on     TEXT NOT NULL
);

CREATE TABLE complaints (
  id             INTEGER PRIMARY KEY,
  case_id        INTEGER NOT NULL REFERENCES cases(id),
  authority_code TEXT NOT NULL REFERENCES authorities(code),
  reason         TEXT NOT NULL CHECK (reason IN ('silence_access','silence_erasure','refusal','id_wall','other')),
  pack_dir       TEXT NOT NULL,
  pack_sha256    TEXT NOT NULL,
  status         TEXT NOT NULL CHECK (status IN ('ready','filed_by_human','closed')),
  authority_ref  TEXT,
  filed_at       TEXT,
  created_at     TEXT NOT NULL,
  UNIQUE (case_id, reason)
);

-- Human tasks, journal, receipts, list health -----------------------------------
CREATE TABLE human_tasks (
  id            INTEGER PRIMARY KEY,
  kind          TEXT NOT NULL CHECK (kind IN ('web_form','verify_link','id_request','more_info','new_address',
                                              'contact_change','review_reply','unknown_outcome','complaint_filing',
                                              'dead_address','named_controller','breach_followup','learned_rule',
                                              'new_broker')),
  case_id       INTEGER REFERENCES cases(id),
  broker_id     TEXT REFERENCES brokers(id),
  task_key      TEXT NOT NULL DEFAULT '',        -- what makes two open tasks of one kind different (table below)
  payload_json  TEXT NOT NULL,
  status        TEXT NOT NULL CHECK (status IN ('open','done','dismissed')),
  decision_json TEXT,
  created_at    TEXT NOT NULL,
  done_at       TEXT
);
CREATE UNIQUE INDEX one_open_task ON human_tasks(kind, IFNULL(case_id,-1), IFNULL(broker_id,''), task_key) WHERE status='open';

CREATE TABLE actions (
  action_key  TEXT PRIMARY KEY,                -- sha256('send|'+request_ref+'|'+body_sha256)
  kind        TEXT NOT NULL,                   -- 'send'
  request_id  INTEGER NOT NULL REFERENCES requests(id),
  state       TEXT NOT NULL CHECK (state IN ('claimed','done','failed','unknown')),
  note        TEXT,
  created_at  TEXT NOT NULL,
  updated_at  TEXT NOT NULL
);

CREATE TABLE receipts (
  seq            INTEGER PRIMARY KEY,          -- 1,2,3... no gaps
  kind           TEXT NOT NULL CHECK (kind IN ('outbound_eml','smtp_transcript','inbound_eml','self_copy',
                                               'form_proof','consent','sample_review','human_decision',
                                               'chain_anchor','complaint_pack','purge','upstream_snapshot')),
  ref_table      TEXT,
  ref_id         TEXT,
  content_path   TEXT,                         -- relative to $BR_HOME, NULL for meta-only rows
  content_sha256 TEXT NOT NULL,                -- sha256 of content bytes, or of b'' for meta-only rows
  meta_json      TEXT NOT NULL,                -- canonical JSON (sorted keys, no spaces)
  created_at     TEXT NOT NULL,
  prev_hash      TEXT NOT NULL,                -- '0'*64 for seq 1
  row_hash       TEXT NOT NULL UNIQUE
);

CREATE TABLE list_health_events (
  id          INTEGER PRIMARY KEY,
  broker_id   TEXT REFERENCES brokers(id),
  contact_id  INTEGER REFERENCES broker_contacts(id),
  kind        TEXT NOT NULL CHECK (kind IN ('dns_ok','dns_fail','hard_bounce','soft_bounce','marked_dead_candidate',
                                            'marked_dead','revived','upstream_added','upstream_changed',
                                            'upstream_removed','upstream_dead','quarantined','released',
                                            'human_approved','refresh_aborted','dns_sweep_aborted','moved')),
  detail_json TEXT NOT NULL DEFAULT '{}',
  source      TEXT NOT NULL,
  created_at  TEXT NOT NULL
);

CREATE TABLE rule_proposals (
  id            INTEGER PRIMARY KEY,
  lang          TEXT NOT NULL,
  class         TEXT NOT NULL,
  phrase        TEXT NOT NULL,
  examples_json TEXT NOT NULL,                 -- message ids
  status        TEXT NOT NULL CHECK (status IN ('proposed','accepted','rejected')),
  created_at    TEXT NOT NULL,
  decided_at    TEXT,
  UNIQUE (lang, class, phrase)
);

CREATE TABLE runs (
  id           INTEGER PRIMARY KEY,
  started_at   TEXT NOT NULL,
  finished_at  TEXT,
  mode         TEXT NOT NULL CHECK (mode IN ('dry','send')),
  exit_code    INTEGER,
  report_path  TEXT,
  summary_json TEXT
);

CREATE INDEX idx_requests_state ON requests(state);
CREATE INDEX idx_cases_stage ON cases(stage);
CREATE INDEX idx_messages_case ON messages(case_id);
CREATE INDEX idx_deadlines_open ON deadlines(status, due_date);
