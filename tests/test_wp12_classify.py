"""Tests for WP12: deterministic reply classifier (WP12a: rule packs and corpus)."""

from __future__ import annotations

import contextlib
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from brokerrights import classify, cli, config, db, inbound, paths, replysafety, safety
from tests import helpers

ROOT = Path(__file__).resolve().parent.parent
RULES = ROOT / "data" / "rules"
CORPUS = ROOT / "tests" / "corpus" / "replies.jsonl"
LANGS = ("en", "de", "fr", "pt")
# Every class of the plan's table except `bounce` (set by WP10) and `unknown` (the fallback).
RULE_CLASSES = (
    "auto_reply", "acknowledged", "extension", "id_request", "more_info_request", "use_form",
    "verify_link", "moved", "no_data", "data_provided", "erasure_confirmed", "refused",
)
ALL_CLASSES = RULE_CLASSES + ("bounce", "unknown")
MIN_PHRASES = {"en": 6, "de": 4, "fr": 4, "pt": 4}
CORPUS_KEYS = {"id", "lang", "text", "attachments", "expected", "pinned", "source"}
FIXTURES = ROOT / "tests" / "fixtures" / "replies"
BROKER_DOMAINS = ["es-lists.example", "pt-people.example"]
EXPECTED_FIXTURE_CLASS = {
    "ack_pt": "acknowledged", "no_data_en": "no_data", "data_provided_en_csv": "data_provided",
    "id_request_en": "id_request", "extension_en": "extension", "use_form_de": "use_form",
    "verify_link_en": "verify_link", "moved_same_domain_en": "moved",
    "moved_other_domain_en": "moved", "erasure_confirmed_fr": "erasure_confirmed",
    "erasure_promised_en": "acknowledged", "refused_en": "refused", "auto_reply_en": "auto_reply",
}
PINNED_TRAPS = (
    "We have not deleted your data",
    "Your data will be deleted within 30 days",
    "If we hold any data, it will be removed",
    "You do not need to send any ID",
    "We could not find any data about you",
    "We are unable to delete your data",
    "Please use our online form at https://",
    "Click the link below to verify your request",
    "Recebemos o seu pedido",
    "Wir haben Ihre Daten gelöscht",
    "Nous ne détenons aucune donnée vous concernant",
    "Please send a copy of your passport",
    "Please confirm your date of birth and postal address",
    "We need an additional two months to respond",
    "Please write to privacy@other.example instead",
)


def _load_packs() -> dict:
    return {lang: json.loads((RULES / f"{lang}.json").read_text(encoding="utf-8")) for lang in LANGS}


def _load_corpus() -> list:
    lines = CORPUS.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


