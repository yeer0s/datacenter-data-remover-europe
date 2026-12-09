"""Tests for WP05: subjects and consent.

``TestSubjects`` covers the WP05a module ``subjects.py``.  The later build step
adds ``TestConsent`` for ``consent.py`` to this same file.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from brokerrights import cli, config, consent, db, safety, subjects
from brokerrights.errors import UsageError

from .helpers import clean_env, human_gate_passes


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def temp_home(**env):
    """A fresh temporary working folder and a clean Brokerrights environment."""
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        with clean_env(BR_HOME=str(home), **env):
            yield Path(tmp)


@contextlib.contextmanager
def database():
    """Open and migrate a database for the current ``$BR_HOME``."""
    conn = db.connect()
    try:
        db.migrate(conn)
        yield conn
    finally:
        conn.close()


def _run_cli(args):
    """Run the CLI, returning ``(exit_code, stdout_text)``."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.main(args)
    return code, out.getvalue()


def _initialise_home():
    """Write the shipped config and safety files into the current home."""
    home = Path(os.environ["BR_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_bytes(config.DEFAULTS_PATH.read_bytes())
    (home / "safety.toml").write_bytes(safety.DEFAULTS_PATH.read_bytes())
    return home


def _add_subject(conn):
    return subjects.add(
        conn,
        "me",
        "Pessoa Exemplo",
        "PT",
        ["person@example.org", "person2@example.org"],
    )


def _fake_consent(label="me"):
    """Run the human-only consent command with the gate patched."""
    with human_gate_passes():
        return _run_cli(["--json", "consent", "--subject", label])


class TestSubjects(unittest.TestCase):
    """WP05a: the human-only registration and the redacted subject views."""

    def test_subject_add_under_agent_exits_30_and_inserts_nothing(self):
        # PLAN.md WP05 test 1.
        with temp_home(BR_AGENT="1"):
            with database():
                pass

            code, output = _run_cli(
                [
                    "--json",
                    "subject",
                    "add",
                    "--label",
                    "me",
                    "--name",
                    "Pessoa Exemplo",
                    "--country",
                    "PT",
                    "--email",
                    "person@example.org",
                ]
            )
            self.assertEqual(code, 30)
            envelope = json.loads(output)
            self.assertFalse(envelope["ok"])
            self.assertEqual(envelope["exit_code"], 30)

            with database() as conn:
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM subjects").fetchone()[0], 0
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM subject_identifiers"
                    ).fetchone()[0],
                    0,
                )

    def test_subjects_add_rejects_non_eu_countries_and_too_many_emails(self):
        # PLAN.md WP05 test 2.
        with temp_home():
            with database() as conn:
                for country in ("US", "GB"):
                    with self.subTest(country=country):
                        with self.assertRaises(UsageError):
                            subjects.add(
                                conn,
                                "me",
                                "Pessoa Exemplo",
                                country,
                                ["person@example.org"],
                            )

                with self.assertRaises(UsageError):
                    subjects.add(
                        conn,
                        "me",
                        "Pessoa Exemplo",
                        "PT",
                        [
                            "person@example.org",
                            "person2@example.org",
                            "third@example.org",
                            "fourth@example.org",
                        ],
                    )

                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM subjects").fetchone()[0], 0
                )

                subject_id = subjects.add(
                    conn,
                    "me",
                    "Pessoa Exemplo",
                    "PT",
                    ["person@example.org", "person2@example.org"],
                )
                row = conn.execute(
                    "SELECT * FROM subjects WHERE id = ?", (subject_id,)
                ).fetchone()
                self.assertEqual(row["label"], "me")
                self.assertEqual(row["country"], "PT")
                self.assertEqual(row["mandate"], "self")
                self.assertEqual(row["active"], 1)
                identifiers = conn.execute(
                    "SELECT kind, value, send_policy FROM subject_identifiers "
                    "WHERE subject_id = ? ORDER BY id",
                    (subject_id,),
                ).fetchall()
                self.assertEqual(
                    [item["value"] for item in identifiers],
                    ["person@example.org", "person2@example.org"],
                )
                self.assertTrue(
                    all(item["kind"] == "email" for item in identifiers)
                )
                self.assertTrue(
                    all(item["send_policy"] == "always" for item in identifiers)
                )

    def test_subject_show_json_hides_name_and_emails_from_an_agent(self):
        # PLAN.md WP05 test 6.
        with temp_home(BR_AGENT="1"):
            with database() as conn:
                subjects.add(
                    conn,
                    "me",
                    "Pessoa Exemplo",
                    "PT",
                    ["person@example.org", "person2@example.org"],
                )

            code, output = _run_cli(["--json", "subject", "show", "me"])
            self.assertEqual(code, 0)
            self.assertNotIn("person@example.org", output)
            self.assertNotIn("Pessoa Exemplo", output)

            subject = json.loads(output)["data"]["subject"]
            self.assertEqual(subject["label"], "me")
            self.assertEqual(subject["country"], "PT")
            self.assertEqual(subject["email_count"], 2)
            self.assertEqual(subject["full_name"], subjects.REDACTED)
            self.assertEqual(
                subject["emails"], [subjects.REDACTED, subjects.REDACTED]
            )


