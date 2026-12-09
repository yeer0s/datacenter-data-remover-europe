"""Tests for WP19: exposure report and opt-in breach source (``exposure.py`` first)."""

from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from brokerrights import breach, db, exposure, paths, safety
from tests import helpers

NOW = "2026-12-01T00:00:00Z"
EMAIL = "person@example.org"


class TestExposure(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        env = helpers.clean_env(BR_HOME=str(self.home))
        env.__enter__()
        self.addCleanup(env.__exit__, None, None, None)
        paths.ensure_home()
        safety.write_default_safety()
        self.conn = db.connect()
        self.addCleanup(self.conn.close)
        db.migrate(self.conn)
        self.conn.execute(
            "INSERT INTO subjects (id, label, full_name, country, language, mandate, created_at) "
            "VALUES (1, 'me', 'Pessoa Exemplo', 'PT', 'en', 'self', ?)", (NOW,))
        self.conn.execute(
            "INSERT INTO subject_identifiers (subject_id, kind, value, send_policy) "
            "VALUES (1, 'email', ?, 'always')", (EMAIL,))
        for name, scope in (("a", "in_scope"), ("b", "in_scope"), ("c", "in_scope"),
                            ("d", "in_scope"), ("e", "unknown_scope"), ("f", "out_of_scope")):
            self.conn.execute(
                "INSERT INTO brokers (id, name, domains_json, scope, scope_reason, first_seen, "
                "updated_at) VALUES (?, ?, ?, ?, 'test', ?, ?)",
                (f"d-{name}", name, json.dumps([f"{name}.example"]), scope, NOW, NOW))
        stages = {"a": "closed_by_human", "b": "closed_no_data", "c": "escalation_ready",
                  "d": "closed_claimed_erased"}
        for n, (name, stage) in enumerate(stages.items(), start=1):
            self.conn.execute(
                "INSERT INTO cases (id, ref, subject_id, broker_id, stage, opened_at, updated_at) "
                "VALUES (?, ?, 1, ?, ?, ?, ?)", (n, f"BR-TEST000{n}", f"d-{name}", stage, NOW, NOW))

    def _incident(self, broker, case, kind, detail, source="reply"):
        self.conn.execute(
            "INSERT INTO incidents (subject_id, broker_id, case_id, kind, source, detail_json, "
            "opened_at) VALUES (1, ?, ?, ?, ?, ?, ?)",
            (broker, case, kind, source, json.dumps(detail), NOW))

    def test_report_counts_and_no_subject_email(self):
        for broker, case in (("d-a", 1), ("d-d", 4)):
            self._incident(broker, case, "data_held", {
                "attachments": [{"filename_safe": "export.csv", "size": 10}],
                "excerpt": f"We hold your data for {EMAIL}."})
        self._incident("d-b", 2, "no_data_claimed", {})
        self._incident("d-c", 3, "silence", {"reason": "silence_access"}, source="deadline")
        self._incident("d-a", 1, "named_controller", {"domain": "other.example"})

        data = exposure.report(self.conn, 1)

        self.assertEqual(data["subject"], "me")
        self.assertEqual(data["scope"], {"in_scope": 4, "unknown_scope": 1,
                                         "out_of_scope": 1, "excluded": 0})
        self.assertEqual(data["incidents_by_kind"], {
            "data_held": 2, "no_data_claimed": 1, "silence": 1, "named_controller": 1})
        self.assertEqual(data["cases_by_stage"]["closed_no_data"], 1)
        self.assertEqual(len(data["data_held"]), 2)
        self.assertEqual(data["data_held"][0]["attachments"][0]["filename_safe"], "export.csv")
        self.assertEqual([s["broker_id"] for s in data["silent"]], ["d-c"])
        self.assertEqual(data["named_controllers"][0]["domain"], "other.example")
        self.assertEqual(data["claimed_erased"][0]["label"], "claimed")
        self.assertEqual(data["claimed_erased"][0]["broker_id"], "d-d")

        text = json.dumps(data)
        self.assertNotIn(EMAIL, text)
        self.assertNotIn("Pessoa Exemplo", text)

        json_path, html_path = exposure.write(data)
        self.assertEqual(json_path.parent, paths.home() / "reports")
        self.assertEqual(json.loads(json_path.read_text(encoding="utf-8")), data)
        page = html_path.read_text(encoding="utf-8")
        self.assertIn("d-c", page)
        self.assertNotIn(EMAIL, page)


class TestBreach(unittest.TestCase):
    PATH = "/api/v3/breachedaccount/"
    HIBP_CFG = {"routine": {"breach_source": "hibp"}}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        env = helpers.clean_env(BR_HOME=str(self.home), BR_HIBP_API_KEY="test-key-123")
        env.__enter__()
        self.addCleanup(env.__exit__, None, None, None)
        paths.ensure_home()
        helpers.enable_test_mode(self.home)
        safety.write_default_safety()
        self.conn = db.connect()
        self.addCleanup(self.conn.close)
        db.migrate(self.conn)
        self.conn.execute(
            "INSERT INTO subjects (id, label, full_name, country, language, mandate, created_at) "
            "VALUES (1, 'me', 'Pessoa Exemplo', 'PT', 'en', 'self', ?)", (NOW,))
        for email in (EMAIL, "person2@example.org"):
            self.conn.execute(
                "INSERT INTO subject_identifiers (subject_id, kind, value, send_policy) "
                "VALUES (1, 'email', ?, 'always')", (email,))
        self.conn.execute(
            "INSERT INTO brokers (id, name, domains_json, scope, scope_reason, first_seen, "
            "updated_at) VALUES ('d-a', 'a', ?, 'in_scope', 'test', ?, ?)",
            (json.dumps(["a.example"]), NOW, NOW))

    def _consent(self, third_parties):
        self.conn.execute(
            "INSERT INTO consents (subject_id, granted_at, safety_sha256, config_sha256, "
            "summary_json, summary_sha256, third_parties_json) VALUES (1, ?, 'x', 'y', '{}', 'z', ?)",
            (NOW, json.dumps(third_parties)))

    def _ctx(self, today="2026-12-01", network=True, cfg=None):
        return SimpleNamespace(
            conn=self.conn, cfg=self.HIBP_CFG if cfg is None else cfg, network=network,
            today=dt.date.fromisoformat(today), warnings=[],
            usable_subjects=self.conn.execute("SELECT * FROM subjects").fetchall())

    def _run(self, fake, ctx):
        with mock.patch.object(breach, "API_URL", fake.url(self.PATH)):
            return breach.hook(ctx)

    def _count(self, table):
        return self.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_hook_one_call_per_email_and_incidents_once(self):
        self._consent(["github-raw", "hibp"])
        listed = [
            {"Name": "Alpha", "Domain": "a.example", "BreachDate": "2020-01-02",
             "DataClasses": ["Email addresses", "Passwords"]},
            {"Name": "Beta", "Domain": "unknown.example", "BreachDate": "2021-05-06",
             "DataClasses": ["Email addresses"]},
        ]
        # person@example.org has breaches; person2@example.org gets the fake's 404.
        routes = {self.PATH + "person%40example.org": listed}

        with helpers.FakeHTTP(routes) as fake:
            off = self._ctx(cfg={"routine": {"breach_source": "none"}})
            self.assertIn("skipped", self._run(fake, off))
            self.assertEqual(fake.requests, [])

            first = self._run(fake, self._ctx())
            self.assertEqual(len(fake.requests), 2)
            self.assertEqual({r[0] for r in fake.requests},
                             {self.PATH + "person%40example.org",
                              self.PATH + "person2%40example.org"})
            for _path, query, headers in fake.requests:
                sent = {k.lower(): v for k, v in headers.items()}
                self.assertIn("truncateResponse=false", query)
                self.assertEqual(sent.get("hibp-api-key"), "test-key-123")
                self.assertTrue(sent.get("user-agent", "").startswith("brokerrights/"))
            self.assertEqual(first["new_incidents"], 2)

            # Within 30 days: no new call.
            self._run(fake, self._ctx(today="2026-12-20"))
            self.assertEqual(len(fake.requests), 2)

            # After 30 days: asked again, nothing new is recorded.
            again = self._run(fake, self._ctx(today="2027-01-05"))
            self.assertEqual(len(fake.requests), 4)
            self.assertEqual(again["new_incidents"], 0)

        self.assertEqual(self._count("incidents"), 2)
        rows = self.conn.execute(
            "SELECT broker_id, source, detail_json FROM incidents ORDER BY id").fetchall()
        self.assertEqual([r["source"] for r in rows], ["breach_source", "breach_source"])
        self.assertEqual(json.loads(rows[0]["detail_json"]), {
            "name": "Alpha", "domain": "a.example", "date": "2020-01-02",
            "data_classes": ["Email addresses", "Passwords"]})
        self.assertEqual(rows[0]["broker_id"], "d-a")
        self.assertIsNone(rows[1]["broker_id"])
        task_rows = self.conn.execute(
            "SELECT payload_json FROM human_tasks WHERE kind = 'breach_followup' ORDER BY id"
        ).fetchall()
        self.assertEqual([json.loads(t[0])["suggestion"] for t in task_rows],
                         ["brokers include d-a", "brokers add"])

    def test_no_calls_without_hibp_consent(self):
        self._consent(["cloudflare-dns", "github-raw"])
        with helpers.FakeHTTP({self.PATH + "person%40example.org": [{"Name": "Alpha"}]}) as fake:
            result = self._run(fake, self._ctx())
            self.assertEqual(fake.requests, [])
            self.assertEqual(result["calls"], 0)
            self.assertEqual(result["skipped"][0]["reason"], "no hibp consent")

            # The other two conditions: no network, no key.
            self._consent(["hibp"])
            self._run(fake, self._ctx(network=False))
            os.environ.pop("BR_HIBP_API_KEY")
            self._run(fake, self._ctx())
            self.assertEqual(fake.requests, [])
        self.assertEqual(self._count("incidents"), 0)


if __name__ == "__main__":
    unittest.main()