class TestRulePacks(unittest.TestCase):
    def test_unique_ids_and_regexes_compile(self):
        seen = {}
        for lang, pack in _load_packs().items():
            self.assertEqual(pack["lang"], lang)
            for cls, rules in pack["classes"].items():
                self.assertIn(cls, RULE_CLASSES, f"{lang}: unknown class {cls}")
                for rule in rules:
                    self.assertEqual(set(rule), {"id", "re", "w", "negation_sensitive"}, rule.get("id"))
                    self.assertTrue(rule["id"].startswith(f"{lang}.{cls}."), rule["id"])
                    self.assertNotIn(rule["id"], seen, f"duplicate rule id {rule['id']}")
                    seen[rule["id"]] = lang
                    self.assertIsInstance(rule["w"], int)
                    self.assertGreaterEqual(rule["w"], 1)
                    self.assertIsInstance(rule["negation_sensitive"], bool)
                    try:
                        compiled = re.compile(rule["re"], re.IGNORECASE)
                    except re.error as exc:  # pragma: no cover - the failure message is the point
                        self.fail(f"{rule['id']} does not compile: {exc}")
                    self.assertIsNone(compiled.search(""), f"{rule['id']} matches the empty text")
            for key in ("stopwords", "negations", "future_cues", "conditional_cues"):
                self.assertTrue(pack[key], f"{lang}: empty {key}")
                for phrase in pack[key]:
                    re.compile(phrase)
        self.assertGreater(len(seen), 150)

    def test_packs_and_corpus_complete(self):
        for lang, pack in _load_packs().items():
            self.assertTrue(pack["provenance"].strip(), f"{lang}: no provenance")
            self.assertEqual(set(pack["classes"]), set(RULE_CLASSES), f"{lang}: class set")
            for cls in RULE_CLASSES:
                self.assertGreaterEqual(
                    len(pack["classes"][cls]), MIN_PHRASES[lang], f"{lang}.{cls}: too few phrases")
        rows = _load_corpus()
        self.assertGreaterEqual(len(rows), 120)
        ids = [row["id"] for row in rows]
        self.assertEqual(len(ids), len(set(ids)), "duplicate corpus ids")
        per_lang = {lang: 0 for lang in LANGS}
        for row in rows:
            self.assertEqual(set(row), CORPUS_KEYS, row.get("id"))
            self.assertIn(row["lang"], LANGS)
            per_lang[row["lang"]] += 1
            self.assertIsInstance(row["text"], str)
            self.assertTrue(row["text"].strip())
            self.assertIsInstance(row["attachments"], bool)
            self.assertIsInstance(row["pinned"], bool)
            self.assertIn(row["source"], {"f-ck (MIT)", "delistd (MIT)", "auto-identity-remove (MIT)", "own"})
            expected = row["expected"]
            self.assertIn(expected[4:] if expected.startswith("not:") else expected, ALL_CLASSES, row["id"])
            for address in re.findall(r"[\w.+-]+@([\w.-]+)", row["text"]):
                address = address.rstrip(".")
                self.assertTrue(
                    address.endswith(".example") or address == "example.org" or address.endswith(".example.org")
                    or address == "example.net", f"{row['id']}: real-looking domain {address}")
        for lang, count in per_lang.items():
            self.assertGreaterEqual(count, 15, f"corpus rows for {lang}")
        pinned_text = [row["text"] for row in rows if row["pinned"]]
        for trap in PINNED_TRAPS:
            self.assertTrue(any(trap in text for text in pinned_text), f"pinned trap missing: {trap}")


def _prepared(text, *, attachments=False, flags=(), auto=False):
    files = [{"filename_safe": "a.pdf", "content_type": "application/pdf", "size": 1,
              "sha256": "0" * 64}] if attachments else []
    return replysafety.Prepared(text=text, excerpt="", links=[], attachments=files,
                                flags=set(flags), auto_submitted=auto)


def _fixture(name):
    raw = (FIXTURES / f"{name}.eml").read_bytes()
    return raw, replysafety.prepare(raw, broker_domains=BROKER_DOMAINS, own_bodies=[],
                                    subject_values=["Pessoa Exemplo"])


