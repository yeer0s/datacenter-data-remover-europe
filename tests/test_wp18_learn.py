"""Tests for WP18: reply-pattern proposals (``learn.py``)."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from brokerrights import classify, cli, db, learn, paths, replysafety, safety
from tests import helpers

PHRASE = "your request has been fully processed"
NOW = "2026-12-01T00:00:00Z"


class TestLearn(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name) / "home"
        env = helpers.clean_env(BR_HOME=str(home))
        env.__enter__()
        self.addCleanup(env.__exit__, None, None, None)
        paths.ensure_home()
        safety.write_default_safety()
        self.conn = db.connect()
        self.addCleanup(self.conn.close)
        db.migrate(self.conn)
        self._n = 0

    # -- helpers -----------------------------------------------------------
    def _broker(self, name):
        self.conn.execute(
            "INSERT INTO brokers (id, name, domains_json, scope, scope_reason, first_seen, "
            "updated_at) VALUES (?, ?, ?, 'in_scope', 'test', ?, ?)",
            (f"d-{name}", name, json.dumps([f"{name}.example"]), NOW, NOW))
        return f"d-{name}"

    def _reply(self, broker, body, cls="erasure_confirmed"):
        """Store one inbound reply as `unknown`, then correct it like `classify set`."""
        from brokerrights import receipts

        self._n += 1
        raw = (f"From: Privacy <privacy@{broker[2:]}.example>\r\nTo: person@example.org\r\n"
               f"Subject: Re: request\r\nMessage-ID: <m{self._n}@{broker[2:]}.example>\r\n"
               "MIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n"
               f"{body}\r\n").encode()
        with db.transaction(self.conn):
            cur = self.conn.execute(
                "INSERT INTO messages (direction, broker_id, message_id_hdr, received_at, "
                "size_bytes, created_at, classification, needs_review) "
                "VALUES ('in', ?, ?, ?, ?, ?, 'unknown', 1)",
                (broker, f"<m{self._n}@{broker[2:]}.example>", NOW, len(raw), NOW))
            pk = int(cur.lastrowid)
            seq = receipts.store(self.conn, "inbound_eml", raw, {}, ref_table="messages",
                                 ref_id=pk, ext="eml")
            self.conn.execute("UPDATE messages SET eml_receipt_seq = ? WHERE id = ?", (seq, pk))
            if cls:
                classify.set_class(self.conn, pk, cls)
        return pk

    def _three(self, template, cls="erasure_confirmed"):
        brokers = [self._broker(n) for n in ("alpha", "beta", "gamma")]
        return [self._reply(b, template.format(b=b[2:]), cls) for b in brokers]

    def _proposals(self):
        return self.conn.execute("SELECT * FROM rule_proposals ORDER BY id").fetchall()

    def _cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["--json", *argv])
        text = out.getvalue().strip()
        return code, (json.loads(text.splitlines()[-1]) if text else None)

    # -- tests -------------------------------------------------------------
    def test_01_three_brokers_share_a_phrase_gives_one_proposal(self):
        ids = self._three("Hello from {b}, " + PHRASE + ". Kind regards")
        # Another human-corrected class sharing a different phrase gets its own proposal.
        for b in ("alpha", "beta", "gamma"):
            self._reply(f"d-{b}", f"Greetings {b}. we found nothing about you in files", "no_data")
        self.assertEqual(learn.propose(self.conn), 2)
        rows = self._proposals()
        by_class = {r["class"]: r for r in rows}
        self.assertEqual(set(by_class), {"erasure_confirmed", "no_data"})
        row = by_class["erasure_confirmed"]
        self.assertEqual((row["phrase"], row["lang"], row["status"]),
                         (PHRASE, "en", "proposed"))
        self.assertEqual(json.loads(row["examples_json"]), ids)
        self.assertEqual(by_class["no_data"]["phrase"], "we found nothing about you in files")
        self.assertEqual(learn.propose(self.conn), 0)  # nothing new on the second run

    def test_02_two_brokers_are_not_enough(self):
        for name in ("alpha", "beta"):
            self._reply(self._broker(name), f"Hello {name}. {PHRASE}. Bye")
        self.assertEqual(learn.propose(self.conn), 0)
        # Two messages from one broker do not count as two brokers either.
        self._reply("d-alpha", f"Again. {PHRASE}. Bye")
        self.assertEqual(learn.propose(self.conn), 0)
        self.assertEqual(self._proposals(), [])

    def test_03_digits_emails_urls_and_subject_values_never_enter_a_phrase(self):
        self.conn.execute("INSERT INTO subjects (label, full_name, country, mandate, created_at) "
                          "VALUES ('me', 'Pessoa Exemplo', 'PT', 'self', ?)", (NOW,))
        self._three("Hello {b}. ticket 4711 is done and person@example.org was told, "
                    "see https://x.example/a/b now. Dear Pessoa Exemplo thank you")
        learn.propose(self.conn)
        phrases = [r["phrase"] for r in self._proposals()]
        for phrase in phrases:
            for bad in ("4711", "@", "/", "http", "example", "pessoa", "exemplo", "ticket"):
                self.assertNotIn(bad, phrase)
        self.assertNotIn("dear pessoa exemplo thank you", phrases)

    def test_04_phrases_already_matched_or_unreviewed_are_not_proposed(self):
        self._three("Hi {b}. the data has been erased from our systems. Bye")  # shipped rule
        learn.propose(self.conn)
        self.assertFalse([r for r in self._proposals()
                          if "erased from our systems" in r["phrase"]])
        # A reply nobody corrected (still unknown) teaches nothing.
        brokers = [self._broker(n) for n in ("delta", "epsilon", "zeta")]
        for b in brokers:
            self._reply(b, f"Plain text {b[2:]}. we shall write you again soon", None)
        before = len(self._proposals())
        learn.propose(self.conn)
        self.assertEqual(len(self._proposals()), before)

    def test_05_at_most_twenty_new_proposals_per_run(self):
        # 30 distinct 3-word phrases, each shared by the same three brokers.
        body = ". ".join(f"alpha{chr(97 + i % 26)}{chr(97 + i // 26)} beta{chr(97 + i % 26)} "
                         f"gamma{chr(97 + i % 26)}" for i in range(30))
        self._three(body)
        self.assertEqual(learn.propose(self.conn), 20)
        self.assertEqual(learn.propose(self.conn), 10)
        self.assertEqual(len(self._proposals()), 30)

    def test_06_hook_reports_the_count(self):
        self._three("Hello {b}. " + PHRASE + ". Bye")
        self.assertEqual(learn.hook(SimpleNamespace(conn=self.conn)), {"proposed": 1})

    def test_07_list_defangs_and_reject_is_open_to_agents(self):
        self._three("Hello {b}. " + PHRASE + ". Bye")
        learn.propose(self.conn)
        code, env = self._cli("learn", "list")  # a non-person: ids and counts, no phrase
        self.assertEqual(code, 0)
        self.assertNotIn("phrase", env["data"]["proposals"][0])
        with helpers.person_at_terminal():
            code, env = self._cli("learn", "list")
        self.assertEqual(code, 0)
        item = env["data"]["proposals"][0]
        self.assertTrue(item["phrase"].startswith("<<UNTRUSTED"))
        self.assertIn(PHRASE, item["phrase"])
        with helpers.clean_env(BR_HOME=str(paths.home()), BR_AGENT="1"):
            code, env = self._cli("learn", "reject", str(item["id"]))
        self.assertEqual(code, 0, env)
        self.assertEqual(self._proposals()[0]["status"], "rejected")
        self.assertIsNotNone(self._proposals()[0]["decided_at"])
        self.assertEqual(self._cli("learn", "reject", str(item["id"]))[0], 2)  # already decided

    def test_08_accept_is_human_only_and_writes_the_local_rule(self):
        self._three("Hello {b}. " + PHRASE + ". Bye")
        learn.propose(self.conn)
        pid = self._proposals()[0]["id"]
        target = paths.home() / "rules.local.json"
        with helpers.clean_env(BR_HOME=str(paths.home()), BR_AGENT="1"):
            code, _ = self._cli("learn", "accept", str(pid))
        self.assertEqual(code, 30)
        self.assertFalse(target.exists())
        self.assertEqual(self._proposals()[0]["status"], "proposed")

        with helpers.human_gate_passes():
            self.assertEqual(self._cli("learn", "accept", str(pid), "--weight", "3")[0], 2)
            code, env = self._cli("learn", "accept", str(pid), "--weight", "2")
        self.assertEqual(code, 0, env)
        entries = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(entries, [{
            "id": "local.en.erasure_confirmed.1",
            "re": r"your\s+request\s+has\s+been\s+fully\s+processed",
            "w": 2, "negation_sensitive": True}])
        self.assertEqual(self._proposals()[0]["status"], "accepted")
        receipt = self.conn.execute(
            "SELECT * FROM receipts WHERE kind = 'human_decision' AND ref_table = 'rule_proposals'"
        ).fetchone()
        self.assertIsNotNone(receipt)

        text = "Good news: your request has been fully processed."
        prepared = replysafety.Prepared(text=text, excerpt="", links=[], attachments=[],
                                        flags=set(), auto_submitted=False)
        result = classify.classify(prepared, rules=classify.load_rules())
        self.assertEqual(result.cls, "erasure_confirmed")
        self.assertIn("local.en.erasure_confirmed.1", result.rule_ids)

    def test_09_a_second_accept_appends_with_the_next_number(self):
        self._three("Hello {b}. " + PHRASE + ". Bye")
        learn.propose(self.conn)
        for b in ("alpha", "beta", "gamma"):
            self._reply(f"d-{b}", f"Ola {b}. the file about you was closed today. Bye",
                        "erasure_confirmed")
        learn.propose(self.conn)
        ids = [r["id"] for r in self._proposals()]
        self.assertEqual(len(ids), 2)
        with helpers.human_gate_passes():
            for pid in ids:
                self.assertEqual(self._cli("learn", "accept", str(pid))[0], 0)
        entries = json.loads((paths.home() / "rules.local.json").read_text(encoding="utf-8"))
        self.assertEqual([e["id"] for e in entries],
                         ["local.en.erasure_confirmed.1", "local.en.erasure_confirmed.2"])

    def test_10_a_broken_local_file_is_never_overwritten(self):
        self._three("Hello {b}. " + PHRASE + ". Bye")
        learn.propose(self.conn)
        target = paths.home() / "rules.local.json"
        target.write_text("{not json", encoding="utf-8")
        with helpers.human_gate_passes():
            code, _ = self._cli("learn", "accept", str(self._proposals()[0]["id"]))
        self.assertEqual(code, 2)
        self.assertEqual(target.read_text(encoding="utf-8"), "{not json")
        self.assertEqual(self._proposals()[0]["status"], "proposed")


if __name__ == "__main__":
    unittest.main()