class TestConsent(unittest.TestCase):
    """WP05b: the consent pin, the receipt and agent-allowed revocation."""

    def test_consent_valid_is_pinned_to_the_safety_file(self):
        # PLAN.md WP05 test 3.
        with temp_home():
            home = _initialise_home()
            with database() as conn:
                subject_id = _add_subject(conn)

            code, output = _fake_consent()
            self.assertEqual(code, 0, output)

            with database() as conn:
                cfg = config.load_config()
                self.assertEqual(consent.valid(conn, subject_id, cfg), (True, ""))

            # A comment changes the raw safety bytes but not their meaning;
            # the pin is on the bytes, so consent stops being valid.
            with open(home / "safety.toml", "a", encoding="utf-8") as handle:
                handle.write("\n# edited after consent\n")

            with database() as conn:
                cfg = config.load_config()
                self.assertEqual(
                    consent.valid(conn, subject_id, cfg),
                    (False, "safety.toml changed since consent"),
                )

    def test_never_sent_list_states_what_the_pin_enforces(self):
        # Review F12: the screen must not promise more than the pin enforces.
        items = consent.WHAT_IS_NEVER_SENT
        self.assertEqual(len(items), 4)
        self.assertNotIn(
            "anything to a broker outside the scope shown on this screen", items
        )
        last = items[-1]
        for command in ("brokers include", "brokers add", "brokers import"):
            self.assertIn(command, last)

    def test_revoke_is_agent_allowed_and_revokes_every_live_consent(self):
        # PLAN.md WP05 test 4 (N12).
        with temp_home():
            _initialise_home()
            with database() as conn:
                subject_id = _add_subject(conn)

            for _ in range(2):
                code, output = _fake_consent()
                self.assertEqual(code, 0, output)

            os.environ["BR_AGENT"] = "1"
            try:
                code, output = _run_cli(
                    ["--json", "consent", "revoke", "--subject", "me"]
                )
            finally:
                os.environ.pop("BR_AGENT", None)
            self.assertEqual(code, 0, output)

            with database() as conn:
                rows = conn.execute(
                    "SELECT revoked_at FROM consents WHERE subject_id = ? "
                    "ORDER BY id",
                    (subject_id,),
                ).fetchall()
                self.assertEqual(len(rows), 2)
                self.assertTrue(all(row["revoked_at"] for row in rows))

                cfg = config.load_config()
                self.assertEqual(
                    consent.valid(conn, subject_id, cfg),
                    (False, "consent revoked"),
                )

    def test_consent_receipt_meta_holds_no_email_address(self):
        # PLAN.md WP05 test 5.
        with temp_home():
            _initialise_home()
            with database() as conn:
                _add_subject(conn)

            code, output = _fake_consent()
            self.assertEqual(code, 0, output)

            with database() as conn:
                rows = conn.execute(
                    "SELECT meta_json, ref_table FROM receipts "
                    "WHERE kind = 'consent'"
                ).fetchall()
                self.assertEqual(len(rows), 1)
                for row in rows:
                    self.assertNotIn("person@example.org", row["meta_json"])
                    self.assertNotIn("person2@example.org", row["meta_json"])
                    meta = json.loads(row["meta_json"])
                    self.assertNotIn("identifier_values", meta)
                    self.assertIn("summary_sha256", meta)
                    self.assertNotIn("from ", meta["mail_server"])

    def test_consent_valid_is_pinned_to_mail_and_scope_only(self):
        # PLAN.md WP05 test 7 (B4).
        with temp_home():
            home = _initialise_home()
            with database() as conn:
                subject_id = _add_subject(conn)

            code, output = _fake_consent()
            self.assertEqual(code, 0, output)

            config_path = home / "config.toml"
            original = config_path.read_text(encoding="utf-8")

            def rewritten(old: str, new: str) -> str:
                changed = original.replace(old, new, 1)
                self.assertNotEqual(changed, original, f"{old!r} not found")
                config_path.write_text(changed, encoding="utf-8")
                return changed

            rewritten(
                "include_unknown = false", "include_unknown = true"
            )
            with database() as conn:
                cfg = config.load_config()
                self.assertEqual(
                    consent.valid(conn, subject_id, cfg),
                    (False, "config.toml [mail]/[scope] changed since consent"),
                )

            # Restoring the pinned values restores the same consent.
            config_path.write_text(original, encoding="utf-8")
            with database() as conn:
                cfg = config.load_config()
                self.assertEqual(consent.valid(conn, subject_id, cfg), (True, ""))

            rewritten(
                'smtp_host = "smtp.example.org"',
                'smtp_host = "smtp2.example.org"',
            )
            with database() as conn:
                cfg = config.load_config()
                self.assertEqual(
                    consent.valid(conn, subject_id, cfg),
                    (False, "config.toml [mail]/[scope] changed since consent"),
                )

            # A [routine] value is not part of the pin.
            config_path.write_text(original, encoding="utf-8")
            rewritten(
                "dns_check_every_days = 7", "dns_check_every_days = 8"
            )
            with database() as conn:
                cfg = config.load_config()
                self.assertEqual(consent.valid(conn, subject_id, cfg), (True, ""))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
