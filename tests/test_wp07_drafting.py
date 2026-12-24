"""Tests for WP07: templates, letter rendering and sample approval.

Every test that touches the file system works in a fresh temporary
``$BR_HOME``.  Test mode is enabled because the fixture clock pins the local
date and because the default config and safety files must be read.
"""

from __future__ import annotations

import contextlib
import email
import email.utils
import io
import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from brokerrights import cli, config, db, drafting, paths, receipts, safety, subjects, util
from brokerrights.errors import SafetyRefusal

from .helpers import clean_env, enable_test_mode, human_gate_passes

ROOT = Path(__file__).resolve().parents[1]
NOW = "2026-01-01T00:00:00Z"
TODAY = "2027-03-05"
SCOPE = (
    "I make this request to the extent that Regulation (EU) 2016/679 "
    "applies to your processing under its Article 3."
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def temp_home(**env):
    """A fresh temporary home, a clean environment and the shipped defaults."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        with clean_env(BR_HOME=str(home), BR_TODAY=TODAY, **env):
            home.mkdir(parents=True, exist_ok=True)
            for name in paths.SUBFOLDERS:
                (home / name).mkdir(parents=True, exist_ok=True)
            enable_test_mode(home)
            (home / "config.toml").write_bytes(config.DEFAULTS_PATH.read_bytes())
            (home / "safety.toml").write_bytes(safety.DEFAULTS_PATH.read_bytes())
            yield home


@contextlib.contextmanager
def database():
    """Open and migrate a database for the current ``$BR_HOME``."""
    conn = db.connect()
    try:
        db.migrate(conn)
        yield conn
    finally:
        conn.close()


@contextlib.contextmanager
def patched_templates():
    """Patch ``drafting.TEMPLATES_DIR`` to a writable temporary copy."""
    original = drafting.TEMPLATES_DIR
    with tempfile.TemporaryDirectory() as tmp:
        destination = Path(tmp) / "templates"
        shutil.copytree(original, destination)
        drafting.TEMPLATES_DIR = destination
        try:
            yield destination
        finally:
            drafting.TEMPLATES_DIR = original


def _run_cli(args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.main(args)
    return code, out.getvalue()


def _add_subject(conn, emails=None):
    return subjects.add(
        conn,
        "me",
        "Pessoa Exemplo",
        "PT",
        emails or ["person@example.org", "person2@example.org"],
    )


def _insert_broker(
    conn,
    broker_id,
    name,
    domain,
    country,
    language,
    *,
    contact="dpo@pt-people.example",
    enabled=1,
):
    conn.execute(
        "INSERT INTO brokers (id, name, domains_json, country, scope, scope_reason, "
        "categories_json, language, enabled, first_seen, updated_at) "
        "VALUES (?, ?, ?, ?, 'in_scope', 'test row', '[]', ?, ?, ?, ?)",
        (
            broker_id,
            name,
            json.dumps([domain]),
            country,
            language,
            enabled,
            NOW,
            NOW,
        ),
    )
    if contact:
        conn.execute(
            "INSERT INTO broker_contacts (broker_id, kind, value, status, source, "
            "licence, offdomain, created_at, updated_at) "
            "VALUES (?, 'dpo_email', ?, 'active', 'human', 'own', 0, ?, ?)",
            (broker_id, contact, NOW, NOW),
        )
    return broker_id


def _insert_case(conn, subject_id, broker_id, ref):
    cursor = conn.execute(
        "INSERT INTO cases (ref, subject_id, broker_id, round, stage, opened_at, "
        "updated_at) VALUES (?, ?, ?, 1, 'new', ?, ?)",
        (ref, subject_id, broker_id, NOW, NOW),
    )
    return int(cursor.lastrowid)


def _insert_request(
    conn,
    *,
    ref,
    case_id,
    subject_id,
    broker_id,
    kind,
    language,
    state,
    parent_ref="",
    round_number=1,
    sent_at=None,
    receipt_date=None,
    state_reason=None,
):
    conn.execute(
        "INSERT INTO requests (ref, case_id, subject_id, broker_id, kind, round, "
        "parent_ref, contact_id, language, template_id, template_sha256, "
        "body_sha256, state, state_reason, sent_at, receipt_date, created_at, "
        "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)",
        (
            ref,
            case_id,
            subject_id,
            broker_id,
            kind,
            round_number,
            parent_ref,
            language,
            f"{language}/{kind}",
            drafting.template_sha256(language, kind),
            state,
            state_reason,
            sent_at,
            receipt_date,
            NOW,
            NOW,
        ),
    )
    return int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])


def _fake_review(conn, languages):
    conn.execute(
        "INSERT INTO sample_reviews (approved_at, templates_sha256, "
        "approved_langs_json, samples_json) VALUES (?, ?, ?, '[]')",
        (NOW, drafting.templates_sha256(), util.canonical_json(languages)),
    )


def _request_row(conn, request_id):
    return conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestDrafting(unittest.TestCase):
    """WP07: rendering, minimisation, language choice, redraft and samples."""

    def test_01_access_renders_only_the_permitted_identifiers(self):
        # PLAN.md WP07 test 1.
        with temp_home():
            with database() as conn:
                subject_id = _add_subject(conn)
                conn.execute(
                    "INSERT INTO subject_identifiers (subject_id, kind, value, "
                    "send_policy) VALUES (?, 'name_variant', 'Nunca Usado', 'never')",
                    (subject_id,),
                )
                broker_id = _insert_broker(
                    conn,
                    "d-pt-people-example",
                    "PT People",
                    "pt-people.example",
                    "PT",
                    "pt",
                )
                request = {
                    "ref": "BR-A2345672-01",
                    "kind": "access",
                    "language": "en",
                    "subject_id": subject_id,
                    "broker_id": broker_id,
                    "parent_ref": "",
                }
                subject_line, body = drafting.render(conn, request, dry=True)
                text = subject_line + "\n" + body

                self.assertNotIn("$", text)
                self.assertIn("BR-A2345672-01", subject_line)
                self.assertIn("person@example.org", body)
                self.assertIn("person2@example.org", body)
                self.assertIn("Pessoa Exemplo", body)
                from_address = config.load_config()["mail"]["from_address"]
                self.assertIn(from_address, body)
                self.assertNotIn("Nunca Usado", text)

    def test_02_templates_use_only_their_allowed_placeholders(self):
        # PLAN.md WP07 test 2 (N26).
        found = list(Path(drafting.TEMPLATES_DIR).rglob("*.txt"))
        self.assertGreaterEqual(len(found), 14)
        for path in found:
            text = path.read_text(encoding="utf-8")
            names = set(re.findall(r"\$([A-Za-z_][A-Za-z0-9_]*)", text))
            allowed = (
                drafting.COMPLAINT_PLACEHOLDERS
                if path.name == "complaint.txt"
                else drafting.LETTER_PLACEHOLDERS
            )
            self.assertTrue(
                names <= allowed,
                f"{path.name} uses unknown placeholders: {sorted(names - allowed)}",
            )

    def test_03_every_quote_is_pinned_to_a_listed_legal_id(self):
        # PLAN.md WP07 test 3 (L5).
        pack = json.loads(
            (ROOT / "data" / "laws" / "eu-gdpr.json").read_text(encoding="utf-8")
        )
        provisions = pack["provisions"]
        index = json.loads(
            (Path(drafting.TEMPLATES_DIR) / "index.json").read_text(encoding="utf-8")
        )

        for key, entry in index.items():
            for legal_id in entry["legal_ids"]:
                self.assertIn(legal_id, provisions, f"{key}: unknown legal id {legal_id}")

        for key, entry in index.items():
            if not key.startswith("en/"):
                continue
            _lang, kind = key.split("/", 1)
            text = (Path(drafting.TEMPLATES_DIR) / "en" / f"{kind}.txt").read_text(
                encoding="utf-8"
            )
            self.assertEqual(
                text.count('"') % 2,
                0,
                f"en/{kind}.txt has an unpaired double quote",
            )
            passages = re.findall(r'"([^"]*)"', text)
            quotes = [provisions[legal_id]["quote"] for legal_id in entry["legal_ids"]]
            for passage in passages:
                self.assertTrue(
                    any(passage in quote for quote in quotes),
                    f"en/{kind}.txt quotes text that no listed legal id holds: "
                    f"{passage!r}",
                )

    def test_04_a_never_name_variant_makes_the_leak_guard_refuse(self):
        # PLAN.md WP07 test 4.
        with temp_home():
            with database() as conn:
                subject_id = _add_subject(conn)
                conn.execute(
                    "INSERT INTO subject_identifiers (subject_id, kind, value, "
                    "send_policy) VALUES (?, 'name_variant', 'Pessoa', 'never')",
                    (subject_id,),
                )
                with self.assertRaises(SafetyRefusal):
                    drafting.leak_guard("Dear Pessoa Exemplo,", conn, subject_id)
                drafting.leak_guard("Dear person@example.org,", conn, subject_id)

    def test_05_identifier_ceiling_is_enforced(self):
        # PLAN.md WP07 test 5.
        with temp_home() as home:
            safety_text = (home / "safety.toml").read_text(encoding="utf-8")
            safety_text = safety_text.replace(
                "max_identifiers_per_letter = 4",
                "max_identifiers_per_letter = 2",
            )
            (home / "safety.toml").write_text(safety_text, encoding="utf-8")

            with database() as conn:
                subject_id = _add_subject(conn)
                loaded = safety.load_safety()
                with self.assertRaises(SafetyRefusal):
                    drafting.identifiers_for(conn, subject_id, loaded)

                default = safety.load_safety(safety.DEFAULTS_PATH)
                values = drafting.identifiers_for(conn, subject_id, default)
                self.assertEqual(len(values), 3)
                self.assertEqual(values[0], ("Name", "Pessoa Exemplo"))
                self.assertEqual(values[1], ("Email", "person@example.org"))

    def test_06_language_requires_approval_and_lapses_on_a_template_edit(self):
        # PLAN.md WP07 test 6 (E5, M13).
        with temp_home():
            with database() as conn:
                subject_id = _add_subject(conn)
                del subject_id
                broker_id = _insert_broker(
                    conn,
                    "d-pt-people-example",
                    "PT People",
                    "pt-people.example",
                    "PT",
                    "pt",
                )
                broker = conn.execute(
                    "SELECT * FROM brokers WHERE id = ?", (broker_id,)
                ).fetchone()

                self.assertEqual(
                    drafting.letter_language(broker, conn, dry=False), "en"
                )
                self.assertEqual(
                    drafting.letter_language(broker, conn, dry=True), "pt"
                )
                with self.assertRaises(TypeError):
                    drafting.letter_language(broker, conn)

                _fake_review(conn, ["en"])
                self.assertEqual(
                    drafting.letter_language(broker, conn, dry=False), "en"
                )

                _fake_review(conn, ["pt"])
                self.assertEqual(
                    drafting.letter_language(broker, conn, dry=False), "pt"
                )

                with patched_templates() as destination:
                    path = destination / "en" / "access.txt"
                    path.write_text(
                        path.read_text(encoding="utf-8") + "\n", encoding="utf-8"
                    )
                    self.assertEqual(
                        drafting.letter_language(broker, conn, dry=False), "en"
                    )

    def test_07_built_message_has_one_recipient_and_no_attachment(self):
        # PLAN.md WP07 test 7.
        eml = drafting.build_eml(
            "person@example.org",
            "dpo@pt-people.example",
            "Subject [BR-A2345672-01]",
            "Body text.",
            "<BR-A2345672-01.abcdef123456@example.org>",
        )
        message = email.message_from_bytes(eml)

        self.assertEqual(len(message.get_all("To")), 1)
        recipients = email.utils.getaddresses(message.get_all("To"))
        self.assertEqual(len(recipients), 1)
        self.assertEqual(recipients[0][1], "dpo@pt-people.example")
        self.assertIsNone(message.get("Reply-To"))
        self.assertIsNone(message.get("Bcc"))
        self.assertIn("BR-A2345672-01", message["Message-ID"])
        self.assertFalse(message.is_multipart())
        self.assertEqual(message.get_content_type(), "text/plain")
        self.assertEqual(message.get_content_charset(), "utf-8")
        self.assertEqual(
            message["Content-Transfer-Encoding"].lower(), "quoted-printable"
        )
        self.assertTrue(message["From"])
        self.assertTrue(message["Date"])

        message_id = drafting.message_id_for(
            "BR-A2345672-01", "person@example.org"
        )
        self.assertTrue(message_id.startswith("<BR-A2345672-01."))
        self.assertTrue(message_id.endswith("@example.org>"))

    def test_08_sample_approval_is_human_only_and_keeps_only_known_languages(self):
        # PLAN.md WP07 test 8 (E5).
        with temp_home():
            with database() as conn:
                _add_subject(conn)
                _insert_broker(
                    conn, "d-en-people-example", "EN People",
                    "en-people.example", "IE", "en",
                    contact="privacy@en-people.example",
                )
                _insert_broker(
                    conn, "d-pt-people-example", "PT People",
                    "pt-people.example", "PT", "pt",
                    contact="dpo@pt-people.example",
                )

            os.environ["BR_AGENT"] = "1"
            try:
                code, _output = _run_cli(
                    ["--json", "samples", "approve", "--lang", "en"]
                )
            finally:
                os.environ.pop("BR_AGENT", None)
            self.assertEqual(code, 30)

            code, _output = _run_cli(["--json", "samples"])
            self.assertEqual(code, 0)

            with human_gate_passes():
                code, _output = _run_cli(
                    ["--json", "samples", "approve", "--lang", "pt"]
                )
                self.assertEqual(code, 2)

                code, _output = _run_cli(
                    [
                        "--json",
                        "samples",
                        "approve",
                        "--lang",
                        "en",
                        "--lang",
                        "xx",
                    ]
                )
                self.assertEqual(code, 0)

            with database() as conn:
                row = conn.execute(
                    "SELECT approved_langs_json FROM sample_reviews "
                    "ORDER BY id DESC LIMIT 1"
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(json.loads(row[0]), ["en"])
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM receipts WHERE kind = 'sample_review'"
                    ).fetchone()[0],
                    1,
                )

    def test_09_non_eu_broker_gets_the_article_three_sentence(self):
        # PLAN.md WP07 test 9 (D07, L14, B06).
        with temp_home():
            with database() as conn:
                subject_id = _add_subject(conn)
                uk = _insert_broker(
                    conn, "d-uk-search-example", "UK Search",
                    "uk-search.example", "GB", "en",
                    contact="privacy@uk-search.example",
                )
                pt = _insert_broker(
                    conn, "d-pt-people-example", "PT People",
                    "pt-people.example", "PT", "pt",
                    contact="dpo@pt-people.example",
                )

                request = {
                    "ref": "BR-A2345672-01",
                    "kind": "access",
                    "language": "en",
                    "subject_id": subject_id,
                    "parent_ref": "",
                }
                _subject, uk_body = drafting.render(
                    conn, dict(request, broker_id=uk), dry=True
                )
                _subject, pt_body = drafting.render(
                    conn, dict(request, broker_id=pt), dry=True
                )

                self.assertIn(SCOPE, uk_body)
                self.assertNotIn(SCOPE, pt_body)

    def test_09b_country_less_eu_group_broker_gets_no_hedge(self):
        # FIX27: a broker with no country but an explicit EU region is in the eu group.
        with temp_home():
            with database() as conn:
                subject_id = _add_subject(conn)
                eu = _insert_broker(
                    conn, "d-eu-region-example", "EU Region",
                    "eu-region.example", None, "en",
                    contact="privacy@eu-region.example",
                )
                other = _insert_broker(
                    conn, "d-no-country-example", "No Country",
                    "no-country.example", None, "en",
                    contact="privacy@no-country.example",
                )
                conn.execute("UPDATE brokers SET scope_reason = ? WHERE id = ?",
                             ("delistd region=eu", eu))
                request = {
                    "ref": "BR-A2345672-01",
                    "kind": "access",
                    "language": "en",
                    "subject_id": subject_id,
                    "parent_ref": "",
                }
                _subject, eu_body = drafting.render(conn, dict(request, broker_id=eu), dry=True)
                _subject, other_body = drafting.render(
                    conn, dict(request, broker_id=other), dry=True)

                self.assertNotIn(SCOPE, eu_body)
                self.assertIn(SCOPE, other_body)

    def test_10_samples_cover_every_template_language(self):
        # PLAN.md WP07 test 10 (M13).
        with temp_home():
            with database() as conn:
                _add_subject(conn)
                _insert_broker(
                    conn, "d-en-people-example", "EN People",
                    "en-people.example", "IE", "en",
                    contact="privacy@en-people.example",
                )
                _insert_broker(
                    conn, "d-pt-people-example", "PT People",
                    "pt-people.example", "PT", "pt",
                    contact="dpo@pt-people.example",
                )

            with patched_templates() as destination:
                # WP20 adds five more languages; this test pins the en/pt pair.
                for lang in ("es", "fr", "de", "it", "nl"):
                    shutil.rmtree(destination / lang, ignore_errors=True)
                code, _output = _run_cli(["--json", "samples"])
                self.assertEqual(code, 0)

                folder = Path(os.environ["BR_HOME"]) / "outbox" / "samples"
                files = sorted(folder.glob("*.eml"))
                kinds = drafting.kinds_with_templates("en")
                self.assertEqual(len(files), 2 * len(kinds))
                manifest = json.loads(
                    (folder / "manifest.json").read_text(encoding="utf-8")
                )
                self.assertEqual(manifest["languages"], ["en", "pt"])

                (destination / "xx").mkdir()
                shutil.copyfile(
                    destination / "en" / "access.txt",
                    destination / "xx" / "access.txt",
                )

                code, _output = _run_cli(["--json", "samples"])
                self.assertEqual(code, 0)

                files = sorted(folder.glob("*.eml"))
                self.assertEqual(len(files), 2 * len(kinds) + 1)
                self.assertTrue(
                    any(b"sample-xx.example" in path.read_bytes() for path in files)
                )
                manifest = json.loads(
                    (folder / "manifest.json").read_text(encoding="utf-8")
                )
                self.assertEqual(manifest["languages"], ["en", "pt", "xx"])

    def test_10b_samples_skip_a_bad_scope_only_id_with_a_warning(self):
        # FIX39: a bad ``scope.only`` id is skipped per candidate, never a hard stop.
        with temp_home():
            with database() as conn:
                _add_subject(conn)
                _insert_broker(
                    conn, "d-pt-people-example", "PT People",
                    "pt-people.example", "PT", "pt",
                    contact="dpo@pt-people.example",
                )
            home = Path(os.environ["BR_HOME"])
            (home / "config.toml").write_text(
                '[scope]\nonly = ["d-pt-people-example", "b-nope"]\n', encoding="utf-8")
            with patched_templates():
                code, output = _run_cli(["--json", "samples"])
            self.assertEqual(code, 0)
            self.assertTrue(any((home / "outbox" / "samples").glob("*.eml")))
            self.assertIn("b-nope", json.dumps(json.loads(output.strip().splitlines()[-1])))

    def test_11_redraft_moves_an_unapproved_draft_to_english_in_place(self):
        # PLAN.md WP07 test 11 (M13).
        with temp_home():
            with database() as conn:
                subject_id = _add_subject(conn)
                broker_id = _insert_broker(
                    conn, "d-pt-people-example", "PT People",
                    "pt-people.example", "PT", "pt",
                )
                case_id = _insert_case(conn, subject_id, broker_id, "BR-A2345672")

                _fake_review(conn, ["en"])
                first_id = _insert_request(
                    conn,
                    ref="BR-A2345672-01",
                    case_id=case_id,
                    subject_id=subject_id,
                    broker_id=broker_id,
                    kind="access",
                    language="pt",
                    state="drafted",
                )
                first = _request_row(conn, first_id)
                self.assertTrue(drafting.redraft_if_unapproved(conn, first))

                first = _request_row(conn, first_id)
                self.assertEqual(first["id"], first_id)
                self.assertEqual(first["ref"], "BR-A2345672-01")
                self.assertEqual(first["language"], "en")
                self.assertEqual(first["template_id"], "en/access")
                self.assertEqual(
                    first["state_reason"], "redrafted: pt not approved"
                )
                fresh = dict(first)
                fresh_body = drafting.render(conn, fresh, dry=False)[1]
                self.assertEqual(
                    first["body_sha256"],
                    util.sha256_hex(fresh_body.encode("utf-8")),
                )

                _fake_review(conn, ["pt"])
                second_id = _insert_request(
                    conn,
                    ref="BR-A2345672-02",
                    case_id=case_id,
                    subject_id=subject_id,
                    broker_id=broker_id,
                    kind="access",
                    language="pt",
                    state="drafted",
                    round_number=2,
                )
                second = _request_row(conn, second_id)
                self.assertFalse(drafting.redraft_if_unapproved(conn, second))
                self.assertEqual(_request_row(conn, second_id)["language"], "pt")

    def test_11b_r42_redraft_keeps_the_tempfail_mark_of_a_failed_letter(self):
        # R42 (finding B).  RED on b51199f: the redraft writes "redrafted: pt not approved" over "tempfail 451 ...",
        # and every reader of the retry (state_reason LIKE 'tempfail%') loses the letter
        with temp_home():
            with database() as conn:
                subject_id = _add_subject(conn)
                broker_id = _insert_broker(
                    conn, "d-pt-people-example", "PT People",
                    "pt-people.example", "PT", "pt",
                )
                case_id = _insert_case(conn, subject_id, broker_id, "BR-A2345672")
                _fake_review(conn, ["en"])
                failed_id = _insert_request(
                    conn, ref="BR-A2345672-01", case_id=case_id, subject_id=subject_id,
                    broker_id=broker_id, kind="access", language="pt", state="failed",
                )
                conn.execute("UPDATE requests SET state_reason = 'tempfail 451 invented try later', attempts = 1 "
                             "WHERE id = ?", (failed_id,))
                self.assertTrue(drafting.redraft_if_unapproved(conn, _request_row(conn, failed_id)))
                row = _request_row(conn, failed_id)
                self.assertEqual(row["language"], "en")  # the redraft itself still happens
                self.assertEqual(row["state"], "failed")
                self.assertEqual(row["attempts"], 1)  # the 3-attempt limit counts on
                self.assertEqual(row["state_reason"], "tempfail 451 invented try later")
                drafted_id = _insert_request(
                    conn, ref="BR-A2345672-02", case_id=case_id, subject_id=subject_id,
                    broker_id=broker_id, kind="access", language="pt", state="drafted", round_number=2,
                )
                self.assertTrue(drafting.redraft_if_unapproved(conn, _request_row(conn, drafted_id)))
                # a letter with no tempfail mark gets the redraft reason as before
                self.assertEqual(_request_row(conn, drafted_id)["state_reason"], "redrafted: pt not approved")

    def test_12b_reminder_cites_the_extended_deadline_not_the_cancelled_one(self):
        # FIX44 (Delta 3, 3): after a valid 3-month extension the one-month deadline is
        # cancelled; the letter must carry the effective date, 5 June 2027.
        with temp_home():
            with database() as conn:
                subject_id = _add_subject(conn)
                broker_id = _insert_broker(
                    conn, "d-pt-people-example", "PT People",
                    "pt-people.example", "PT", "pt",
                    contact="dpo@pt-people.example",
                )
                case_id = _insert_case(conn, subject_id, broker_id, "BR-B2345672")
                parent_id = _insert_request(
                    conn, ref="BR-B2345672-01", case_id=case_id, subject_id=subject_id,
                    broker_id=broker_id, kind="access", language="en", state="sent",
                    sent_at="2027-03-05T12:00:00Z", receipt_date="2027-03-05",
                )
                for kind, due, status in (("statutory_response", "2027-04-05", "cancelled"),
                                          ("extended_response", "2027-06-05", "open")):
                    conn.execute(
                        "INSERT INTO deadlines (case_id, request_id, kind, start_date, "
                        "due_date, basis, status, created_at, updated_at) "
                        "VALUES (?, ?, ?, '2027-03-05', ?, 'L03', ?, ?, ?)",
                        (case_id, parent_id, kind, due, status, NOW, NOW))
                request_id = _insert_request(
                    conn, ref="BR-B2345672-02", case_id=case_id, subject_id=subject_id,
                    broker_id=broker_id, kind="reminder", language="en", state="drafted",
                    parent_ref="BR-B2345672-01", round_number=2,
                )
                _subject, body = drafting.render(conn, _request_row(conn, request_id), dry=True)
                self.assertIn("5 June 2027", body)
                self.assertNotIn("5 April 2027", body)

    def test_12c_operations_doc_does_not_claim_the_sent_file_is_the_draft(self):
        # FIX44 (Delta 3, 10): the queued request is rendered again at send time.
        text = (Path(__file__).resolve().parent.parent / "reference" / "OPERATIONS.md").read_text(
            encoding="utf-8")
        self.assertNotIn("queues exactly the letter you read", text)
        self.assertIn("rendered again when `auto --send` sends it", text)

    def test_fix105_m4_erasure_letter_cites_the_letter_the_broker_received(self):
        # bounce -> new address -> readdress: the first letter never reached the broker
        with temp_home():
            with database() as conn:
                subject_id = _add_subject(conn)
                broker_id = _insert_broker(
                    conn, "d-pt-people-example", "PT People",
                    "pt-people.example", "PT", "pt", contact="dpo@pt-people.example")
                case_id = _insert_case(conn, subject_id, broker_id, "BR-B2345672")
                kw = dict(case_id=case_id, subject_id=subject_id, broker_id=broker_id, language="en")
                _insert_request(conn, ref="BR-B2345672-01", kind="access", state="bounced",
                                sent_at="2027-03-05T12:00:00Z", receipt_date="2027-03-05", **kw)
                erasure = _insert_request(conn, ref="BR-B2345672-03", kind="erasure_objection",
                                          state="drafted", parent_ref="BR-B2345672-01", round_number=3, **kw)
                _subject, body = drafting.render(conn, _request_row(conn, erasure), dry=True)
                self.assertIn("request BR-B2345672-01 of 5 March 2027", body)  # nothing else went out
                _insert_request(conn, ref="BR-B2345672-02", kind="readdress", state="sent",
                                parent_ref="BR-B2345672-01", round_number=2,
                                sent_at="2027-03-09T12:00:00Z", receipt_date="2027-03-09", **kw)
                _subject, body = drafting.render(conn, _request_row(conn, erasure), dry=True)
                self.assertIn("request BR-B2345672-02 of 9 March 2027", body)
                self.assertNotIn("BR-B2345672-01", body)

    def test_12_letter_dates_use_month_names_and_pass_the_leak_guard(self):
        # PLAN.md WP07 test 12 (E4, N4, N21).
        with temp_home():
            with database() as conn:
                subject_id = _add_subject(conn)
                broker_id = _insert_broker(
                    conn, "d-pt-people-example", "PT People",
                    "pt-people.example", "PT", "pt",
                    contact="dpo@pt-people.example",
                )
                case_id = _insert_case(conn, subject_id, broker_id, "BR-B2345672")
                parent_id = _insert_request(
                    conn,
                    ref="BR-B2345672-01",
                    case_id=case_id,
                    subject_id=subject_id,
                    broker_id=broker_id,
                    kind="access",
                    language="en",
                    state="sent",
                    sent_at="2027-03-05T12:00:00Z",
                    receipt_date="2027-03-05",
                )

                eml = drafting.build_eml(
                    "person@example.org",
                    "dpo@pt-people.example",
                    "Access request [BR-B2345672-01]",
                    "The body of the access request.",
                    "<BR-B2345672-01.parent@example.org>",
                )
                seq = receipts.store(
                    conn,
                    "outbound_eml",
                    eml,
                    {"to": "dpo@pt-people.example"},
                    ref_table="requests",
                    ref_id=parent_id,
                    ext="eml",
                )
                conn.execute(
                    "INSERT INTO messages (direction, dry_run, request_id, case_id, "
                    "broker_id, message_id_hdr, subject_line, from_addr, to_addr, "
                    "received_at, eml_receipt_seq, size_bytes, created_at) "
                    "VALUES ('out', 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        parent_id,
                        case_id,
                        broker_id,
                        "<BR-B2345672-01.parent@example.org>",
                        "Access request",
                        "person@example.org",
                        "dpo@pt-people.example",
                        NOW,
                        seq,
                        len(eml),
                        NOW,
                    ),
                )

                texts = {}
                for index, (language, kind) in enumerate(
                    (
                        ("en", "erasure_objection"),
                        ("pt", "erasure_objection"),
                        ("en", "reminder"),
                        ("pt", "reminder"),
                    ),
                    start=2,
                ):
                    request_id = _insert_request(
                        conn,
                        ref=f"BR-B2345672-{index:02d}",
                        case_id=case_id,
                        subject_id=subject_id,
                        broker_id=broker_id,
                        kind=kind,
                        language=language,
                        state="drafted",
                        parent_ref="BR-B2345672-01",
                        round_number=index,
                    )
                    row = _request_row(conn, request_id)
                    subject_line, body = drafting.render(conn, row, dry=True)
                    texts[(language, kind)] = subject_line + "\n" + body

                self.assertIn("5 March 2027", texts[("en", "erasure_objection")])
                self.assertIn("5 March 2027", texts[("en", "reminder")])
                self.assertIn("5 April 2027", texts[("en", "reminder")])
                self.assertIn("5 de março de 2027", texts[("pt", "erasure_objection")])
                self.assertIn("5 de março de 2027", texts[("pt", "reminder")])
                joined = "\n".join(texts.values())
                self.assertNotIn("2027-03-05", joined)

                with self.assertRaises(SafetyRefusal):
                    drafting.leak_guard("sent 2027-03-05", conn, subject_id)
                with self.assertRaises(SafetyRefusal):
                    drafting.leak_guard("received 05/03/2027", conn, subject_id)
                drafting.leak_guard("reference BR-A2345672-01", conn, subject_id)


if __name__ == "__main__":
    unittest.main()
