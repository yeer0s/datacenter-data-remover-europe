"""Tests for WP20: ES, FR, DE, IT, NL templates (WP20a) and rule packs (WP20b)."""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from brokerrights import classify, drafting, replysafety

from .helpers import human_gate_passes
from .test_wp07_drafting import (
    _add_subject,
    _fake_review,
    _insert_broker,
    _run_cli,
    database,
    temp_home,
)

ROOT = Path(__file__).resolve().parents[1]
NEW_LANGS = ("es", "fr", "de", "it", "nl")
ALL_LANGS = ("en", "pt") + NEW_LANGS
KINDS = (
    "access",
    "erasure_objection",
    "reminder",
    "id_wall_reply",
    "readdress",
    "objection_dm",
    "withdraw_consent",
    "complaint",
)
COUNTRY = {"en": "IE", "pt": "PT", "es": "ES", "fr": "FR", "de": "DE", "it": "IT", "nl": "NL"}


def _seed_brokers(conn):
    for lang in ALL_LANGS:
        _insert_broker(
            conn,
            f"d-{lang}-people-example",
            f"{lang.upper()} People",
            f"{lang}-people.example",
            COUNTRY[lang],
            lang,
            contact=f"privacy@{lang}-people.example",
        )


def _broker(conn, lang):
    return conn.execute(
        "SELECT * FROM brokers WHERE id = ?", (f"d-{lang}-people-example",)
    ).fetchone()


