"""Tests for WP08: mailer, fake SMTP, caps and action journal.

WP08a builds ``tools/fakesmtp.py``; these tests exercise the fake server with
``smtplib`` as the client, on ``127.0.0.1`` and a free port only.
"""

from __future__ import annotations

import contextlib
import datetime
import email
import io
import json
import os
import re
import shutil
import smtplib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from brokerrights import (
    brokers,
    cli,
    clock,
    complaints,
    config,
    consent,
    db,
    drafting,
    followup,
    mailer,
    paths,
    routine,
    safety,
    subjects,
    util,
)
from brokerrights.errors import NotReady, SafetyRefusal

from tools.fakesmtp import FakeSMTP

from .helpers import (
    _render_toml,
    clean_env,
    enable_test_mode,
    human_gate_passes,
    make_send_ready,
    person_at_terminal,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "brokers.fixture.jsonl"
TODAY = "2027-03-05"
NOW = "2026-01-01T00:00:00Z"
BODY = b"Subject: test message\r\n\r\nhello from the test\r\n"


class TestFakeSmtp(unittest.TestCase):
    """The fake SMTP server used by every later send test."""

    def setUp(self):
        self._home = tempfile.TemporaryDirectory()
        self.addCleanup(self._home.cleanup)
        self._env = clean_env(BR_HOME=self._home.name)
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None); self._person = person_at_terminal(); self._person.__enter__(); self.addCleanup(self._person.__exit__, None, None, None)

        self.server = FakeSMTP()
        self.server.start()
        self.addCleanup(self.server.stop)

    # -- helpers -----------------------------------------------------------
    def connect(self) -> smtplib.SMTP:
        # R41: a name given here, so smtplib does not look up this computer's network name (socket.getfqdn)
        client = smtplib.SMTP("127.0.0.1", self.server.port, local_hostname="test.example", timeout=5)
        self.addCleanup(client.close)
        return client

    def send(self, recipient="person2@example.net", body=BODY) -> None:
        client = self.connect()
        client.ehlo("test.example")
        client.sendmail("person@example.org", [recipient], body)

    # -- tests -------------------------------------------------------------
    def test_start_binds_a_free_port_on_localhost_and_greets(self):
        self.assertEqual(self.server.host, "127.0.0.1")
        self.assertGreater(self.server.port, 0)
        client = self.connect()
        self.assertEqual(client.ehlo("test.example")[0], 250)

    def test_ehlo_and_helo_are_supported(self):
        client = self.connect()
        self.assertEqual(client.ehlo("test.example")[0], 250)
        self.assertEqual(client.helo("test.example")[0], 250)

    def test_message_is_recorded_with_sender_recipient_and_bytes(self):
        self.send()

        self.assertEqual(len(self.server.messages), 1)
        message = self.server.messages[0]
        self.assertEqual(message["mail_from"], "person@example.org")
        self.assertEqual(message["rcpt"], ["person2@example.net"])
        self.assertIn(b"Subject: test message", message["data_bytes"])
        self.assertIn(b"hello from the test", message["data_bytes"])

    def test_queued_reply_number_increases(self):
        client = self.connect()
        client.ehlo("test.example")
        for number in (1, 2):
            self.assertEqual(client.mail("person@example.org")[0], 250)
            self.assertEqual(client.rcpt("person2@example.net")[0], 250)
            code, text = client.data(f"Subject: k{number}\r\n\r\nbody\r\n".encode())
            self.assertEqual(code, 250)
            self.assertIn(f"FAKE{number}".encode(), text)

    def test_bounce_recipient_gets_550_at_rcpt(self):
        client = self.connect()
        client.ehlo("test.example")
        with self.assertRaises(smtplib.SMTPRecipientsRefused) as caught:
            client.sendmail(
                "person@example.org", ["bounce@example.net"], BODY
            )
        code, text = caught.exception.recipients["bounce@example.net"]
        self.assertEqual(code, 550)
        self.assertIn(b"5.1.1", text)
        self.assertIn(b"User unknown", text)
        self.assertEqual(self.server.messages, [])

    def test_tempfail_recipient_gets_451_at_rcpt(self):
        client = self.connect()
        client.ehlo("test.example")
        with self.assertRaises(smtplib.SMTPRecipientsRefused) as caught:
            client.sendmail(
                "person@example.org", ["tempfail@example.net"], BODY
            )
        code, text = caught.exception.recipients["tempfail@example.net"]
        self.assertEqual(code, 451)
        self.assertIn(b"4.3.0", text)
        self.assertIn(b"Try again later", text)
        self.assertEqual(self.server.messages, [])

    def test_hangup_recipient_closes_the_socket_after_data(self):
        client = self.connect()
        client.ehlo("test.example")
        with self.assertRaises(smtplib.SMTPServerDisconnected):
            client.sendmail(
                "person@example.org", ["hangup@example.net"], BODY
            )
        self.assertEqual(self.server.messages, [])

        # The server itself is still listening for the next conversation.
        self.send()
        self.assertEqual(len(self.server.messages), 1)

    def test_rset_clears_the_envelope(self):
        client = self.connect()
        client.ehlo("test.example")
        self.assertEqual(client.mail("person@example.org")[0], 250)
        self.assertEqual(client.rcpt("person2@example.net")[0], 250)
        self.assertEqual(client.rset()[0], 250)
        self.assertEqual(client.docmd("DATA")[0], 503)

        self.assertEqual(client.mail("person2@example.org")[0], 250)
        self.assertEqual(client.rcpt("person@example.org")[0], 250)
        code, text = client.data(BODY)
        self.assertEqual(code, 250)
        self.assertIn(b"FAKE1", text)
        self.assertEqual(self.server.messages[0]["rcpt"], ["person@example.org"])

    def test_nested_mail_from_is_refused_with_503_until_rset(self):
        client = self.connect()
        client.ehlo("test.example")
        self.assertEqual(client.mail("person@example.org")[0], 250)
        code, text = client.mail("person@example.org")
        self.assertEqual(code, 503)
        self.assertIn(b"nested MAIL", text)

        self.assertEqual(client.rset()[0], 250)
        self.assertEqual(client.mail("person@example.org")[0], 250)

    def test_noop_returns_250(self):
        client = self.connect()
        client.ehlo("test.example")
        self.assertEqual(client.noop()[0], 250)
        self.assertEqual(self.server.messages, [])

    def test_quit_returns_221_and_closes(self):
        client = self.connect()
        client.ehlo("test.example")
        self.assertEqual(client.quit()[0], 221)
        with self.assertRaises(smtplib.SMTPServerDisconnected):
            client.docmd("NOOP")

    def test_maildir_receives_numbered_eml_files(self):
        maildir = Path(self._home.name) / "mail"
        with FakeSMTP(maildir=maildir) as server:
            for subject in (b"first", b"second"):
                client = smtplib.SMTP("127.0.0.1", server.port, local_hostname="test.example", timeout=5)
                try:
                    client.ehlo("test.example")
                    client.sendmail(
                        "person@example.org",
                        ["person2@example.net"],
                        b"Subject: " + subject + b"\r\n\r\nbody\r\n",
                    )
                finally:
                    client.close()

            self.assertEqual(sorted(p.name for p in maildir.iterdir()),
                             ["1.eml", "2.eml"])
            self.assertEqual(
                (maildir / "1.eml").read_bytes(),
                server.messages[0]["data_bytes"],
            )
            self.assertEqual(
                (maildir / "2.eml").read_bytes(),
                server.messages[1]["data_bytes"],
            )

    def test_plan_behaviour_with_smtplib_client(self):
        # bounce -> 550 at RCPT
        client = self.connect()
        client.ehlo("test.example")
        with self.assertRaises(smtplib.SMTPRecipientsRefused) as caught:
            client.sendmail(
                "person@example.org", ["bounce@example.net"], BODY
            )
        self.assertEqual(
            caught.exception.recipients["bounce@example.net"][0], 550
        )

        # tempfail -> 451 at RCPT
        client = self.connect()
        client.ehlo("test.example")
        with self.assertRaises(smtplib.SMTPRecipientsRefused) as caught:
            client.sendmail(
                "person@example.org", ["tempfail@example.net"], BODY
            )
        self.assertEqual(
            caught.exception.recipients["tempfail@example.net"][0], 451
        )

        # hangup -> closed socket after DATA
        client = self.connect()
        client.ehlo("test.example")
        with self.assertRaises(smtplib.SMTPServerDisconnected):
            client.sendmail(
                "person@example.org", ["hangup@example.net"], BODY
            )

        # a normal recipient -> 250 ... queued as FAKE1
        client = self.connect()
        client.ehlo("test.example")
        self.assertEqual(client.mail("person@example.org")[0], 250)
        self.assertEqual(client.rcpt("person2@example.net")[0], 250)
        code, text = client.data(BODY)
        self.assertEqual(code, 250)
        self.assertIn(b"queued as FAKE1", text)

        # only the queued message is kept
        self.assertEqual(len(self.server.messages), 1)
        self.assertEqual(
            self.server.messages[0]["rcpt"], ["person2@example.net"]
        )


# ---------------------------------------------------------------------------
# Helpers shared by the mailer tests
# ---------------------------------------------------------------------------


