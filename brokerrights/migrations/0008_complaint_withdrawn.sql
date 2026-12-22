-- Gives a withdrawn complaint pack its own row (status 'withdrawn'). The pack an extension
-- withdrew is kept under <name>-withdrawn-N when a new silence rebuilds the pack, so the two
-- packs need two rows: UNIQUE (case_id, reason) becomes a unique index over the live rows only.
-- SQLite cannot change a CHECK list or a constraint in place, so the table is rebuilt and every
-- row is copied back unchanged (same id, same fields).
CREATE TEMP TABLE complaints_keep AS SELECT * FROM complaints;

DROP TABLE complaints;

CREATE TABLE complaints (
  id             INTEGER PRIMARY KEY,
  case_id        INTEGER NOT NULL REFERENCES cases(id),
  authority_code TEXT NOT NULL REFERENCES authorities(code),
  reason         TEXT NOT NULL CHECK (reason IN ('silence_access','silence_erasure','refusal','id_wall','other')),
  pack_dir       TEXT NOT NULL,
  pack_sha256    TEXT NOT NULL,
  status         TEXT NOT NULL CHECK (status IN ('ready','filed_by_human','closed','withdrawn')),
  authority_ref  TEXT,
  filed_at       TEXT,
  created_at     TEXT NOT NULL
);

CREATE UNIQUE INDEX one_live_complaint ON complaints(case_id, reason) WHERE status != 'withdrawn';

INSERT INTO complaints (id, case_id, authority_code, reason, pack_dir, pack_sha256, status,
                        authority_ref, filed_at, created_at)
  SELECT id, case_id, authority_code, reason, pack_dir, pack_sha256, status,
         authority_ref, filed_at, created_at
    FROM complaints_keep ORDER BY id;

DROP TABLE complaints_keep;