class TestTemplates(unittest.TestCase):
    """WP20a: the five new template languages."""

    def test_01_every_new_template_exists_and_uses_only_allowed_placeholders(self):
        # PLAN.md WP20 test 1.
        root = Path(drafting.TEMPLATES_DIR)
        index = json.loads((root / "index.json").read_text(encoding="utf-8"))
        for lang in NEW_LANGS:
            for kind in KINDS:
                path = root / lang / f"{kind}.txt"
                self.assertTrue(path.is_file(), f"missing {lang}/{kind}.txt")
                text = path.read_text(encoding="utf-8")
                self.assertTrue(text.strip(), f"{lang}/{kind}.txt is empty")
                names = set(re.findall(r"\$([A-Za-z_][A-Za-z0-9_]*)", text))
                allowed = (
                    drafting.COMPLAINT_PLACEHOLDERS
                    if kind == "complaint"
                    else drafting.LETTER_PLACEHOLDERS
                )
                self.assertTrue(
                    names <= allowed,
                    f"{lang}/{kind}.txt uses unknown placeholders: {sorted(names - allowed)}",
                )
                # Same placeholders as the EN template, so the same data fills it.
                en_text = (root / "en" / f"{kind}.txt").read_text(encoding="utf-8")
                en_names = set(re.findall(r"\$([A-Za-z_][A-Za-z0-9_]*)", en_text))
                self.assertEqual(names, en_names, f"{lang}/{kind}.txt placeholders differ from EN")
                if kind != "complaint":
                    self.assertTrue(text.startswith("Subject: "), f"{lang}/{kind}.txt")
                    self.assertIn("[$ref]", text.splitlines()[0])
                # B07: no quotation marks around legal text.
                self.assertNotIn('"', text, f"{lang}/{kind}.txt has a double quote")
                for mark in ("“", "”", "„", "«", "»"):
                    self.assertNotIn(mark, text, f"{lang}/{kind}.txt has a quotation mark")
                # Index entry: draft, B07 note, same legal ids as EN.
                entry = index[f"{lang}/{kind}"]
                self.assertEqual(entry["status"], "draft")
                self.assertIn("B07", entry["note"])
                self.assertEqual(entry["legal_ids"], index[f"en/{kind}"]["legal_ids"])

        self.assertEqual(
            sorted(p.name for p in root.iterdir() if p.is_dir()), sorted(ALL_LANGS)
        )
        self._check_access_renders_in_every_new_language()

    def _check_access_renders_in_every_new_language(self):
        # The letters fill and leave no placeholder behind.
        with temp_home():
            with database() as conn:
                subject_id = _add_subject(conn)
                _seed_brokers(conn)
                for lang in NEW_LANGS:
                    request = {
                        "ref": "BR-A2345672-01",
                        "kind": "access",
                        "language": lang,
                        "subject_id": subject_id,
                        "broker_id": f"d-{lang}-people-example",
                        "parent_ref": "",
                    }
                    subject_line, body = drafting.render(conn, request, dry=True)
                    text = subject_line + "\n" + body
                    self.assertNotIn("$", text, lang)
                    self.assertIn("BR-A2345672-01", subject_line)
                    self.assertIn("Pessoa Exemplo", body)
                    self.assertIn("person@example.org", body)
                    self.assertNotIn("Subject:", body)

    def test_03_language_falls_back_to_en_until_approved(self):
        # PLAN.md WP20 test 3.
        with temp_home():
            with database() as conn:
                _add_subject(conn)
                _seed_brokers(conn)
                es = _broker(conn, "es")
                self.assertEqual(drafting.letter_language(es, conn, dry=False), "en")
                self.assertEqual(drafting.letter_language(es, conn, dry=True), "es")
                _fake_review(conn, ["es"])
                self.assertEqual(drafting.letter_language(es, conn, dry=False), "es")

    def test_04_samples_show_every_language_and_approval_is_per_language(self):
        # PLAN.md WP20 test 4 (M13, E5).
        with temp_home() as home:
            with database() as conn:
                _add_subject(conn)
                _seed_brokers(conn)

            code, _output = _run_cli(["--json", "samples"])
            self.assertEqual(code, 0)
            folder = home / "outbox" / "samples"
            files = sorted(folder.glob("*.eml"))
            # M9: every letter kind of every language, not one letter per language.
            kinds = drafting.kinds_with_templates("en")
            self.assertEqual(len(kinds), 8)
            self.assertEqual(len(files), len(kinds) * len(ALL_LANGS))
            names = sorted(path.name for path in files)
            for lang in ALL_LANGS:
                self.assertEqual(drafting.kinds_with_templates(lang), kinds)
                for kind in kinds:
                    self.assertIn(f"{kind}-{lang}.eml", names)
            manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(sorted(manifest["languages"]), sorted(ALL_LANGS))
            self.assertEqual(
                sorted((s["kind"], s["lang"]) for s in manifest["samples"]),
                sorted((k, lang) for k in kinds for lang in ALL_LANGS))
            self.assertEqual(manifest["templates_sha256"], drafting.templates_sha256())

            with human_gate_passes():
                code, _output = _run_cli(
                    ["--json", "samples", "approve", "--lang", "en", "--lang", "es"]
                )
            self.assertEqual(code, 0)

            with database() as conn:
                self.assertEqual(drafting.approved_langs(conn), {"en", "es"})
                self.assertEqual(
                    drafting.letter_language(_broker(conn, "fr"), conn, dry=False), "en"
                )
                self.assertEqual(
                    drafting.letter_language(_broker(conn, "es"), conn, dry=False), "es"
                )


RULE_LANGS = ("es", "it", "nl")
RULE_CLASSES = (
    "auto_reply", "acknowledged", "extension", "id_request", "more_info_request", "use_form",
    "verify_link", "moved", "no_data", "data_provided", "erasure_confirmed", "refused",
)
CORPUS = ROOT / "tests" / "corpus" / "replies_wp20.jsonl"
SOURCES = {"f-ck (MIT)", "delistd (MIT)", "auto-identity-remove (MIT)", "own"}


def _corpus_rows() -> list:
    lines = CORPUS.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


