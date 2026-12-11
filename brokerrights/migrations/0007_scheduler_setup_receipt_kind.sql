-- Adds the receipt kind 'scheduler_setup' (one receipt per scheduler-setup: token hash and date).
-- SQLite cannot change a CHECK list in place, so the table is rebuilt and every
-- row is copied back unchanged (same seq, same hashes). Foreign keys are checked
-- at COMMIT, so messages.eml_receipt_seq may point at a receipt while the table
-- is dropped; the rows are put back into the renamed table before the COMMIT.
PRAGMA defer_foreign_keys = ON;

CREATE TEMP TABLE receipts_keep AS SELECT * FROM receipts;

CREATE TABLE receipts_new (
  seq            INTEGER PRIMARY KEY,
  kind           TEXT NOT NULL CHECK (kind IN ('outbound_eml','smtp_transcript','inbound_eml','self_copy',
                                               'form_proof','consent','sample_review','human_decision',
                                               'chain_anchor','complaint_pack','purge','upstream_snapshot',
                                               'adchoices_optout','scheduler_setup')),
  ref_table      TEXT,
  ref_id         TEXT,
  content_path   TEXT,
  content_sha256 TEXT NOT NULL,
  meta_json      TEXT NOT NULL,
  created_at     TEXT NOT NULL,
  prev_hash      TEXT NOT NULL,
  row_hash       TEXT NOT NULL UNIQUE
);

DROP TABLE receipts;

ALTER TABLE receipts_new RENAME TO receipts;

INSERT INTO receipts (seq, kind, ref_table, ref_id, content_path, content_sha256,
                      meta_json, created_at, prev_hash, row_hash)
  SELECT seq, kind, ref_table, ref_id, content_path, content_sha256,
         meta_json, created_at, prev_hash, row_hash FROM receipts_keep ORDER BY seq;

DROP TABLE receipts_keep;