def _run_cli(args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.main(args)
    return code, out.getvalue()


def _default_tables() -> dict:
    import tomllib

    return tomllib.loads(config.DEFAULTS_PATH.read_text(encoding="utf-8"))


def _write_config(home, tables: dict) -> None:
    (Path(home) / "config.toml").write_bytes(
        _render_toml(tables).encode("utf-8")
    )


def _write_safety(home, **overrides) -> None:
    text = safety.DEFAULTS_PATH.read_text(encoding="utf-8")
    for key, value in overrides.items():
        rendered = (
            "true" if value is True else "false" if value is False else str(value)
        )
        text, count = re.subn(
            rf"^{key}\s*=.*$", f"{key} = {rendered}", text, flags=re.MULTILINE
        )
        assert count == 1, key
    (Path(home) / "safety.toml").write_text(text, encoding="utf-8")


def _fake_consent(conn) -> int:
    """Insert a consent row matching the current safety and config hashes."""
    cfg = config.load_config()
    summary_json = util.canonical_json({"test_home": True})
    summary_sha = util.sha256_hex(summary_json.encode("utf-8"))
    rows = conn.execute("SELECT id FROM subjects ORDER BY id").fetchall()
    for row in rows:
        conn.execute(
            "INSERT INTO consents (subject_id, granted_at, safety_sha256, "
            "config_sha256, summary_json, summary_sha256, third_parties_json) "
            "VALUES (?, ?, ?, ?, ?, ?, '[]')",
            (
                row["id"],
                util.utcnow_iso(),
                safety.safety_sha256(),
                config.consent_sha256(cfg),
                summary_json,
                summary_sha,
            ),
        )
    return len(rows)


def _insert_broker(
    conn,
    broker_id,
    domain,
    *,
    country="PT",
    language="en",
    contact=None,
    kind="privacy_email",
):
    """Insert one broker and one active email contact; return the contact id."""
    name = domain.split(".")[0].title()
    conn.execute(
        "INSERT INTO brokers (id, name, domains_json, country, scope, "
        "scope_reason, categories_json, language, enabled, first_seen, "
        "updated_at) VALUES (?, ?, ?, ?, 'in_scope', 'test row', '[]', ?, 1, "
        "?, ?)",
        (
            broker_id,
            name,
            json.dumps([domain]),
            country,
            language,
            NOW,
            NOW,
        ),
    )
    contact_id = None
    if contact:
        cursor = conn.execute(
            "INSERT INTO broker_contacts (broker_id, kind, value, status, "
            "source, licence, offdomain, created_at, updated_at) "
            "VALUES (?, ?, ?, 'active', 'human', 'own', 0, ?, ?)",
            (broker_id, kind, contact, NOW, NOW),
        )
        contact_id = int(cursor.lastrowid)
    return contact_id


def _insert_case(conn, subject_id, broker_id, *, ref=None, round_number=1,
                 stage="new"):
    ref = ref or util.new_ref()
    cursor = conn.execute(
        "INSERT INTO cases (ref, subject_id, broker_id, round, stage, "
        "opened_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ref, subject_id, broker_id, round_number, stage, NOW, NOW),
    )
    return int(cursor.lastrowid), ref


def _plan_request(
    conn,
    subject_id,
    broker_id,
    *,
    kind="access",
    language=None,
    round_number=1,
    contact_id=None,
    state="planned",
    state_reason=None,
    case_ref=None,
):
    """Insert one planned request, as WP09's ``insert_planned`` would."""
    if language is None:
        broker_row = conn.execute(
            "SELECT * FROM brokers WHERE id = ?", (broker_id,)
        ).fetchone()
        language = drafting.letter_language(broker_row, conn, dry=False)
    if contact_id is None:
        contact = brokers.pick_contact(conn, broker_id)
        contact_id = contact["id"] if contact is not None else None

    case_id, case_ref = _insert_case(
        conn,
        subject_id,
        broker_id,
        ref=case_ref,
        round_number=round_number,
    )
    ref = f"{case_ref}-01"
    cursor = conn.execute(
        "INSERT INTO requests (ref, case_id, subject_id, broker_id, kind, "
        "round, parent_ref, contact_id, language, template_id, "
        "template_sha256, body_sha256, state, state_reason, created_at, "
        "updated_at) VALUES (?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, NULL, ?, ?, ?, ?)",
        (
            ref,
            case_id,
            subject_id,
            broker_id,
            kind,
            round_number,
            contact_id,
            language,
            f"{language}/{kind}",
            drafting.template_sha256(language, kind),
            state,
            state_reason,
            NOW,
            NOW,
        ),
    )
    return {
        "id": int(cursor.lastrowid),
        "ref": ref,
        "case_id": case_id,
        "case_ref": case_ref,
        "contact_id": contact_id,
    }


def _draft(conn, *, dry=False) -> int:
    return drafting.draft_pending(
        conn, config.load_config(), safety.load_safety(), dry=dry
    )


def _request(conn, ref):
    return conn.execute(
        "SELECT * FROM requests WHERE ref = ?", (ref,)
    ).fetchone()


def _count(conn, sql, params=()) -> int:
    return int(conn.execute(sql, params).fetchone()[0])


def _receipt_rows(conn, kind):
    return conn.execute(
        "SELECT * FROM receipts WHERE kind = ? ORDER BY seq", (kind,)
    ).fetchall()


def _receipt_content(row) -> bytes:
    return (paths.home() / row["content_path"]).read_bytes()


def _decoded(data: bytes):
    message = email.message_from_bytes(data)
    body = message.get_payload(decode=True) or b""
    return message.get("Subject", ""), body.decode("utf-8", "replace")


def _normalise(text: str) -> str:
    return text.replace("\r\n", "\n").strip()


class _AuthFailTransport:
    """A fake transport whose login always fails (never reaches a broker)."""

    def __init__(self):
        self.calls = 0

    def send(self, message):
        self.calls += 1
        return mailer.SendResult(
            "auth_failed", 535, "authentication failed", {"fake": True}
        )

    def close(self):
        return None


class TestMailer(unittest.TestCase):
    """WP08b: sending, dry runs, caps, the journal and the send-time re-checks."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "home"

        self._env = clean_env(BR_HOME=str(self.home), BR_TODAY=TODAY)
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None); self._person = person_at_terminal(); self._person.__enter__(); self.addCleanup(self._person.__exit__, None, None, None)

        paths.ensure_home()
        (self.home / "config.toml").write_bytes(config.DEFAULTS_PATH.read_bytes())
        (self.home / "safety.toml").write_bytes(safety.DEFAULTS_PATH.read_bytes())

        self.server = FakeSMTP()
        self.server.start()
        self.addCleanup(self.server.stop)

        self.conn = db.connect()
        db.migrate(self.conn)
        self.addCleanup(self.conn.close)

    # -- small helpers -----------------------------------------------------
    def _subject(self, label="me", emails=None):
        return subjects.add(
            self.conn,
            label,
            "Pessoa Exemplo",
            "PT",
            emails or ["person@example.org"],
        )

    def _ready(self, *, lock=True):
        cleanup = make_send_ready(
            self.conn, self.home, self.server.port, lock=lock
        )
        self.addCleanup(cleanup)
        return config.load_config()

    def _draft(self, conn=None):
        return _draft(self.conn if conn is None else conn)

    def _send(self, *, dry, **kwargs):
        return mailer.send_drafted(
            self.conn, config.load_config(), safety.load_safety(), dry=dry,
            **kwargs
        )

    # -- tests -------------------------------------------------------------
    def test_01_three_access_requests_are_sent_journaled_and_deadlined(self):
        subject_id = self._subject()
        self._ready()
        for number in (2, 3, 4):
            broker_id = f"d-broker{number}-example"
            domain = f"broker{number}.example"
            contact_id = _insert_broker(
                self.conn,
                broker_id,
                domain,
                contact=f"privacy@{domain}",
            )
            _plan_request(
                self.conn,
                subject_id,
                broker_id,
                language="en",
                contact_id=contact_id,
            )

        self.assertEqual(_draft(self.conn), 3)
        result = self._send(dry=False)

        self.assertEqual(result["sent"], 3)
        self.assertEqual(len(self.server.messages), 3)
        self.assertEqual(
            _count(self.conn, "SELECT COUNT(*) FROM actions WHERE state='done'"),
            3,
        )
        self.assertEqual(
            _count(
                self.conn,
                "SELECT COUNT(*) FROM requests WHERE state='sent'",
            ),
            3,
        )

        transcripts = _receipt_rows(self.conn, "smtp_transcript")
        self.assertEqual(len(transcripts), 3)
        for row in transcripts:
            self.assertIn(b"queued as FAKE", _receipt_content(row))

        deadlines = self.conn.execute(
            "SELECT * FROM deadlines WHERE kind = 'statutory_response'"
        ).fetchall()
        self.assertEqual(len(deadlines), 3)
        for deadline in deadlines:
            receipt = datetime.date.fromisoformat(deadline["start_date"])
            self.assertEqual(
                deadline["due_date"], clock.response_due(receipt).isoformat()
            )

        for message in self.server.messages:
            self.assertEqual(len(message["rcpt"]), 1)

    def test_02_daily_new_request_cap_stops_the_third(self):
        _write_safety(self.home, max_new_requests_per_day=2)
        subject_id = self._subject()
        self._ready()
        for number in (2, 3, 4):
            broker_id = f"d-cap{number}-example"
            domain = f"cap{number}.example"
            contact_id = _insert_broker(
                self.conn, broker_id, domain, contact=f"privacy@{domain}"
            )
            _plan_request(
                self.conn,
                subject_id,
                broker_id,
                language="en",
                contact_id=contact_id,
            )
        self.assertEqual(_draft(self.conn), 3)

        result = self._send(dry=False)

        self.assertEqual(result["sent"], 2)
        self.assertEqual(len(self.server.messages), 2)
        self.assertEqual(
            _count(self.conn, "SELECT COUNT(*) FROM requests WHERE state='drafted'"),
            1,
        )

    def test_03_per_broker_weekly_cap_stops_the_third(self):
        subject_id = self._subject()
        self._ready()
        broker_id = "d-weekly-example"
        _insert_broker(
            self.conn, broker_id, "weekly.example", contact="privacy@weekly.example"
        )
        for round_number in (1, 2, 3):
            _plan_request(
                self.conn,
                subject_id,
                broker_id,
                language="en",
                round_number=round_number,
            )
        self.assertEqual(_draft(self.conn), 3)

        result = self._send(dry=False)

        self.assertEqual(result["sent"], 2)
        self.assertEqual(len(self.server.messages), 2)
        remaining = self.conn.execute(
            "SELECT round, state FROM requests ORDER BY round"
        ).fetchall()
        self.assertEqual([row["state"] for row in remaining], ["sent", "sent", "drafted"])

    def test_04_bounce_marks_the_request_and_the_contact(self):
        subject_id = self._subject()
        self._ready()
        broker_id = "d-bounce-broker-example"
        contact_id = _insert_broker(
            self.conn,
            broker_id,
            "bounce-broker.example",
            contact="privacy-bounce@bounce-broker.example",
        )
        planned = _plan_request(
            self.conn, subject_id, broker_id, language="en", contact_id=contact_id
        )
        self._draft(self.conn)

        result = self._send(dry=False)

        self.assertEqual(result["bounced"], 1)
        request = _request(self.conn, planned["ref"])
        self.assertEqual(request["state"], "bounced")
        self.assertEqual(request["state_reason"], "smtp 550")

        contact = self.conn.execute(
            "SELECT * FROM broker_contacts WHERE id = ?", (contact_id,)
        ).fetchone()
        self.assertEqual(contact["hard_bounces"], 1)
        self.assertIsNotNone(contact["first_hard_bounce_at"])
        self.assertEqual(
            _count(
                self.conn,
                "SELECT COUNT(*) FROM list_health_events WHERE kind='hard_bounce'",
            ),
            1,
        )

    def test_05_hangup_is_unknown_and_never_replayed(self):
        subject_id = self._subject()
        self._ready()
        broker_id = "d-hangup-example"
        planned = _plan_request(
            self.conn, subject_id, broker_id, language="en",
            contact_id=_insert_broker(
                self.conn,
                broker_id,
                "hangup.example",
                contact="hangup@hangup.example",
            ),
        )
        self._draft(self.conn)

        result = self._send(dry=False)

        self.assertEqual(result["unknown"], 1)
        self.assertEqual(self.server.messages, [])
        request = _request(self.conn, planned["ref"])
        self.assertEqual(request["state"], "send_unknown")
        self.assertEqual(
            _count(
                self.conn,
                "SELECT COUNT(*) FROM actions WHERE state='unknown'",
            ),
            1,
        )
        tasks = self.conn.execute(
            "SELECT * FROM human_tasks WHERE kind='unknown_outcome'"
        ).fetchall()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["task_key"], planned["ref"])

        second = self._send(dry=False)
        self.assertEqual(second["unknown"], 0)
        self.assertEqual(self.server.messages, [])
        self.assertEqual(
            _count(self.conn, "SELECT COUNT(*) FROM actions"), 1
        )

    def test_06_kill_file_stops_before_any_message(self):
        subject_id = self._subject()
        self._ready()
        _plan_request(
            self.conn, subject_id, "d-killed-example", language="en",
            contact_id=_insert_broker(
                self.conn,
                "d-killed-example",
                "killed.example",
                contact="privacy@killed.example",
            ),
        )
        self._draft(self.conn)
        (self.home / "KILL").write_bytes(b"test\n")

        result = self._send(dry=False)

        self.assertEqual(result["stop_reason"], "kill")
        self.assertEqual(len(self.server.messages), 0)
        self.assertEqual(
            _count(self.conn, "SELECT COUNT(*) FROM actions"), 0
        )

    def test_07_three_auth_failures_create_the_kill_file(self):
        subject_id = self._subject()
        self._ready()
        for number in (2, 3, 4):
            broker_id = f"d-auth{number}-example"
            domain = f"auth{number}.example"
            _plan_request(
                self.conn, subject_id, broker_id, language="en",
                contact_id=_insert_broker(
                    self.conn, broker_id, domain, contact=f"privacy@{domain}"
                ),
            )
        self._draft(self.conn)
        transport = _AuthFailTransport()

        with mock.patch.object(
            mailer, "_make_transport", return_value=transport
        ) as factory:
            result = self._send(dry=False)

        self.assertEqual(factory.call_count, 1)
        self.assertEqual(transport.calls, 3)
        self.assertEqual(result["stop_reason"], "auth")
        self.assertTrue((self.home / "KILL").is_file())
        self.assertIn(
            "smtp auth failed 3 times",
            (self.home / "KILL").read_text(encoding="utf-8"),
        )
        self.assertEqual(
            _count(self.conn, "SELECT COUNT(*) FROM requests WHERE state='drafted'"),
            3,
        )
        self.assertEqual(len(self.server.messages), 0)

    def test_08_spacing_between_three_messages(self):
        subject_id = self._subject()
        self._ready()
        for number in (2, 3, 4):
            broker_id = f"d-space{number}-example"
            domain = f"space{number}.example"
            _plan_request(
                self.conn, subject_id, broker_id, language="en",
                contact_id=_insert_broker(
                    self.conn, broker_id, domain, contact=f"privacy@{domain}"
                ),
            )
        self._draft(self.conn)
        recorder = []

        self._send(dry=False, sleep=recorder.append)

        self.assertEqual(recorder, [20, 20])

    def test_09_dry_run_writes_files_and_a_real_run_still_sends(self):
        subject_id = self._subject()
        refs = []
        for number in (2, 3):
            broker_id = f"d-dry{number}-example"
            domain = f"dry{number}.example"
            refs.append(
                _plan_request(
                    self.conn, subject_id, broker_id, language="en",
                    contact_id=_insert_broker(
                        self.conn, broker_id, domain, contact=f"privacy@{domain}"
                    ),
                )["ref"]
            )
        self._draft(self.conn)

        first = self._send(dry=True)

        self.assertEqual(first["dry_written"], 2)
        files = sorted((self.home / "outbox").glob("*.eml"))
        self.assertEqual(len(files), 2)
        self.assertEqual(
            _count(
                self.conn,
                "SELECT COUNT(*) FROM messages WHERE dry_run=1 AND direction='out'",
            ),
            2,
        )
        caps = mailer.caps_state(self.conn, util.today_local(), dry=False)
        self.assertEqual(caps["msgs_today"], 0)
        for ref in refs:
            request = _request(self.conn, ref)
            self.assertEqual(request["state"], "drafted")
        self.assertEqual(_count(self.conn, "SELECT COUNT(*) FROM actions"), 0)
        self.assertEqual(_count(self.conn, "SELECT COUNT(*) FROM deadlines"), 0)
        dry_receipts = _receipt_rows(self.conn, "outbound_eml")
        self.assertEqual(len(dry_receipts), 2)
        self.assertIn('"dry_run":true', dry_receipts[0]["meta_json"])

        second = self._send(dry=True)
        self.assertEqual(second["dry_written"], 0)
        self.assertEqual(second["skipped"], 2)
        self.assertEqual(len(list((self.home / "outbox").glob("*.eml"))), 2)
        self.assertEqual(
            _count(self.conn, "SELECT COUNT(*) FROM messages"), 2
        )

        self._ready()
        third = self._send(dry=False)
        self.assertEqual(third["sent"], 2)
        self.assertEqual(len(self.server.messages), 2)
        for ref in refs:
            self.assertEqual(_request(self.conn, ref)["state"], "sent")

    def test_10_the_password_never_reaches_a_receipt_or_the_log(self):
        subject_id = self._subject()
        self._ready()
        broker_id = "d-secret-example"
        _plan_request(
            self.conn, subject_id, broker_id, language="en",
            contact_id=_insert_broker(
                self.conn, broker_id, "secret.example",
                contact="privacy@secret.example",
            ),
        )
        self._draft(self.conn)
        password = os.environ["BR_SMTP_PASSWORD"].encode("utf-8")

        cli._setup_logging()
        try:
            result = self._send(dry=False)
        finally:
            cli._close_logging()

        self.assertEqual(result["sent"], 1)
        receipt_files = [
            path for path in (self.home / "receipts").rglob("*") if path.is_file()
        ]
        self.assertTrue(receipt_files)
        for path in receipt_files:
            self.assertNotIn(password, path.read_bytes(), str(path))

        log_path = self.home / "reports" / "brokerrights.log"
        self.assertTrue(log_path.is_file())
        self.assertNotIn(password, log_path.read_bytes())

    def test_11_template_edited_after_drafting_is_redrafted_and_sent(self):
        original = drafting.TEMPLATES_DIR
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "templates"
            shutil.copytree(original, copy)
            drafting.TEMPLATES_DIR = copy
            try:
                subject_id = self._subject()
                self._ready()
                broker_id = "d-edit-example"
                planned = _plan_request(
                    self.conn, subject_id, broker_id, language="en",
                    contact_id=_insert_broker(
                        self.conn,
                        broker_id,
                        "edit.example",
                        contact="privacy@edit.example",
                    ),
                )
                self._draft(self.conn)

                template = copy / "en" / "access.txt"
                template.write_text(
                    template.read_text(encoding="utf-8")
                    + "\nEdited paragraph for the send test.\n",
                    encoding="utf-8",
                )

                with self.assertRaises(NotReady):
                    self._send(dry=False)
                self.assertEqual(self.server.messages, [])

                self.conn.execute(
                    "INSERT INTO sample_reviews (approved_at, templates_sha256, "
                    "approved_langs_json, samples_json) VALUES (?, ?, ?, '[]')",
                    (
                        util.utcnow_iso(),
                        drafting.templates_sha256(),
                        util.canonical_json(["en"]),
                    ),
                )

                result = self._send(dry=False)

                self.assertEqual(result["sent"], 1)
                self.assertEqual(len(self.server.messages), 1)
                _subject_line, body = _decoded(
                    self.server.messages[0]["data_bytes"]
                )
                self.assertIn("Edited paragraph for the send test.", body)

                request = _request(self.conn, planned["ref"])
                self.assertEqual(request["state"], "sent")
                self.assertTrue(
                    request["state_reason"].startswith(
                        "redrafted: template changed"
                    )
                )
                _subj, expected = drafting.render(
                    self.conn, dict(request), dry=False
                )
                self.assertEqual(
                    request["body_sha256"],
                    util.sha256_hex(expected.encode("utf-8")),
                )

                # A request drafted after the approval needs no redraft.
                second = _plan_request(
                    self.conn, subject_id, broker_id, language="en",
                    round_number=2,
                )
                self.assertEqual(_draft(self.conn), 1)
                again = self._send(dry=False)
                self.assertEqual(again["sent"], 1)
                second_row = _request(self.conn, second["ref"])
                self.assertEqual(second_row["state"], "sent")
                self.assertFalse(
                    (second_row["state_reason"] or "").startswith("redrafted")
                )
            finally:
                drafting.TEMPLATES_DIR = original

    def test_13_sender_checks_consent_per_subject_and_requires_a_sample(self):
        mine = self._subject("me")
        broker_id = "d-mine-example"
        _plan_request(
            self.conn, mine, broker_id, language="en",
            contact_id=_insert_broker(
                self.conn, broker_id, "mine.example", contact="privacy@mine.example"
            ),
        )
        self._ready()

        other = self._subject("other", ["person2@example.org"])
        other_broker = "d-other-example"
        other_plan = _plan_request(
            self.conn, other, other_broker, language="en",
            contact_id=_insert_broker(
                self.conn,
                other_broker,
                "other.example",
                contact="privacy@other.example",
            ),
        )
        self.assertEqual(_draft(self.conn), 2)

        result = self._send(dry=False)

        self.assertEqual(result["sent"], 1)
        self.assertEqual(len(self.server.messages), 1)
        self.assertEqual(
            _request(self.conn, other_plan["ref"])["state"], "drafted"
        )
        self.assertTrue(
            any("other" in warning for warning in result["warnings"]),
            result["warnings"],
        )

        self.conn.execute("DELETE FROM sample_reviews")
        with self.assertRaises(NotReady):
            self._send(dry=False)
        self.assertEqual(len(self.server.messages), 1)

        code, _output = _run_cli(["send", "--send"])
        self.assertEqual(code, 2)

    def test_14_agent_mode_is_refused_before_the_transport_exists(self):
        subject_id = self._subject()
        self._ready()
        broker_id = "d-agent-example"
        _plan_request(
            self.conn, subject_id, broker_id, language="en",
            contact_id=_insert_broker(
                self.conn, broker_id, "agent.example",
                contact="privacy@agent.example",
            ),
        )
        self._draft(self.conn)
        os.environ["BR_AGENT"] = "1"

        with mock.patch.object(mailer, "_make_transport") as factory:
            with self.assertRaises(NotReady) as caught:
                self._send(dry=False)
            factory.assert_not_called()

        self.assertEqual(caught.exception.exit_code, 30)
        self.assertEqual(len(self.server.messages), 0)
        self.assertEqual(
            _count(self.conn, "SELECT COUNT(*) FROM actions"), 0
        )

    def test_15_test_mode_refuses_a_real_transport(self):
        subject_id = self._subject()
        broker_id = "d-local-example"
        _plan_request(
            self.conn, subject_id, broker_id, language="en",
            contact_id=_insert_broker(
                self.conn, broker_id, "local.example",
                contact="privacy@local.example",
            ),
        )
        self._draft(self.conn)

        enable_test_mode(self.home)
        tables = _default_tables()
        tables["mail"].update(
            {
                "smtp_security": "starttls",
                "smtp_host": "smtp.example.org",
                "smtp_port": 587,
            }
        )
        _write_config(self.home, tables)

        with mock.patch.object(mailer, "_make_transport") as factory:
            with self.assertRaises(SafetyRefusal) as caught:
                self._send(dry=False)
            factory.assert_not_called()
        self.assertEqual(caught.exception.exit_code, 40)
        self.assertEqual(len(self.server.messages), 0)

        self._ready()
        result = self._send(dry=False)
        self.assertEqual(result["sent"], 1)
        self.assertEqual(len(self.server.messages), 1)

    def test_16_one_lock_and_one_claim(self):
        subject_id = self._subject()
        cfg = self._ready(lock=False)
        broker_id = "d-claim-example"
        planned = _plan_request(
            self.conn, subject_id, broker_id, language="en",
            contact_id=_insert_broker(
                self.conn, broker_id, "claim.example",
                contact="privacy@claim.example",
            ),
        )
        self._draft(self.conn)

        # (a) no run lock: refused, nothing sent.
        with self.assertRaises(NotReady) as caught:
            self._send(dry=False)
        self.assertEqual(caught.exception.exit_code, 30)
        self.assertEqual(len(self.server.messages), 0)

        util.acquire_run_lock()
        self.addCleanup(util.release_run_lock)

        # (b) a request already sending with a claimed action is not sent.
        self.conn.execute(
            "UPDATE requests SET state = 'sending' WHERE id = ?", (planned["id"],)
        )
        self.conn.execute(
            "INSERT INTO actions (action_key, kind, request_id, state, "
            "created_at, updated_at) VALUES (?, 'send', ?, 'claimed', ?, ?)",
            (
                util.sha256_hex(b"claimed-key"),
                planned["id"],
                NOW,
                NOW,
            ),
        )
        sending_row = _request(self.conn, planned["ref"])
        with mock.patch.object(
            mailer, "_select_sendable", return_value=[sending_row]
        ):
            first = self._send(dry=False)
        self.assertEqual(first["skipped"], 1)
        self.assertEqual(len(self.server.messages), 0)
        self.assertEqual(
            _request(self.conn, planned["ref"])["state"], "sending"
        )

        # (c) a conditional UPDATE that changes no row skips the request.
        second_plan = _plan_request(
            self.conn, subject_id, broker_id, language="en", round_number=2
        )
        self._draft(self.conn)
        stale = _request(self.conn, second_plan["ref"])

        def _race(_conn):
            other = db.connect()
            try:
                other.execute(
                    "UPDATE requests SET state = 'sending', updated_at = ? "
                    "WHERE id = ?",
                    (util.utcnow_iso(), stale["id"]),
                )
            finally:
                other.close()
            return [stale]

        with mock.patch.object(mailer, "_select_sendable", side_effect=_race):
            third = self._send(dry=False)

        self.assertEqual(third["skipped"], 1)
        self.assertEqual(len(self.server.messages), 0)
        self.assertEqual(
            _request(self.conn, second_plan["ref"])["state"], "sending"
        )

        # (d) the journal alone blocks a resend: the request is back in
        # 'drafted' (reset by hand) and the real action key is already 'unknown'.
        third_plan = _plan_request(
            self.conn, subject_id, broker_id, language="en", round_number=3
        )
        self._draft(self.conn)
        drafted = _request(self.conn, third_plan["ref"])
        real_key = util.sha256_hex(
            ("send|" + str(drafted["ref"]) + "|" + str(drafted["body_sha256"])).encode("utf-8")
        )
        self.conn.execute(
            "INSERT INTO actions (action_key, kind, request_id, state, "
            "created_at, updated_at) VALUES (?, 'send', ?, 'unknown', ?, ?)",
            (real_key, drafted["id"], NOW, NOW),
        )
        fourth = self._send(dry=False)
        self.assertEqual(fourth["skipped"], 1)
        self.assertEqual(len(self.server.messages), 0)
        after = _request(self.conn, third_plan["ref"])
        self.assertEqual(after["state"], "drafted")
        self.assertEqual(after["attempts"], drafted["attempts"])

    def test_17_interrupted_claims_become_unknown_and_are_not_replayed(self):
        subject_id = self._subject()
        self._ready()
        broker_id = "d-crash-example"
        planned = _plan_request(
            self.conn, subject_id, broker_id, language="en",
            contact_id=_insert_broker(
                self.conn, broker_id, "crash.example",
                contact="privacy@crash.example",
            ),
        )
        self.conn.execute(
            "UPDATE requests SET state = 'sending' WHERE id = ?", (planned["id"],)
        )
        self.conn.execute(
            "INSERT INTO actions (action_key, kind, request_id, state, "
            "created_at, updated_at) VALUES (?, 'send', ?, 'claimed', ?, ?)",
            (util.sha256_hex(b"crash-key"), planned["id"], NOW, NOW),
        )
        self.conn.execute(
            "INSERT INTO messages (direction, dry_run, request_id, case_id, "
            "broker_id, message_id_hdr, to_addr, received_at, size_bytes, "
            "smtp_response, created_at) "
            "VALUES ('out', 0, ?, ?, ?, ?, ?, ?, 10, 'claimed', ?)",
            (
                planned["id"],
                planned["case_id"],
                broker_id,
                f"<{planned['ref']}@example.org>",
                "privacy@crash.example",
                NOW,
                NOW,
            ),
        )

        recovered = mailer.recover_interrupted(self.conn)

        self.assertEqual(recovered, 1)
        self.assertEqual(
            _request(self.conn, planned["ref"])["state"], "send_unknown"
        )
        self.assertEqual(
            _count(
                self.conn, "SELECT COUNT(*) FROM actions WHERE state='unknown'"
            ),
            1,
        )
        self.assertEqual(
            _count(
                self.conn,
                "SELECT COUNT(*) FROM human_tasks WHERE kind='unknown_outcome'",
            ),
            1,
        )
        self.assertEqual(
            self.conn.execute(
                "SELECT smtp_response FROM messages WHERE request_id = ?",
                (planned["id"],),
            ).fetchone()[0],
            "claimed",
        )

        result = self._send(dry=False)
        self.assertEqual(len(self.server.messages), 0)
        self.assertEqual(result["sent"], 0)

    def test_18_caps_count_attempts_but_not_auth_failures(self):
        _write_safety(self.home, max_messages_per_day=2)
        subject_id = self._subject()
        self._ready()
        setups = (
            ("d-attempt-bounce", "attempt-bounce.example",
             "privacy-bounce@attempt-bounce.example"),
            ("d-attempt-hangup", "attempt-hangup.example",
             "hangup@attempt-hangup.example"),
            ("d-attempt-normal", "attempt-normal.example",
             "privacy@attempt-normal.example"),
        )
        for broker_id, domain, contact in setups:
            _plan_request(
                self.conn, subject_id, broker_id, language="en",
                contact_id=_insert_broker(
                    self.conn, broker_id, domain, contact=contact
                ),
            )
        self._draft(self.conn)

        result = self._send(dry=False)

        self.assertEqual(result["bounced"], 1)
        self.assertEqual(result["unknown"], 1)
        self.assertEqual(result["sent"], 0)
        states = [
            row["state"]
            for row in self.conn.execute(
                "SELECT state FROM requests ORDER BY id"
            ).fetchall()
        ]
        self.assertEqual(states, ["bounced", "send_unknown", "drafted"])
        caps = mailer.caps_state(self.conn, util.today_local(), dry=False)
        self.assertEqual(caps["msgs_today"], 2)

        # An auth failure reaches no broker: it must not spend the cap.
        wider = dict(safety.load_safety())
        wider["max_messages_per_day"] = 10
        transport = _AuthFailTransport()
        with mock.patch.object(
            mailer, "_make_transport", return_value=transport
        ):
            mailer.send_drafted(
                self.conn, config.load_config(), wider, dry=False
            )
        self.assertEqual(transport.calls, 1)
        caps = mailer.caps_state(self.conn, util.today_local(), dry=False)
        self.assertEqual(caps["msgs_today"], 2)
        self.assertEqual(
            self.conn.execute(
                "SELECT smtp_response FROM messages ORDER BY id DESC LIMIT 1"
            ).fetchone()[0],
            "auth_failed: not transmitted",
        )

    def test_19_language_is_checked_again_at_send_time(self):
        subject_id = self._subject()
        self._ready()
        broker_id = "d-pt-language-example"
        planned = _plan_request(
            self.conn, subject_id, broker_id, language="pt",
            contact_id=_insert_broker(
                self.conn,
                broker_id,
                "pt-language.example",
                country="PT",
                language="pt",
                contact="privacy@pt-language.example",
            ),
        )
        self.assertEqual(_draft(self.conn, dry=True), 1)
        self.assertEqual(_request(self.conn, planned["ref"])["language"], "pt")

        self.conn.execute(
            "UPDATE sample_reviews SET approved_langs_json = ? "
            "WHERE templates_sha256 = ?",
            (util.canonical_json(["en"]), drafting.templates_sha256()),
        )

        row = _request(self.conn, planned["ref"])
        english = dict(row)
        english["language"] = "en"
        _subj, expected_body = drafting.render(self.conn, english, dry=False)

        result = self._send(dry=False)

        self.assertEqual(result["sent"], 1)
        self.assertEqual(len(self.server.messages), 1)
        _subject_line, body = _decoded(self.server.messages[0]["data_bytes"])
        self.assertEqual(_normalise(body), _normalise(expected_body))
        self.assertEqual(_request(self.conn, planned["ref"])["language"], "en")

    def test_20_a_broker_disabled_after_drafting_gets_nothing(self):
        brokers.import_seed(self.conn, path=FIXTURE)
        subject_id = self._subject()
        self._ready()
        ids = (
            "d-pt-people-example",
            "d-es-lists-example",
            "d-de-adr-example",
        )
        planned = {
            broker_id: _plan_request(self.conn, subject_id, broker_id)
            for broker_id in ids
        }
        self.assertEqual(_draft(self.conn), 3)

        code, _output = _run_cli(["brokers", "disable", "d-es-lists-example"])
        self.assertEqual(code, 0)

        dry = self._send(dry=True)

        self.assertEqual(dry["dry_written"], 2)
        self.assertEqual(len(list((self.home / "outbox").glob("*.eml"))), 2)
        es_request = _request(self.conn, planned["d-es-lists-example"]["ref"])
        self.assertEqual(es_request["state"], "drafted")

        result = self._send(dry=False)
        es_request = _request(self.conn, planned["d-es-lists-example"]["ref"])
        self.assertEqual(es_request["state"], "cancelled")
        self.assertEqual(es_request["state_reason"], "not eligible at send time")

        self.assertEqual(result["sent"], 2)
        self.assertEqual(len(self.server.messages), 2)
        recipients = [
            message["rcpt"][0] for message in self.server.messages
        ]
        self.assertFalse(
            any(rcpt.endswith("es-lists.example") for rcpt in recipients)
        )

    def test_21_a_new_or_dead_contact_is_handled_at_send_time(self):
        brokers.import_seed(self.conn, path=FIXTURE)
        subject_id = self._subject()
        self._ready()
        pt_contact = brokers.pick_contact(self.conn, "d-pt-people-example")
        pt_plan = _plan_request(
            self.conn, subject_id, "d-pt-people-example",
            contact_id=pt_contact["id"],
        )
        es_contact = brokers.pick_contact(self.conn, "d-es-lists-example")
        es_plan = _plan_request(
            self.conn, subject_id, "d-es-lists-example",
            contact_id=es_contact["id"],
        )
        self.assertEqual(_draft(self.conn), 2)

        with human_gate_passes():
            code, _output = _run_cli(
                [
                    "brokers",
                    "set-contact",
                    "d-pt-people-example",
                    "--email",
                    "privacy2@pt-people.example",
                    "--evidence-url",
                    "https://pt-people.example/privacy",
                ]
            )
        self.assertEqual(code, 0)
        self.conn.execute(
            "UPDATE broker_contacts SET status = 'dead', updated_at = ? "
            "WHERE id = ?",
            (util.utcnow_iso(), es_contact["id"]),
        )

        result = self._send(dry=False)

        self.assertEqual(result["sent"], 1)
        self.assertEqual(len(self.server.messages), 1)
        message = self.server.messages[0]
        self.assertEqual(message["rcpt"], ["privacy2@pt-people.example"])
        _subject_line, _body = _decoded(message["data_bytes"])
        headers = email.message_from_bytes(message["data_bytes"])
        self.assertEqual(headers.get("To"), "privacy2@pt-people.example")

        pt_request = _request(self.conn, pt_plan["ref"])
        self.assertEqual(pt_request["state"], "sent")
        self.assertTrue(pt_request["state_reason"].startswith("readdressed"))
        new_contact = self.conn.execute(
            "SELECT id FROM broker_contacts WHERE value = ?",
            ("privacy2@pt-people.example",),
        ).fetchone()
        self.assertEqual(pt_request["contact_id"], new_contact["id"])

        es_request = _request(self.conn, es_plan["ref"])
        self.assertEqual(es_request["state"], "cancelled")
        self.assertEqual(es_request["state_reason"], "no active contact")
        case = self.conn.execute(
            "SELECT stage FROM cases WHERE id = ?", (es_plan["case_id"],)
        ).fetchone()
        self.assertEqual(case["stage"], "needs_address")
        task = self.conn.execute(
            "SELECT * FROM human_tasks WHERE kind='new_address'"
        ).fetchone()
        self.assertIsNotNone(task)
        self.assertEqual(task["task_key"], es_plan["ref"])

    def test_21b_readdressing_a_letter_that_waits_for_its_retry_keeps_it_retryable(self):  # I16 (FIX122)
        brokers.import_seed(self.conn, path=FIXTURE)
        subject_id = self._subject()
        self._ready()
        contact = brokers.pick_contact(self.conn, "d-pt-people-example")
        plan = _plan_request(self.conn, subject_id, "d-pt-people-example", contact_id=contact["id"])
        self.conn.execute("UPDATE requests SET state = 'failed', state_reason = 'tempfail 451', attempts = 1 "
                          "WHERE ref = ?", (plan["ref"],))
        with human_gate_passes():
            code, _output = _run_cli(["brokers", "set-contact", "d-pt-people-example", "--email",
                                      "privacy2@pt-people.example", "--evidence-url", "https://pt-people.example/privacy"])
        self.assertEqual(code, 0)
        self.assertEqual(mailer._recipient_check(self.conn, config.load_config(), _request(self.conn, plan["ref"]),
                                                 dry=False), "readdressed")
        after = _request(self.conn, plan["ref"])
        self.assertNotEqual(after["contact_id"], contact["id"])  # it was readdressed
        self.assertEqual((after["state"], after["state_reason"]), ("failed", "tempfail 451"))  # and still waits for its retry

    def _readdress_after_access(self, reply_class=None, *, needs_review=0, linked=True):
        """An access letter sent on 03-01 and a planned readdress letter; optionally a reply recorded on 03-03."""
        brokers.import_seed(self.conn, path=FIXTURE)
        subject_id = self._subject()
        self._ready()
        contact = brokers.pick_contact(self.conn, "d-pt-people-example")
        access = _plan_request(self.conn, subject_id, "d-pt-people-example", contact_id=contact["id"])
        self.conn.execute("UPDATE requests SET state = 'sent', sent_at = '2027-03-01T10:00:00Z', "
                          "receipt_date = '2027-03-01' WHERE id = ?", (access["id"],))
        cursor = self.conn.execute(
            "INSERT INTO requests (ref, case_id, subject_id, broker_id, kind, round, parent_ref, contact_id, language, "
            "template_id, template_sha256, state, created_at, updated_at) SELECT ?, case_id, subject_id, broker_id, "
            "'readdress', round, ref, contact_id, language, ?, ?, 'planned', ?, ? FROM requests WHERE id = ?",
            (f"{access['case_ref']}-02", "en/readdress", drafting.template_sha256("en", "readdress"), NOW, NOW,
             access["id"]))
        if reply_class is not None:
            self.conn.execute(
                "INSERT INTO messages (direction, request_id, case_id, broker_id, message_id_hdr, received_at, "
                "size_bytes, match_method, classification, confidence, needs_review, excerpt, links_json, "
                "attachments_json, created_at) VALUES ('in', ?, ?, 'd-pt-people-example', '<in1@pt-people.example>', "
                "'2027-03-03T10:00:00Z', 100, 'in_reply_to', ?, 0.9, ?, 'x', '[]', '[]', ?)",
                (access["id"] if linked else None, access["case_id"], reply_class, needs_review, NOW))
        self.assertEqual(self._draft(), 1)
        return access, _request(self.conn, f"{access['case_ref']}-02"), int(cursor.lastrowid)

    def _goes_out_with_its_own_date(self, reply_class, needs_review=0):
        _access, letter, _ = self._readdress_after_access(reply_class, needs_review=needs_review)
        result = self._send(dry=False)
        self.assertEqual((result["sent"], result["cancelled"]), (1, 0), result)
        self.assertEqual(_request(self.conn, letter["ref"])["state"], "sent")
        self.assertEqual(_count(self.conn, "SELECT COUNT(*) FROM deadlines WHERE request_id = ? "
                                "AND kind = 'statutory_response'", (letter["id"],)), 1)

    def test_21c_a_readdress_letter_whose_request_was_already_answered_is_still_sent_with_its_date(self):  # R20-A
        self._goes_out_with_its_own_date("data_provided")

    def test_21e_a_readdress_letter_with_no_earlier_reply_goes_with_its_own_date(self):  # control
        self._goes_out_with_its_own_date(None)

    def test_21a_a_dry_run_shows_the_letter_a_real_run_would_send_to_a_changed_address(self):
        brokers.import_seed(self.conn, path=FIXTURE)
        subject_id = self._subject()
        self._ready()
        pt_contact = brokers.pick_contact(self.conn, "d-pt-people-example")
        pt_plan = _plan_request(
            self.conn, subject_id, "d-pt-people-example",
            contact_id=pt_contact["id"],
        )
        es_contact = brokers.pick_contact(self.conn, "d-es-lists-example")
        es_plan = _plan_request(
            self.conn, subject_id, "d-es-lists-example",
            contact_id=es_contact["id"],
        )
        self.assertEqual(_draft(self.conn), 2)
        with human_gate_passes():
            code, _output = _run_cli(
                ["brokers", "set-contact", "d-pt-people-example", "--email",
                 "privacy2@pt-people.example", "--evidence-url",
                 "https://pt-people.example/privacy"]
            )
        self.assertEqual(code, 0)
        self.conn.execute(
            "UPDATE broker_contacts SET status = 'dead', updated_at = ? WHERE id = ?",
            (util.utcnow_iso(), es_contact["id"]),
        )

        result = self._send(dry=True)

        # The letter to the new address is shown; the one with no active address is not.
        self.assertEqual(result["dry_written"], 1)
        shown = [
            email.message_from_bytes(path.read_bytes())
            for path in (self.home / "outbox").glob("*.eml")
        ]
        self.assertEqual([item["To"] for item in shown], ["privacy2@pt-people.example"])
        self.assertTrue(any("not eligible" in item or "skipped" in item
                            for item in result["warnings"]))
        # A dry run changes nothing that decides what is sent later.
        for plan in (pt_plan, es_plan):
            row = _request(self.conn, plan["ref"])
            self.assertEqual(row["state"], "drafted")
        self.assertEqual(
            _request(self.conn, pt_plan["ref"])["contact_id"], pt_contact["id"])
        self.assertIsNone(self.conn.execute(
            "SELECT 1 FROM human_tasks WHERE kind = 'new_address'").fetchone())

    def test_21b_a_dry_run_shows_a_released_draft_refusal_and_publishes_no_letter(self):
        # FIX60: the dry run applies the released-draft check too; it reports the refusal and
        # writes no letter, and (unlike a real run) cancels and reopens nothing.
        brokers.import_seed(self.conn, path=FIXTURE)
        subject_id = self._subject()
        self._ready()
        contact = brokers.pick_contact(self.conn, "d-pt-people-example")
        plan = _plan_request(
            self.conn, subject_id, "d-pt-people-example", contact_id=contact["id"])
        self.assertEqual(_draft(self.conn), 1)
        changed = ({"id": 0}, "the recipient changed from the address you approved")
        with mock.patch.object(mailer, "_released_draft_change", return_value=changed):
            result = self._send(dry=True)
        self.assertEqual(result["dry_written"], 0)
        self.assertEqual(list((self.home / "outbox").glob("*.eml")), [])
        self.assertTrue(any("would refuse" in item and "recipient changed" in item
                            for item in result["warnings"]), result["warnings"])
        self.assertEqual(_request(self.conn, plan["ref"])["state"], "drafted")

    def test_22_a_narrowed_scope_cancels_the_unknown_broker(self):
        tables = _default_tables()
        tables["scope"]["include_unknown"] = True
        _write_config(self.home, tables)

        brokers.import_seed(self.conn, path=FIXTURE)
        self.conn.execute(
            "INSERT INTO broker_contacts (broker_id, kind, value, status, "
            "source, licence, offdomain, created_at, updated_at) "
            "SELECT 'd-unknown-example', 'privacy_email', "
            "'privacy@unknown.example', 'active', 'human', 'own', 0, ?, ? "
            "WHERE NOT EXISTS (SELECT 1 FROM broker_contacts WHERE "
            "broker_id = 'd-unknown-example' AND value = "
            "'privacy@unknown.example')",
            (NOW, NOW),
        )
        subject_id = self._subject()
        self._ready()
        pt_plan = _plan_request(
            self.conn, subject_id, "d-pt-people-example", language="en"
        )
        unknown_contact = brokers.pick_contact(self.conn, "d-unknown-example")
        unknown_plan = _plan_request(
            self.conn,
            subject_id,
            "d-unknown-example",
            language="en",
            contact_id=unknown_contact["id"],
        )
        self.assertEqual(_draft(self.conn), 2)

        narrowed = _default_tables()
        narrowed["scope"]["include_unknown"] = False
        narrowed["mail"].update(
            {
                "from_address": "person@example.org",
                "smtp_host": "127.0.0.1",
                "smtp_port": self.server.port,
                "smtp_security": "plain-localhost",
                "smtp_user": "person@example.org",
            }
        )
        _write_config(self.home, narrowed)
        _fake_consent(self.conn)

        result = self._send(dry=False)

        self.assertEqual(result["sent"], 1)
        self.assertEqual(len(self.server.messages), 1)
        self.assertFalse(
            any(
                rcpt.endswith("unknown.example")
                for message in self.server.messages
                for rcpt in message["rcpt"]
            )
        )
        self.assertEqual(
            _request(self.conn, pt_plan["ref"])["state"], "sent"
        )
        unknown_request = _request(self.conn, unknown_plan["ref"])
        self.assertEqual(unknown_request["state"], "cancelled")
        self.assertEqual(
            unknown_request["state_reason"], "not eligible at send time"
        )

    def test_23_a_refused_recipient_does_not_poison_the_next_message(self):
        subject_id = self._subject()
        self._ready()
        setups = (
            ("d-rset-bounce", "rset-bounce.example",
             "privacy-bounce@rset-bounce.example"),
            ("d-rset-normal", "rset-normal.example",
             "privacy@rset-normal.example"),
        )
        for broker_id, domain, contact in setups:
            _plan_request(
                self.conn, subject_id, broker_id, language="en",
                contact_id=_insert_broker(
                    self.conn, broker_id, domain, contact=contact
                ),
            )
        self._draft(self.conn)

        result = self._send(dry=False)

        self.assertEqual(result["bounced"], 1)
        self.assertEqual(result["sent"], 1)
        states = [
            row["state"]
            for row in self.conn.execute(
                "SELECT state FROM requests ORDER BY id"
            ).fetchall()
        ]
        self.assertEqual(states, ["bounced", "sent"])
        self.assertEqual(len(self.server.messages), 1)
        self.assertEqual(
            self.server.messages[0]["rcpt"], ["privacy@rset-normal.example"]
        )


    # -- review fixes F2, F5, F10 (T5) --------------------------------------
    def _smtp_cfg(self, security):
        return {
            "mail": {
                "smtp_host": "127.0.0.1",
                "smtp_port": self.server.port,
                "smtp_security": security,
                "smtp_user": "u",
            }
        }

    def test_24_starttls_failure_stops_the_run_without_unknown_outcomes(self):
        subject_id = self._subject()
        self._ready()
        for number in (2, 3):
            broker_id = f"d-tls{number}-example"
            domain = f"tls{number}.example"
            _plan_request(
                self.conn, subject_id, broker_id, language="en",
                contact_id=_insert_broker(
                    self.conn, broker_id, domain, contact=f"privacy@{domain}"
                ),
            )
        self._draft(self.conn)
        # The fake server offers no STARTTLS, so ``_connect`` refuses.
        transport = mailer.SmtpTransport(self._smtp_cfg("starttls"), "pw")

        with self.assertRaises(SafetyRefusal):
            self._send(dry=False, transport=transport)

        self.assertEqual(
            _count(self.conn, "SELECT COUNT(*) FROM requests WHERE state='drafted'"),
            2,
        )
        self.assertEqual(
            _count(self.conn, "SELECT COUNT(*) FROM requests WHERE state='send_unknown'"),
            0,
        )
        self.assertEqual(
            _count(self.conn, "SELECT COUNT(*) FROM human_tasks WHERE kind='unknown_outcome'"),
            0,
        )
        rows = self.conn.execute(
            "SELECT smtp_response FROM messages WHERE direction='out'"
        ).fetchall()
        self.assertEqual(len(rows), 1)  # the run stopped at the first candidate
        self.assertEqual(rows[0]["smtp_response"], "refused: not transmitted")
        caps = mailer.caps_state(self.conn, datetime.date.fromisoformat(TODAY), dry=False)
        self.assertEqual(caps["msgs_today"], 0)
        self.assertEqual(len(self.server.messages), 0)

    def test_25_data_command_reject_is_rejected_not_unknown(self):
        class _Client:
            def mail(self, _addr):
                return 250, b"ok"

            def rcpt(self, _addr):
                return 250, b"ok"

            def data(self, _eml):
                raise smtplib.SMTPDataError(554, b"5.7.1 policy refusal")

            def rset(self):
                return 250, b"ok"

        transport = mailer.SmtpTransport(self._smtp_cfg("plain-localhost"), None)
        transport._client = _Client()

        result = transport.send(
            {"from_addr": "person@example.org", "to_addr": "person2@example.org",
             "eml": b"Subject: x\r\n\r\nbody"}
        )

        self.assertEqual(result.status, "rejected")
        self.assertEqual(result.code, 554)
        self.assertEqual(result.transcript["data_reply"][0], 554)

    def test_26_unknown_smtp_security_is_refused_before_connecting(self):
        transport = mailer.SmtpTransport(self._smtp_cfg("bogus"), "pw")
        with mock.patch.object(mailer.smtplib, "SMTP") as plain:
            with self.assertRaises(SafetyRefusal):
                transport._connect()
        plain.assert_not_called()

    def test_27_sending_never_moves_a_case_out_of_escalation_or_complaint(self):
        subject_id = self._subject()
        outcomes = {}
        for number, start in enumerate(
            ("escalation_ready", "complaint_filed", "access_sent"), start=2
        ):
            broker_id = f"d-stage{number}-example"
            _insert_broker(
                self.conn, broker_id, f"stage{number}.example",
                contact=f"privacy@stage{number}.example",
            )
            planned = _plan_request(
                self.conn, subject_id, broker_id, kind="erasure_objection",
                language="en",
            )
            self.conn.execute(
                "UPDATE cases SET stage = ?, stage_reason = 'silence_access' "
                "WHERE id = ?",
                (start, planned["case_id"]),
            )
            request = _request(self.conn, planned["ref"])
            mailer._move_stage(self.conn, request, NOW)
            outcomes[start] = self.conn.execute(
                "SELECT stage, stage_reason FROM cases WHERE id = ?",
                (planned["case_id"],),
            ).fetchone()

        self.assertEqual(outcomes["escalation_ready"]["stage"], "escalation_ready")
        self.assertEqual(
            outcomes["escalation_ready"]["stage_reason"], "silence_access"
        )
        self.assertEqual(outcomes["complaint_filed"]["stage"], "complaint_filed")
        self.assertEqual(
            outcomes["complaint_filed"]["stage_reason"], "silence_access"
        )
        self.assertEqual(outcomes["access_sent"]["stage"], "erasure_sent")

    # -- R42 (finding B): a redraft never takes the retry mark off a failed letter ------------------------------------
    def _r42_failed_letter(self, language):
        """One first letter that met a temporary failure: state failed, ``tempfail ...``, attempts 1.  The templates
        are a copy, so a test may edit one."""
        original = drafting.TEMPLATES_DIR
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        copy = Path(tmp.name) / "templates"
        shutil.copytree(original, copy)
        drafting.TEMPLATES_DIR = copy
        self.addCleanup(setattr, drafting, "TEMPLATES_DIR", original)
        subject_id = self._subject()
        self._ready()
        contact = _insert_broker(self.conn, "d-pt-example", "pt.example", language=language,
                                 contact="tempfail@pt.example")
        planned = _plan_request(self.conn, subject_id, "d-pt-example", language=language, contact_id=contact)
        self._draft()
        self._send(dry=False)
        row = _request(self.conn, planned["ref"])
        self.assertEqual((row["state"], row["attempts"]), ("failed", 1))
        self.assertTrue(row["state_reason"].startswith("tempfail"))
        return planned["ref"], copy

    def _r42_approve(self, langs):
        self.conn.execute(
            "INSERT INTO sample_reviews (approved_at, templates_sha256, approved_langs_json, samples_json) "
            "VALUES (?, ?, ?, '[]')", (util.utcnow_iso(), drafting.templates_sha256(), util.canonical_json(langs)))

    def test_r42_a_language_fallback_then_a_full_cap_keeps_the_retry(self):
        # The order of the codex report.  RED on b51199f: after the capped run the row reads "redrafted: pt not
        # approved", no run selects it again, and attempts stays 1 on the later day
        ref, copy = self._r42_failed_letter("pt")
        template = copy / "pt" / "access.txt"
        template.write_text(template.read_text(encoding="utf-8") + "\nInvented edit for R42.\n", encoding="utf-8")
        self._r42_approve(["en"])  # the edit lapsed both approvals; English only is approved again
        real = mailer.caps_state

        def full(*args, **kwargs):
            state = dict(real(*args, **kwargs))
            state["new_today"] = 50
            return state

        with mock.patch.object(mailer, "caps_state", full):
            skipped = self._send(dry=False)
        self.assertGreaterEqual(skipped["skipped"], 1)
        row = _request(self.conn, ref)
        self.assertEqual((row["state"], row["language"], row["attempts"]), ("failed", "en", 1))
        self.assertTrue(row["state_reason"].startswith("tempfail"), row["state_reason"])

        with mock.patch.dict(os.environ, {"BR_TODAY": "2027-06-01"}):
            self._send(dry=False)  # the cap has cleared: the retry goes out (and meets the same temporary failure)
        row = _request(self.conn, ref)
        self.assertEqual(row["attempts"], 2)
        self.assertTrue(row["state_reason"].startswith("tempfail"))

    def test_r42_b_a_dry_run_after_a_template_change_keeps_the_retry(self):
        # Step 3 of send_drafted ("redrafted: template changed") runs in a dry run too.  RED on b51199f: the dry run
        # writes its reason over "tempfail ..." and the letter is never retried
        ref, copy = self._r42_failed_letter("en")
        template = copy / "en" / "access.txt"
        template.write_text(template.read_text(encoding="utf-8") + "\nInvented edit for R42.\n", encoding="utf-8")
        self._r42_approve(["en"])
        with mock.patch.dict(os.environ, {"BR_TODAY": "2027-06-01"}):
            self._send(dry=True)
        row = _request(self.conn, ref)
        self.assertEqual((row["state"], row["attempts"]), ("failed", 1))
        self.assertTrue(row["state_reason"].startswith("tempfail"), row["state_reason"])
        with mock.patch.dict(os.environ, {"BR_TODAY": "2027-06-02"}):
            self._send(dry=False)
        self.assertEqual(_request(self.conn, ref)["attempts"], 2)


class TestScopeNeverCancelsOpenCases(unittest.TestCase):
    """FIX33: nothing is sent outside the scope; open cases are paused, not cancelled."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name) / "home"

        self._env = clean_env(BR_HOME=str(self.home), BR_TODAY=TODAY)
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None); self._person = person_at_terminal(); self._person.__enter__(); self.addCleanup(self._person.__exit__, None, None, None)

        paths.ensure_home()
        (self.home / "config.toml").write_bytes(config.DEFAULTS_PATH.read_bytes())
        (self.home / "safety.toml").write_bytes(safety.DEFAULTS_PATH.read_bytes())

        self.server = FakeSMTP()
        self.server.start()
        self.addCleanup(self.server.stop)

        self.conn = db.connect()
        db.migrate(self.conn)
        self.addCleanup(self.conn.close)
        brokers.import_seed(self.conn, path=FIXTURE)
        self.subject_id = subjects.add(
            self.conn, "me", "Pessoa Exemplo", "PT", ["person@example.org"]
        )

    # -- helpers -----------------------------------------------------------
    def _cfg(self, **scope):
        cfg = config.load_config()
        cfg["scope"] = dict(cfg.get("scope", {}), **scope)
        return cfg

    def _ready(self):
        cleanup = make_send_ready(
            self.conn, self.home, self.server.port, lock=True
        )
        self.addCleanup(cleanup)

    def _send(self, cfg, *, dry):
        return mailer.send_drafted(
            self.conn, cfg, safety.load_safety(), dry=dry
        )

    def _open_reminder(self, broker_id):
        """A drafted reminder that follows a first letter of an open case."""
        planned = _plan_request(
            self.conn, self.subject_id, broker_id, kind="reminder",
            state="drafted",
        )
        self.conn.execute(
            "UPDATE requests SET parent_ref = ? WHERE id = ?",
            ("BR-PARENT-01", planned["id"]),
        )
        self.conn.execute(
            "UPDATE cases SET stage = 'access_sent' WHERE id = ?",
            (planned["case_id"],),
        )
        return planned

    def _state(self, planned):
        return _request(self.conn, planned["ref"])["state"]

    def _case(self, planned):
        return self.conn.execute(
            "SELECT * FROM cases WHERE id = ?", (planned["case_id"],)
        ).fetchone()

    def _ctx(self, cfg, *, send):
        return routine.RunContext(
            conn=self.conn, cfg=cfg, safety=None, send=send,
            today=util.today_local(), run_id=0,
        )

    # -- tests -------------------------------------------------------------
    def test_01_dry_run_with_only_leaves_an_open_case_reminder_planned(self):
        reminder = self._open_reminder("d-es-lists-example")

        self._send(self._cfg(only=["d-pt-people-example"]), dry=True)
        self.assertEqual(self._state(reminder), "drafted")

        self._send(self._cfg(), dry=True)
        self.assertEqual(self._state(reminder), "drafted")

    def test_02_international_off_leaves_an_open_case_reminder(self):
        reminder = self._open_reminder("d-uk-search-example")

        self._send(self._cfg(international=True), dry=True)
        self._send(self._cfg(international=False), dry=True)
        self.assertEqual(self._state(reminder), "drafted")


    def test_03_agent_cannot_disable_a_broker_with_an_open_case(self):
        reminder = self._open_reminder("d-es-lists-example")

        with mock.patch.dict(os.environ, {"BR_AGENT": "1"}):
            code, output = _run_cli(["brokers", "disable", "d-es-lists-example"])
        self.assertNotEqual(code, 0)
        self.assertEqual(
            self.conn.execute(
                "SELECT enabled FROM brokers WHERE id = 'd-es-lists-example'"
            ).fetchone()["enabled"],
            1,
        )
        self.assertEqual(self._state(reminder), "drafted")

        # A broker with no open case can still be disabled by an agent.
        with mock.patch.dict(os.environ, {"BR_AGENT": "1"}):
            code, _output = _run_cli(["brokers", "disable", "d-de-adr-example"])
        self.assertEqual(code, 0)

    def test_04_a_dry_run_never_cancels_or_readdresses_a_new_request(self):
        first = _plan_request(
            self.conn, self.subject_id, "d-es-lists-example", state="drafted"
        )
        self.conn.execute("UPDATE brokers SET enabled = 0 WHERE id = ?",
                          ("d-es-lists-example",))

        result = self._send(self._cfg(), dry=True)

        self.assertEqual(result["cancelled"], 0)
        self.assertEqual(self._state(first), "drafted")

    def test_05_a_real_run_sends_nothing_outside_scope_and_pauses_the_case(self):
        tables = _default_tables()
        tables["scope"]["only"] = ["d-pt-people-example"]
        _write_config(self.home, tables)
        self._ready()
        reminder = self._open_reminder("d-es-lists-example")
        first = _plan_request(
            self.conn, self.subject_id, "d-de-adr-example", state="drafted"
        )

        result = self._send(config.load_config(), dry=False)

        self.assertEqual(result["sent"], 0)
        self.assertEqual(len(self.server.messages), 0)
        # The held letter is stored, not cancelled and not sent.
        self.assertEqual(self._state(reminder), "drafted")
        self.assertIsNotNone(self._case(reminder)["paused_at"])
        # A new first request is still cancelled.
        self.assertEqual(self._state(first), "cancelled")
        self.assertEqual(
            _request(self.conn, first["ref"])["state_reason"],
            "not eligible at send time",
        )

        # A paused case's letters are not even candidates on the next run.
        result = self._send(config.load_config(), dry=False)
        self.assertEqual(result["sent"], 0)
        self.assertEqual(self._state(reminder), "drafted")

    def _add_deadline(self, planned, kind, start, due, *, paused_from=None):
        self.conn.execute(
            "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, "
            "basis, paused_from, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'test', ?, 'open', ?, ?)",
            (planned["case_id"], planned["id"], kind, start, due, paused_from, NOW, NOW))

    def _deadline(self, planned, kind):
        return self.conn.execute(
            "SELECT * FROM deadlines WHERE case_id = ? AND kind = ?",
            (planned["case_id"], kind)).fetchone()

    def _handle_time_on(self, day, only=None):
        with mock.patch.dict(os.environ, {"BR_TODAY": day}):
            ctx = self._ctx(self._cfg(only=only or []), send=True)
            followup.handle_time(ctx)
        return ctx

    def _pause_and_resume(self, reminder, pause_day, resume_day):
        self._handle_time_on(pause_day, ["d-pt-people-example"])
        self.assertIsNotNone(self._case(reminder)["paused_at"])
        self._handle_time_on(resume_day)
        self.assertIsNone(self._case(reminder)["paused_at"])

    def test_05a_a_scope_pause_never_moves_the_statutory_deadline(self):
        _write_config(self.home, _default_tables())
        self._ready()
        reminder = self._open_reminder("d-es-lists-example")
        self._add_deadline(reminder, "statutory_response", "2027-03-05", "2027-04-05")
        self._add_deadline(reminder, "rescan_due", "2027-03-05", "2028-03-05")
        # While the case is paused its held letter is not a candidate.
        self._handle_time_on("2027-03-20", ["d-pt-people-example"])
        self.assertEqual(self._send(config.load_config(), dry=False)["sent"], 0)
        self.assertEqual(self._state(reminder), "drafted")

        self._handle_time_on("2027-05-20")

        self.assertIsNone(self._case(reminder)["paused_at"])
        statutory = self._deadline(reminder, "statutory_response")
        self.assertEqual(statutory["due_date"], "2027-04-05")
        self.assertEqual(int(statutory["paused_days"]), 0)
        # Only our own re-scan date moves: 61 days from 03-20 to 05-20.
        self.assertEqual(self._deadline(reminder, "rescan_due")["due_date"], "2028-05-05")
        facts = complaints._facts(self.conn, self._case(reminder), [], "en")
        self.assertIn(drafting.format_date(datetime.date(2027, 4, 5), "en"), facts)
        self.assertNotIn(drafting.format_date(datetime.date(2027, 6, 5), "en"), facts)
        result = self._send(config.load_config(), dry=False)
        self.assertEqual(result["sent"], 1)
        self.assertEqual(self._state(reminder), "sent")
        self.assertTrue(self.server.messages[0]["rcpt"][0].endswith("es-lists.example"))

    def test_05a2_an_extended_deadline_that_passes_in_a_pause_stays_on_its_date(self):
        _write_config(self.home, _default_tables())
        self._ready()
        reminder = self._open_reminder("d-es-lists-example")
        self._add_deadline(reminder, "extended_response", "2027-03-05", "2027-06-05")

        self._pause_and_resume(reminder, "2027-03-20", "2027-07-20")

        self.assertEqual(self._deadline(reminder, "extended_response")["due_date"], "2027-06-05")

    def test_05a3_an_id_pause_overlapping_a_scope_pause_counts_its_days_once(self):
        _write_config(self.home, _default_tables())
        self._ready()
        reminder = self._open_reminder("d-es-lists-example")
        self._add_deadline(reminder, "statutory_response", "2027-03-05", "2027-04-05",
                           paused_from="2027-03-30")

        self._pause_and_resume(reminder, "2027-04-01", "2027-04-19")
        deadline = self._deadline(reminder, "statutory_response")
        self.assertEqual(int(deadline["paused_days"]), 0)
        self.assertEqual(deadline["paused_from"], "2027-03-30")
        followup._resume_one(self.conn, deadline, datetime.date(2027, 4, 20))

        resumed = self._deadline(reminder, "statutory_response")
        self.assertEqual(int(resumed["paused_days"]), 21)
        self.assertEqual(
            resumed["due_date"],
            clock.response_due(datetime.date(2027, 3, 5), 21).isoformat())

    def test_05a4_paused_cases_stay_visible_until_resumed(self):
        _write_config(self.home, _default_tables())
        self._ready()
        reminder = self._open_reminder("d-es-lists-example")
        ref = reminder["case_ref"]
        self._handle_time_on("2027-03-20", ["d-pt-people-example"])
        # A later run, with nothing new to pause, still reports it.
        second = self._handle_time_on("2027-03-21", ["d-pt-people-example"])
        line = next(w for w in second.warnings if ref in w)
        self.assertIn("since 2027-03-20", line)
        self.assertIn(f"cases resume {ref}", line)

        with mock.patch.dict(os.environ, {"BR_AGENT": "1"}):
            code, out = _run_cli(["cases", "list", "--json"])
            self.assertEqual(code, 0)
            case = json.loads(out)["data"]["cases"][0]
            self.assertIsNotNone(case["paused_at"])
            self.assertIn(f"cases resume {ref}", case["resume_hint"])
            code, out = _run_cli(["cases", "show", ref, "--json"])
            shown = json.loads(out)["data"]
            self.assertIsNotNone(shown["paused_at"])
            self.assertIn(f"cases resume {ref}", shown["resume_hint"])
            code, out = _run_cli(["status", "--json"])
            self.assertEqual(json.loads(out)["data"]["paused_cases"], 1)
        code, out = _run_cli(["cases", "list"])
        self.assertIn("PAUSED since 2027-03-20", out)

        self._handle_time_on("2027-03-22")
        with mock.patch.dict(os.environ, {"BR_AGENT": "1"}):
            code, out = _run_cli(["status", "--json"])
            self.assertEqual(json.loads(out)["data"]["paused_cases"], 0)

    def test_05a5_a_rescan_for_an_out_of_scope_broker_waits_unconsumed(self):
        _write_config(self.home, _default_tables())
        self._ready()
        reminder = self._open_reminder("d-es-lists-example")
        self.conn.execute("UPDATE cases SET stage = 'closed_no_data', closed_at = ? "
                          "WHERE id = ?", (NOW, reminder["case_id"]))
        self._add_deadline(reminder, "rescan_due", "2026-03-05", "2027-03-05")

        self._handle_time_on("2027-03-06", ["d-pt-people-example"])

        self.assertEqual(self._deadline(reminder, "rescan_due")["status"], "open")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM cases WHERE round = 2").fetchone()[0], 0)

        self._handle_time_on("2027-03-07")

        self.assertEqual(self._deadline(reminder, "rescan_due")["status"], "met")
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM cases WHERE round = 2").fetchone()[0], 1)

    def test_05c_a_dry_run_lists_would_pause_and_writes_nothing(self):
        tables = _default_tables()
        tables["scope"]["only"] = ["d-pt-people-example"]
        _write_config(self.home, tables)
        reminder = self._open_reminder("d-es-lists-example")
        before = [tuple(r) for r in self.conn.execute(
            "SELECT * FROM cases ORDER BY id").fetchall()]
        ctx = self._ctx(config.load_config(), send=False)

        data = followup.handle_time(ctx)

        self.assertEqual(
            [item["case"] for item in data["scope_pauses"]["would_pause"]],
            [reminder["case_ref"]],
        )
        self.assertEqual(data["scope_pauses"]["paused"], [])
        self.assertTrue(
            any("would be paused" in w and f"cases resume {reminder['case_ref']}" in w
                and "cases close" in w for w in ctx.warnings),
            ctx.warnings,
        )
        self.assertEqual(
            before,
            [tuple(r) for r in self.conn.execute(
                "SELECT * FROM cases ORDER BY id").fetchall()],
        )
        self._send(config.load_config(), dry=True)
        self.assertIsNone(self._case(reminder)["paused_at"])
        self.assertEqual(self._state(reminder), "drafted")

    def test_05d_a_real_run_names_the_paused_case_and_how_to_resume_or_close(self):
        tables = _default_tables()
        tables["scope"]["only"] = ["d-pt-people-example"]
        _write_config(self.home, tables)
        reminder = self._open_reminder("d-es-lists-example")
        ctx = self._ctx(config.load_config(), send=True)

        data = followup.handle_time(ctx)

        self.assertEqual(
            [item["broker_id"] for item in data["scope_pauses"]["paused"]],
            ["d-es-lists-example"],
        )
        self.assertIsNotNone(self._case(reminder)["paused_at"])
        line = next(w for w in ctx.warnings if reminder["case_ref"] in w)
        self.assertIn("d-es-lists-example", line)
        self.assertIn(f"cases resume {reminder['case_ref']}", line)
        self.assertIn(f"cases close {reminder['case_ref']}", line)

    def test_05e_an_erasure_letter_for_a_disabled_broker_is_never_sent(self):
        _write_config(self.home, _default_tables())
        self._ready()
        letter = _plan_request(
            self.conn, self.subject_id, "d-es-lists-example",
            kind="erasure_objection", state="drafted",
        )
        self.conn.execute(
            "UPDATE requests SET parent_ref = 'BR-PARENT-01' WHERE id = ?",
            (letter["id"],),
        )
        self.conn.execute(
            "UPDATE cases SET stage = 'erasure_queued' WHERE id = ?",
            (letter["case_id"],),
        )
        self.conn.execute(
            "UPDATE brokers SET enabled = 0 WHERE id = 'd-es-lists-example'"
        )

        result = self._send(config.load_config(), dry=False)

        self.assertEqual(result["sent"], 0)
        self.assertEqual(len(self.server.messages), 0)
        self.assertEqual(self._state(letter), "drafted")
        self.assertIsNotNone(self._case(letter)["paused_at"])

    def test_05f_narrowing_only_prints_the_open_cases_it_affects(self):
        reminder = self._open_reminder("d-es-lists-example")
        wide = consent.build_summary(self.conn, self.subject_id, self._cfg())
        self.assertEqual(wide["open_cases_paused"], [])

        narrow = consent.build_summary(
            self.conn, self.subject_id, self._cfg(only=["d-pt-people-example"])
        )
        self.assertEqual(
            [item["case"] for item in narrow["open_cases_paused"]],
            [reminder["case_ref"]],
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            consent._print_summary(narrow)
        self.assertIn("OPEN CASE PAUSED", out.getvalue())
        self.assertIn(reminder["case_ref"], out.getvalue())

    def test_05g_cases_resume_is_human_only_and_ends_the_pause(self):
        reminder = self._open_reminder("d-es-lists-example")
        self.conn.execute(
            "UPDATE cases SET paused_at = '2027-03-01T10:00:00Z' WHERE id = ?",
            (reminder["case_id"],),
        )

        with mock.patch.dict(os.environ, {"BR_AGENT": "1"}):
            code, _output = _run_cli(["cases", "resume", reminder["case_ref"]])
        self.assertNotEqual(code, 0)
        self.assertIsNotNone(self._case(reminder)["paused_at"])

        with human_gate_passes():
            code, output = _run_cli(["cases", "resume", reminder["case_ref"]])
        self.assertEqual(code, 0)
        self.assertIn(reminder["case_ref"], output)
        self.assertIsNone(self._case(reminder)["paused_at"])

    def test_05b_one_bad_only_id_skips_only_its_own_candidate(self):
        tables = _default_tables()
        tables["scope"]["only"] = ["d-es-lists-example", "d-pt-people-example"]
        _write_config(self.home, tables)
        self._ready()
        bad = _plan_request(
            self.conn, self.subject_id, "d-es-lists-example", state="drafted"
        )
        good = _plan_request(
            self.conn, self.subject_id, "d-pt-people-example", state="drafted"
        )
        self.conn.execute(
            "UPDATE brokers SET enabled = 0 WHERE id = ?", ("d-es-lists-example",)
        )

        result = self._send(config.load_config(), dry=False)

        self.assertEqual(self._state(good), "sent")
        self.assertEqual(result["sent"], 1)
        self.assertEqual(len(self.server.messages), 1)
        self.assertTrue(
            self.server.messages[0]["rcpt"][0].endswith("pt-people.example")
        )
        self.assertNotEqual(self._state(bad), "sent")
        self.assertTrue(
            any("d-es-lists-example" in w for w in result["warnings"]),
            result["warnings"],
        )

    def test_06_cancel_pending_cancels_for_a_person_and_refuses_an_agent(self):
        reminder = self._open_reminder("d-es-lists-example")

        with mock.patch.dict(os.environ, {"BR_AGENT": "1"}):
            code, _output = _run_cli(
                ["cases", "cancel-pending", reminder["case_ref"]]
            )
        self.assertNotEqual(code, 0)
        self.assertEqual(self._state(reminder), "drafted")

        with human_gate_passes():
            code, output = _run_cli(
                ["cases", "cancel-pending", reminder["case_ref"]]
            )
        self.assertEqual(code, 0)
        self.assertIn(reminder["ref"], output)
        self.assertEqual(self._state(reminder), "cancelled")

    def test_07_cancel_pending_asks_for_its_typed_phrase(self):
        reminder = self._open_reminder("d-es-lists-example")
        phrases = []

        def gate(action, phrase, **_kwargs):
            phrases.append(phrase)

        with mock.patch.object(safety, "require_human", gate):
            _run_cli(["cases", "cancel-pending", reminder["case_ref"]])

        self.assertEqual(phrases, ["CANCEL PENDING"])


class TestR41NoHostnameLookup(unittest.TestCase):
    """R41: the mail connection never asks the system for this computer's network name (``socket.getfqdn``).

    The stuck model-test workers of the v0.4.0 macOS jobs sat in that lookup, which ``smtplib.SMTP.__init__``
    makes when it is given no ``local_hostname``.  R41b: the greeting is the address of the connection's own end
    as an RFC 5321 literal, read from the socket before the first ``ehlo()``; ``[127.0.0.1]`` only when that
    address cannot be read.  Each test is RED on 65d2a44 by an assertion, or says why it is only a control.
    No network: the fake SMTP server on 127.0.0.1, or ``smtplib.SMTP`` and ``smtplib.SMTP_SSL`` replaced by
    mocks.  Every address and host name here is invented (192.0.2.0/24 and 2001:db8::/32 are documentation
    ranges)."""

    NAME = "[127.0.0.1]"
    MESSAGE = {"from_addr": "person@example.org", "to_addr": "person2@example.org",
               "eml": b"Subject: r41 (invented)\r\n\r\nbody\r\n"}
    #: name lookups a greeting must never make; each is replaced by a recorder in the helper tests
    LOOKUPS = ("getfqdn", "gethostname", "gethostbyname", "gethostbyname_ex", "gethostbyaddr", "getaddrinfo",
               "getnameinfo")

    def setUp(self):
        self._home = tempfile.TemporaryDirectory()
        self.addCleanup(self._home.cleanup)
        self._env = clean_env(BR_HOME=self._home.name)
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None)

    @staticmethod
    def _cfg(security, host="127.0.0.1", port=2525):
        return {"mail": {"smtp_host": host, "smtp_port": port, "smtp_security": security, "smtp_user": "u"}}

    @staticmethod
    def _recorder(calls):
        def getfqdn(*args, **kwargs):
            calls.append((args, kwargs))
            return "probe-host.invalid"  # has a dot, so smtplib would greet with it
        return getfqdn

    @staticmethod
    def _client(security, address):
        """Patch the constructor *security* uses; its client's socket reads *address* (an exception: raised).

        Returns (context manager, list of the ``local_hostname`` value at each ``ehlo()`` call)."""
        seen = []
        stack = contextlib.ExitStack()
        plain = stack.enter_context(mock.patch.object(mailer.smtplib, "SMTP"))
        secure = stack.enter_context(mock.patch.object(mailer.smtplib, "SMTP_SSL"))
        client = (secure if security == "ssl" else plain).return_value
        if isinstance(address, BaseException):
            client.sock.getsockname.side_effect = address
        else:
            client.sock.getsockname.return_value = address
        # a real ehlo() with no argument sends client.local_hostname: record its value at each call
        client.ehlo.side_effect = lambda *args, **kwargs: (seen.append(client.local_hostname), (250, b"ok"))[1]
        return stack, seen

    def test_a_a_plain_localhost_send_through_the_fake_server_makes_no_lookup_and_greets_with_its_own_address(self):
        # RED on 65d2a44: lookups holds the one call smtplib.SMTP.__init__ makes, and the greeting is the probe name.
        # R41b: the client end of a connection to 127.0.0.1 reads 127.0.0.1, so the fake server still gets [127.0.0.1]
        lookups = []
        with FakeSMTP() as server:
            transport = mailer.SmtpTransport(self._cfg("plain-localhost", port=server.port), None)
            try:
                with mock.patch("socket.getfqdn", self._recorder(lookups)):
                    result = transport.send(dict(self.MESSAGE))
            finally:
                transport.close()
            greetings = list(server.greetings)
            messages = len(server.messages)
        self.assertEqual(lookups, [])
        self.assertEqual(greetings, [self.NAME])  # the name the server received in EHLO
        self.assertEqual((result.status, result.code, messages), ("sent", 250, 1))  # the letter itself still goes

    def test_b_the_constant_reaches_both_constructors_and_both_ehlo_calls_greet_with_the_connection_address(self):
        # RED on 65d2a44: neither constructor gets local_hostname (the first assertion on the keyword fails).
        # R41b: a local address other than 127.0.0.1 reaches every greeting, in all three modes
        cases = (("plain-localhost", "127.0.0.1", "SMTP", 1, ("127.0.0.2", 40001), "[127.0.0.2]"),
                 ("starttls", "mail.example.invalid", "SMTP", 2, ("192.0.2.10", 40002), "[192.0.2.10]"),
                 ("ssl", "mail.example.invalid", "SMTP_SSL", 1, ("192.0.2.11", 40003), "[192.0.2.11]"))
        for security, host, used_name, ehlos, address, greeting in cases:
            stack, seen = self._client(security, address)
            with self.subTest(security=security), stack:
                transport = mailer.SmtpTransport(self._cfg(security, host=host), "pw")
                transport._connect()
                used = mailer.smtplib.SMTP_SSL if used_name == "SMTP_SSL" else mailer.smtplib.SMTP
                unused = mailer.smtplib.SMTP if used_name == "SMTP_SSL" else mailer.smtplib.SMTP_SSL
                self.assertEqual(used.call_count, 1)
                self.assertEqual(used.call_args.kwargs.get("local_hostname"), self.NAME)
                self.assertEqual(used.call_args.args, (host, 2525))
                self.assertEqual(used.call_args.kwargs.get("timeout"), mailer.SOCKET_TIMEOUT)
                unused.assert_not_called()
                # every ehlo() is called with no name, so smtplib sends local_hostname, which by then is the address
                self.assertEqual(used.return_value.ehlo.call_args_list, [mock.call()] * ehlos)
                self.assertEqual(seen, [greeting] * ehlos)
                self.assertEqual(used.return_value.local_hostname, greeting)
        self.assertEqual(getattr(mailer, "SMTP_LOCAL_HOSTNAME", None), self.NAME)

    def test_d_an_ipv6_connection_greets_with_an_ipv6_literal_and_an_unreadable_address_with_the_constant(self):
        # RED on 65d2a44: nothing sets local_hostname, so the value seen at ehlo() is a mock attribute, not the text.
        # IPv6 on ssl (scope part dropped), an IPv4-mapped address on plain-localhost, and on starttls a socket
        # whose address cannot be read: both greetings fall back to the constant
        cases = (("ssl", "mail.example.invalid", ("fe80::1%7", 40004, 0, 7), ["[IPv6:fe80::1]"]),
                 ("ssl", "mail.example.invalid", ("2001:db8::25", 40005, 0, 0), ["[IPv6:2001:db8::25]"]),
                 ("plain-localhost", "localhost", ("::ffff:127.0.0.1", 40006, 0, 0), ["[127.0.0.1]"]),
                 ("starttls", "mail.example.invalid", OSError("socket closed (invented)"), [self.NAME] * 2))
        for security, host, address, greetings in cases:
            stack, seen = self._client(security, address)
            with self.subTest(security=security, address=str(address)), stack:
                mailer.SmtpTransport(self._cfg(security, host=host), "pw")._connect()
                self.assertEqual(seen, greetings)

    def test_e_the_address_literal_helper_writes_rfc_5321_literals_and_looks_up_nothing(self):
        # RED on 65d2a44: the helpers do not exist (the first assertion fails)
        literal = getattr(mailer, "_address_literal", None)
        greeting = getattr(mailer, "_greeting_name", None)
        self.assertTrue(callable(literal) and callable(greeting))
        lookups = []

        def recorder(name):
            def lookup(*args, **kwargs):
                lookups.append(name)
                raise OSError("no lookup may happen here (invented)")
            return lookup

        with contextlib.ExitStack() as stack:
            for name in self.LOOKUPS:
                stack.enter_context(mock.patch.object(mailer.socket, name, recorder(name)))
            for address, expected in (("192.0.2.7", "[192.0.2.7]"),
                                      ("127.0.0.1", "[127.0.0.1]"),
                                      ("2001:db8:0:0:0:0:0:7", "[IPv6:2001:db8::7]"),
                                      ("fe80::1%eth0", "[IPv6:fe80::1]"),
                                      ("fe80::2%12", "[IPv6:fe80::2]"),
                                      ("::1", "[IPv6:::1]"),
                                      ("::ffff:192.0.2.8", "[192.0.2.8]"),
                                      ("", None),
                                      ("mail.example.invalid", None),
                                      ("/tmp/r41.sock", None),
                                      (None, None),
                                      (b"192.0.2.7", None)):
                with self.subTest(address=address):
                    self.assertEqual(literal(address), expected)

            def sock(read):
                return mock.Mock(sock=mock.Mock(getsockname=read))

            readable = sock(mock.Mock(return_value=("192.0.2.9", 40007)))
            self.assertEqual(greeting(readable), "[192.0.2.9]")
            self.assertEqual(greeting(sock(mock.Mock(return_value=("2001:db8::9", 40008, 0, 0)))),
                             "[IPv6:2001:db8::9]")
            # the last resort: no socket, a socket that cannot say its address, or an address that is no number
            self.assertEqual(greeting(mock.Mock(sock=None)), self.NAME)
            self.assertEqual(greeting(sock(mock.Mock(side_effect=OSError("not connected (invented)")))), self.NAME)
            self.assertEqual(greeting(sock(mock.Mock(return_value=()))), self.NAME)
            self.assertEqual(greeting(sock(mock.Mock(return_value="/tmp/r41.sock"))), self.NAME)
            self.assertEqual(greeting(sock(mock.Mock(return_value=("not-an-address.invalid", 0)))), self.NAME)
        self.assertEqual(lookups, [])

    def test_f_smtplib_connects_in_its_constructor_without_a_greeting_and_ehlo_and_helo_send_the_name_set_later(self):
        # A control, not a regression test: it checks smtplib itself (green on 65d2a44 too).  It pins what R41b
        # relies on: the constructor connects and reads the 220 but sends no EHLO, and ehlo()/helo() with no
        # argument send the local_hostname set after the constructor.  Through the fake server on 127.0.0.1.
        with FakeSMTP() as server:
            client = smtplib.SMTP("127.0.0.1", server.port, local_hostname=self.NAME, timeout=5)
            try:
                before = list(server.greetings)
                self.assertEqual(client.sock.getsockname()[0], "127.0.0.1")
                client.local_hostname = "[192.0.2.12]"
                self.assertEqual(client.ehlo()[0], 250)
                self.assertEqual(client.helo()[0], 250)
                after = list(server.greetings)
            finally:
                client.close()
        self.assertEqual(before, [])
        self.assertEqual(after, ["[192.0.2.12]", "[192.0.2.12]"])

    def test_c_the_test_http_server_starts_without_the_lookup(self):
        # RED on 65d2a44: http.server.HTTPServer.server_bind calls socket.getfqdn("127.0.0.1") once
        from .helpers import FakeHTTP
        lookups = []
        with mock.patch("socket.getfqdn", self._recorder(lookups)):
            with FakeHTTP({"/r41": {"ok": True}}) as fake:
                port = fake.port
        self.assertEqual(lookups, [])
        self.assertGreater(port, 0)


if __name__ == "__main__":
    unittest.main()