class TestRules(unittest.TestCase):
    """WP20b: ES, IT, NL rule packs and their corpus rows."""

    def test_01_packs_are_complete_and_corpus_has_15_rows_per_language(self):
        seen = set()
        for lang in RULE_LANGS:
            pack = json.loads((classify.RULES_DIR / f"{lang}.json").read_text(encoding="utf-8"))
            self.assertEqual(pack["lang"], lang)
            self.assertTrue(pack["provenance"].strip())
            self.assertEqual(set(pack["classes"]), set(RULE_CLASSES), lang)
            for key in ("stopwords", "negations", "future_cues", "conditional_cues"):
                self.assertTrue(pack[key], f"{lang}: empty {key}")
            for cls, rules in pack["classes"].items():
                self.assertGreaterEqual(len(rules), 4, f"{lang}.{cls}: fewer than 4 phrases")
                for rule in rules:
                    self.assertEqual(set(rule), {"id", "re", "w", "negation_sensitive"})
                    self.assertTrue(rule["id"].startswith(f"{lang}.{cls}."), rule["id"])
                    self.assertNotIn(rule["id"], seen)
                    seen.add(rule["id"])
                    self.assertIsNone(re.compile(rule["re"], re.IGNORECASE).search(""), rule["id"])
        rows = _corpus_rows()
        ids = [row["id"] for row in rows]
        self.assertEqual(len(ids), len(set(ids)))
        existing = {
            json.loads(line)["id"]
            for line in (ROOT / "tests" / "corpus" / "replies.jsonl").read_text(
                encoding="utf-8").splitlines() if line.strip()
        }
        self.assertFalse(existing & set(ids), "corpus ids collide with replies.jsonl")
        for lang in RULE_LANGS:
            mine = [row for row in rows if row["lang"] == lang]
            self.assertGreaterEqual(len(mine), 15, lang)
            self.assertTrue(any(row["pinned"] for row in mine), f"{lang}: no pinned rows")
        for row in rows:
            self.assertEqual(set(row), {"id", "lang", "text", "attachments", "expected",
                                        "pinned", "source"}, row["id"])
            self.assertIn(row["lang"], RULE_LANGS)
            self.assertIn(row["source"], SOURCES)
            expected = row["expected"]
            self.assertIn(expected[4:] if expected.startswith("not:") else expected,
                          RULE_CLASSES, row["id"])
            for address in re.findall(r"[\w.+-]+@([\w.-]+)", row["text"]):
                address = address.rstrip(".")
                self.assertTrue(address.endswith(".example") or address.endswith(".example.org")
                                or address in ("example.org", "example.net"), row["id"])

    def test_02_corpus_accuracy_is_at_least_85_percent_and_pinned_rows_are_exact(self):
        with temp_home():
            rules = classify.load_rules(("en", "de", "fr", "pt") + RULE_LANGS)
            self.assertEqual(rules["warnings"], [])
            for lang in RULE_LANGS:
                self.assertIn(lang, rules["packs"])
            rows = _corpus_rows()
            for lang in RULE_LANGS:
                mine = [row for row in rows if row["lang"] == lang]
                misses = []
                for row in mine:
                    prepared = replysafety.Prepared(
                        text=row["text"], excerpt="", links=[], attachments=[],
                        flags=set(), auto_submitted=False)
                    result = classify.classify(prepared, rules=rules)
                    expected = row["expected"]
                    ok = (result.cls != expected[4:] if expected.startswith("not:")
                          else result.cls == expected)
                    self.assertEqual(result.lang, lang, f"{row['id']} detected as {result.lang}")
                    if not ok:
                        misses.append(row)
                        self.assertFalse(row["pinned"], f"pinned {row['id']} -> {result.cls}")
                accuracy = 1 - len(misses) / len(mine)
                self.assertGreaterEqual(accuracy, 0.85, f"{lang}: {[m['id'] for m in misses]}")

    def test_03_routine_default_rules_load_es_it_nl(self):
        # classify.step / learn.propose call load_rules() with no argument.
        with temp_home():
            rules = classify.load_rules()
            for lang in RULE_LANGS:
                self.assertIn(lang, rules["packs"])
            rows = _corpus_rows()
            for lang in RULE_LANGS:
                row = next(r for r in rows if r["lang"] == lang
                           and not r["expected"].startswith("not:") and r["expected"] == "no_data")
                prepared = replysafety.Prepared(
                    text=row["text"], excerpt="", links=[], attachments=[],
                    flags=set(), auto_submitted=False)
                result = classify.classify(prepared)
                self.assertEqual((result.lang, result.cls), (lang, "no_data"), row["id"])


if __name__ == "__main__":
    unittest.main()
