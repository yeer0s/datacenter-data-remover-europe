-- Adds the human task kind 'erasure_draft' (a drafted erasure letter waiting for release).
-- SQLite cannot change a CHECK list in place, so the table is rebuilt and every
-- row is copied back unchanged (same id, same payload). A draft task an earlier
-- build stored as 'more_info' (task_key 'erasure_draft:...') moves to the new kind.
CREATE TEMP TABLE human_tasks_keep AS SELECT * FROM human_tasks;

DROP TABLE human_tasks;

CREATE TABLE human_tasks (
  id            INTEGER PRIMARY KEY,
  kind          TEXT NOT NULL CHECK (kind IN ('web_form','verify_link','id_request','more_info','new_address',
                                              'contact_change','review_reply','unknown_outcome','complaint_filing',
                                              'dead_address','named_controller','breach_followup','learned_rule',
                                              'new_broker','erasure_draft')),
  case_id       INTEGER REFERENCES cases(id),
  broker_id     TEXT REFERENCES brokers(id),
  task_key      TEXT NOT NULL DEFAULT '',
  payload_json  TEXT NOT NULL,
  status        TEXT NOT NULL CHECK (status IN ('open','done','dismissed')),
  decision_json TEXT,
  created_at    TEXT NOT NULL,
  done_at       TEXT
);

CREATE UNIQUE INDEX one_open_task ON human_tasks(kind, IFNULL(case_id,-1), IFNULL(broker_id,''), task_key) WHERE status='open';

INSERT INTO human_tasks (id, kind, case_id, broker_id, task_key, payload_json, status,
                         decision_json, created_at, done_at)
  SELECT id,
         CASE WHEN kind = 'more_info' AND substr(task_key, 1, 14) = 'erasure_draft:'
              THEN 'erasure_draft' ELSE kind END,
         case_id, broker_id, task_key, payload_json, status, decision_json, created_at, done_at
    FROM human_tasks_keep ORDER BY id;

DROP TABLE human_tasks_keep;