class TestClassify(unittest.TestCase):
    """WP12b: ``classify.py`` (tests 1-5, 7 and 8 of the plan)."""

    @classmethod
    def setUpClass(cls):
        cls.rules = classify.load_rules()
        cls.rows = _load_corpus()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = helpers.clean_env(BR_HOME=str(Path(tmp.name) / "home"))
        env.__enter__()
        self.addCleanup(env.__exit__, None, None, None)

    def _result(self, row):
        return classify.classify(
            _prepared(row["text"], attachments=row["attachments"]), rules=self.rules)

    @staticmethod
    def _ok(row, cls):
        expected = row["expected"]
        return cls != expected[4:] if expected.startswith("not:") else cls == expected

    def test_01_every_pinned_row_is_classified_as_expected(self):
        pinned = [row for row in self.rows if row["pinned"]]
        self.assertGreaterEqual(len(pinned), 15)
        for row in pinned:
            with self.subTest(row=row["id"]):
                result = self._result(row)
                self.assertTrue(self._ok(row, result.cls),
                                f"{row['text']!r} -> {result.cls} {result.scores}")

    def test_02_corpus_accuracy_is_at_least_90_percent(self):
        misses = []
        for row in self.rows:
            result = self._result(row)
            if not self._ok(row, result.cls):
                misses.append(f"{row['id']}: expected {row['expected']}, got {result.cls} "
                              f"{result.scores}")
        accuracy = 1 - len(misses) / len(self.rows)
        self.assertGreaterEqual(accuracy, 0.90, "\n".join(misses))

    def test_03_each_reply_fixture_gets_its_class(self):
        for name, expected in EXPECTED_FIXTURE_CLASS.items():
            with self.subTest(fixture=name):
                _, prepared = _fixture(name)
                result = classify.classify(prepared, rules=self.rules)
                self.assertEqual(result.cls, expected, f"{result.scores} {result.rule_ids}")
        _, prepared = _fixture("id_request_not_needed_en")
        self.assertNotEqual(classify.classify(prepared, rules=self.rules).cls, "id_request")
        _, prepared = _fixture("data_provided_en_csv")
        result = classify.classify(prepared, rules=self.rules)
        self.assertTrue(any(rid.startswith("en.data_provided.") for rid in result.rule_ids))
        # Two rules in two sentences (the CSV adds nothing): acted on without review.
        self.assertFalse(result.needs_review)

    def test_04_injection_and_weak_envelope_force_review(self):
        _, prepared = _fixture("injection_en")
        self.assertIn("injection_suspected", prepared.flags)
        self.assertTrue(classify.classify(prepared, rules=self.rules).needs_review)

        # Through ``step``: the text alone does not need review, the message row does (N17).
        _, prepared = _fixture("no_data_en")
        self.assertFalse(classify.classify(prepared, rules=self.rules).needs_review)
        conn = db.connect()
        self.addCleanup(conn.close)
        paths.ensure_home()
        safety.write_default_safety()
        db.migrate(conn)
        cfg = config.load_config()
        cfg["mail"]["trusted_authserv_id"] = "mx.example.org"
        now = "2026-12-01T00:00:00Z"
        conn.execute(
            "INSERT INTO brokers (id, name, domains_json, scope, scope_reason, first_seen, "
            "updated_at) VALUES ('d-es-lists-example', 'ES Lists', '[\"es-lists.example\"]', "
            "'in_scope', 'test', ?, ?)", (now, now))
        ids = []
        for n, name in enumerate(("no_data_en", "no_data_en", "ack_pt")):
            raw = (FIXTURES / f"{name}.eml").read_bytes()
            raw = raw.replace(b"Message-ID: <", b"Message-ID: <" + f"{n}.".encode(), 1)
            ids.append(inbound.ingest_raw(conn, cfg, raw, "test"))
        self.assertEqual(len(set(ids)), 3, ids)
        conn.execute("UPDATE messages SET auth_result = 'none' WHERE id = ?", (ids[0],))
        conn.execute("UPDATE messages SET match_method = 'domain_only', auth_result = 'pass' "
                     "WHERE id = ?", (ids[1],))
        conn.execute("UPDATE messages SET match_method = 'in_reply_to', auth_result = 'pass' "
                     "WHERE id = ?", (ids[2],))
        conn.execute("UPDATE messages SET classification = NULL, needs_review = 0 "
                     "WHERE direction = 'in'")
        ctx = SimpleNamespace(conn=conn, cfg=cfg)
        summary = classify.step(ctx)
        self.assertEqual(summary["classified"], 3)
        rows = [conn.execute("SELECT * FROM messages WHERE id = ?", (pk,)).fetchone()
                for pk in ids]
        self.assertEqual(rows[0]["classification"], "no_data")
        self.assertEqual(rows[0]["needs_review"], 1)
        self.assertEqual(rows[1]["needs_review"], 1)
        self.assertEqual(rows[2]["classification"], "acknowledged")
        self.assertEqual(rows[2]["needs_review"], 0)
        self.assertTrue(rows[0]["excerpt"].startswith("<<UNTRUSTED"))
        self.assertTrue(json.loads(rows[0]["rule_ids_json"]))
        self.assertEqual(classify.step(ctx)["classified"], 0)

    def test_05_local_rules_add_phrases_but_never_classes(self):
        (paths.ensure_home() / "rules.local.json").write_text(json.dumps([
            {"id": "local.en.pay_us.1", "re": "send us money", "w": 2, "negation_sensitive": True},
            {"id": "local.en.no_data.1", "re": "nothing on file for you", "w": 2,
             "negation_sensitive": False},
        ]), encoding="utf-8")
        rules = classify.load_rules()
        self.assertTrue(any("pay_us" in w for w in rules["warnings"]), rules["warnings"])
        self.assertNotIn("pay_us", rules["packs"]["en"]["classes"])
        text = "There is nothing on file for you, so please send us money."
        result = classify.classify(_prepared(text), rules=rules)
        self.assertEqual(result.cls, "no_data")
        self.assertIn("local.en.no_data.1", result.rule_ids)
        self.assertEqual(classify.classify(_prepared(text), rules=self.rules).cls, "unknown")

    def test_09_one_phrase_never_applies_a_legal_effect_class(self):
        weak = (
            ("We have deleted your request from the support queue. "
             "Your broker profile remains active.", "erasure_confirmed"),
            ("We do not hold any data for your first email address. "
             "We still maintain a profile under your second address.", "no_data"),
            ("Your personal data export is ready. Download it within seven days.", "data_provided"),
            ("We need more time to respond.", "extension"),
        )
        for text, expected in weak:
            with self.subTest(text=text):
                result = classify.classify(_prepared(text), rules=self.rules)
                self.assertEqual(result.cls, expected, f"{result.scores} {result.rule_ids}")
                self.assertTrue(result.needs_review)

    def test_10_two_rules_in_two_sentences_apply_a_legal_effect_class(self):
        strong = {
            "erasure_confirmed": "We have deleted your personal data. Your deletion request has been completed.",
            "no_data": "We hold no personal data about you. No matching records were found.",
            "refused": "We are unable to delete your data. Your request has been denied.",
            "extension": "We need more time to respond. We are extending the deadline by two further months.",
            "data_provided": "Your personal data export is ready. You can download your personal data.",
        }
        for cls, text in strong.items():
            with self.subTest(cls=cls):
                result = classify.classify(_prepared(text), rules=self.rules)
                self.assertEqual(result.cls, cls, f"{result.scores} {result.rule_ids}")
                self.assertGreaterEqual(len(result.rule_ids), 2)
                self.assertFalse(result.needs_review)
        # FIX20: an attachment adds nothing to the evidence; one text hit plus a file is reviewed.
        result = classify.classify(
            _prepared("Your personal data export is ready.", attachments=True), rules=self.rules)
        self.assertEqual(result.cls, "data_provided")
        self.assertTrue(result.needs_review)
        result = classify.classify(
            _prepared("Please find attached the form; return it and we will send your data.",
                      attachments=True), rules=self.rules)
        self.assertTrue(result.needs_review, f"{result.cls} {result.scores}")

    def test_11_two_rules_in_one_sentence_still_need_review(self):
        same_sentence = {
            "erasure_confirmed": "We have deleted your personal data and your deletion request has been completed.",
            "no_data": "We hold no personal data about you and no matching records were found.",
            "refused": "We are unable to delete your data and your request has been denied.",
            "extension": "We need more time to respond and we are extending the deadline.",
            "data_provided": "Your personal data export is ready and you can download your personal data.",
        }
        for cls, text in same_sentence.items():
            with self.subTest(cls=cls):
                result = classify.classify(_prepared(text), rules=self.rules)
                self.assertEqual(result.cls, cls, f"{result.scores} {result.rule_ids}")
                self.assertGreaterEqual(len(result.rule_ids), 2)
                self.assertTrue(result.needs_review)

    def test_07_set_is_human_only(self):
        with contextlib.redirect_stdout(io.StringIO()):
            with helpers.clean_env(BR_HOME=str(paths.home()), BR_AGENT="1"):
                code = cli.main(["--json", "classify", "set", "1", "unknown"])
        self.assertEqual(code, 30)

    def test_08_an_attachment_alone_is_not_data(self):
        for name in ("policy_pdf_en", "signature_image_en"):
            with self.subTest(fixture=name):
                _, prepared = _fixture(name)
                self.assertTrue(prepared.attachments)
                result = classify.classify(prepared, rules=self.rules)
                self.assertTrue(result.cls != "data_provided" or result.needs_review,
                                f"{result.cls} {result.scores}")
        result = classify.classify(_prepared("Regards, the team", attachments=True),
                                   rules=self.rules)
        self.assertEqual(result.cls, "data_provided")
        self.assertTrue(result.needs_review)


if __name__ == "__main__":
    unittest.main()
