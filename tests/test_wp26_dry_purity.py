"""Tests for FIX38: a dry or offline ``auto`` run writes nothing that changes later behaviour."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

from brokerrights import config, db, errors, followup, paths, routine, safety, subjects, util
from tests import helpers

# FIX43: a dry run works in a throwaway copy of the database and of the home folder, so NO
# table and NO file may differ afterwards, except the two documented dry outputs: new files in
# outbox/ (the dry outbox) and in reports/ (the run report), plus the log file the logger keeps.
# Nothing is excluded from the table snapshot: every row of every table is hashed.
DRY_OUTPUT_FOLDERS = ("outbox/", "reports/")
DRY_FILE_EXCLUSIONS = ("-wal", "-shm", ".db")

BROKER = "d-pt-people-example"
OTHER = "d-other-example"
REPRO = "d-repro-example"
DRAFT_KEY = "erasure_draft:"


def _snapshot_tables(conn) -> dict:
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name")]
    out = {}
    for name in tables:
        digest = hashlib.sha256()
        for row in conn.execute(f'SELECT * FROM "{name}" ORDER BY rowid'):
            digest.update(repr(tuple(row)).encode("utf-8"))
        out[name] = digest.hexdigest()
    return out


def _snapshot_files(home: Path) -> dict:
    out = {}
    for path in sorted(home.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(home).as_posix()
        if any(rel.endswith(x) for x in DRY_FILE_EXCLUSIONS):
            continue
        out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def _diff(before: dict, after: dict) -> list:
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))


class DryRunPurity(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        env = helpers.clean_env(BR_HOME=str(self.home))
        env.__enter__()
        self.addCleanup(env.__exit__, None, None, None)
        paths.ensure_home()
        helpers.enable_test_mode(self.home)
        os.environ["BR_TODAY"] = "2027-06-01"
        safety.write_default_safety()
        conn = db.connect()
        self.addCleanup(conn.close)
        db.migrate(conn)
        self.conn = conn
        self.subject_id = subjects.add(
            conn, "me", "Pessoa Exemplo", "PT", ["person@example.org"])
        now = util.utcnow_iso()
        for bid in (BROKER, OTHER, REPRO):
            conn.execute(
                "INSERT INTO brokers (id, name, domains_json, scope, scope_reason, language, "
                "country, first_seen, updated_at) VALUES (?, ?, ?, 'in_scope', 'test', 'en', "
                "'PT', ?, ?)", (bid, bid, json.dumps([bid[2:] + ".example"]), now, now))
            conn.execute(
                "INSERT INTO broker_contacts (broker_id, kind, value, status, source, licence, "
                "created_at, updated_at) VALUES (?, 'dpo_email', ?, 'active', 'test', 'own', "
                "?, ?)", (bid, f"dpo@{bid[2:]}.example", now, now))
        # open case, silent past its deadline, with a sent access request
        self.open_case = self._case("BR-OPENCASE", BROKER)
        sent = self._request(self.open_case, "access", "BR-OPENCASE-01", "sent", "")
        for kind, due in (("statutory_response", "2027-04-01"), ("rescan_due", "2027-05-01")):
            conn.execute(
                "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, "
                "status, created_at, updated_at) VALUES (?, ?, ?, '2027-03-01', ?, 'test', "
                "'open', ?, ?)", (self.open_case, sent, kind, due, now, now))
        # a pending planned letter on the open case
        self._request(self.open_case, "reminder", "BR-OPENCASE-02", "planned", "BR-OPENCASE-01")
        # paused case with a planned letter held back
        self.paused_case = self._case("BR-PAUSED00", OTHER, paused_at="2027-05-20T10:00:00Z")
        self._request(self.paused_case, "access", "BR-PAUSED00-01", "planned", "")
        # drafted erasure whose setting is off (draft_erasure_on_silence defaults to false)
        conn.execute(
            "INSERT INTO human_tasks (kind, case_id, broker_id, task_key, payload_json, status, "
            "created_at) VALUES ('erasure_draft', ?, ?, ?, ?, 'open', ?)",
            (self.open_case, BROKER, DRAFT_KEY + "BR-OPENCASE",
             json.dumps({"request_ref": "BR-OPENCASE-01"}), now))
        # the FIX43 repro: paused since 2027-04-20, broker back in scope, the reminder window
        # fell due on 2027-05-10, today is 2027-06-01
        self.repro_case = self._case("BR-REPRO000", REPRO, paused_at="2027-04-20T10:00:00Z")
        self._silent_case(self.repro_case, "BR-REPRO000", "2027-05-10")
        # an open case whose broker has no active contact and whose window is overdue
        conn.execute(
            "INSERT INTO brokers (id, name, domains_json, scope, scope_reason, language, "
            "country, first_seen, updated_at) VALUES ('d-nocontact-example', 'nc', ?, "
            "'in_scope', 'test', 'en', 'PT', ?, ?)",
            (json.dumps(["nocontact.example"]), now, now))
        self.nocontact_case = self._case("BR-NOCONTACT", "d-nocontact-example")
        conn.execute("INSERT INTO broker_contacts (broker_id, kind, value, status, source, "
                     "licence, created_at, updated_at) VALUES ('d-nocontact-example', "
                     "'dpo_email', 'old@nocontact.example', 'dead', 'test', 'own', ?, ?)",
                     (now, now))
        self._silent_case(self.nocontact_case, "BR-NOCONTACT", "2027-05-10")
        # an inbound message waiting in the drop folder, and a stale draft already above
        (self.home / "inbox-drop" / "waiting.eml").write_bytes(
            b"From: dpo@d-pt-people-example.example\nTo: person@example.org\n"
            b"Subject: Re: BR-OPENCASE-01\nMessage-ID: <w1@example.net>\n\nHello\n")
        conn.commit()

    def _case(self, ref, broker, paused_at=None):
        now = util.utcnow_iso()
        cur = self.conn.execute(
            "INSERT INTO cases (ref, subject_id, broker_id, round, stage, opened_at, "
            "updated_at, paused_at) VALUES (?, ?, ?, 1, 'access_sent', ?, ?, ?)",
            (ref, self.subject_id, broker, now, now, paused_at))
        return cur.lastrowid

    def _silent_case(self, case_id, ref, window_due):
        """A sent access request, its sent reminder and an open reminder window due *window_due*."""
        now = util.utcnow_iso()
        access = self._request(case_id, "access", ref + "-01", "sent", "")
        reminder = self._request(case_id, "reminder", ref + "-02", "sent", ref + "-01")
        self.conn.execute(
            "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, "
            "status, created_at, updated_at) VALUES (?, ?, 'reminder_window', '2027-04-19', ?, "
            "'test', 'open', ?, ?)", (case_id, reminder, window_due, now, now))
        self.conn.execute(
            "INSERT INTO deadlines (case_id, request_id, kind, start_date, due_date, basis, "
            "status, created_at, updated_at) VALUES (?, ?, 'statutory_response', '2027-03-01', "
            "'2027-03-31', 'test', 'missed', ?, ?)", (case_id, access, now, now))

    def _request(self, case_id, kind, ref, state, parent):
        now = util.utcnow_iso()
        broker = self.conn.execute(
            "SELECT broker_id FROM cases WHERE id = ?", (case_id,)).fetchone()[0]
        contact = self.conn.execute(
            "SELECT id FROM broker_contacts WHERE broker_id = ?", (broker,)).fetchone()[0]
        sent = state == "sent"
        cur = self.conn.execute(
            "INSERT INTO requests (ref, case_id, subject_id, broker_id, kind, round, "
            "parent_ref, contact_id, language, template_id, template_sha256, state, sent_at, "
            "receipt_date, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 1, ?, ?, 'en', ?, "
            "'x', ?, ?, ?, ?, ?)",
            (ref, case_id, self.subject_id, broker, kind, parent, contact, f"en/{kind}",
             state, now if sent else None, "2027-03-01" if sent else None, now, now))
        return cur.lastrowid

    def _draft_status(self, conn) -> str:
        return conn.execute(
            "SELECT status FROM human_tasks WHERE kind = 'erasure_draft'").fetchone()[0]

    def _checkpoint(self):
        self.conn.commit()
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def _assert_pure(self, **run_kwargs):
        self._checkpoint()
        tables_before = _snapshot_tables(self.conn)
        files_before = _snapshot_files(self.home)
        self.assertEqual(self._draft_status(self.conn), "open")
        routine._execute(send=False, **run_kwargs)
        check = db.connect()
        try:
            tables_after = _snapshot_tables(check)
            draft_after = self._draft_status(check)
            repro = check.execute(
                "SELECT stage, paused_at FROM cases WHERE id = ?",
                (self.repro_case,)).fetchone()
            tasks = check.execute(
                "SELECT kind FROM human_tasks WHERE kind IN ('complaint_filing', 'new_address')"
            ).fetchall()
        finally:
            check.close()
        files_after = _snapshot_files(self.home)
        self.assertEqual(self.conn.execute(
            "SELECT paused_at FROM cases WHERE id = ?", (self.paused_case,)).fetchone()[0],
            "2027-05-20T10:00:00Z", "a dry run changed a pause")
        self.assertEqual(draft_after, "open", "a dry run discarded the erasure draft")
        self.assertNotEqual(repro["stage"], "escalation_ready", "a dry run escalated a case")
        self.assertEqual(repro["paused_at"], "2027-04-20T10:00:00Z")
        self.assertEqual([t[0] for t in tasks], [], "a dry run opened a task")
        self.assertEqual(_diff(tables_before, tables_after), [],
                         "a dry run changed these tables")
        changed = _diff(files_before, files_after)
        self.assertEqual(
            [name for name in changed if not name.startswith(DRY_OUTPUT_FOLDERS)
             and name != "reports/brokerrights.log"], [],
            "a dry run changed files outside the dry outbox and the run report")
        self.assertEqual([name for name in changed if name in files_before
                          and name != "reports/brokerrights.log"], [],
                         "a dry run changed a file that was already there")
        self.assertFalse((self.home / "run.lock").exists(), "the run lock was left behind")

    def _semantic_state(self, conn) -> dict:
        known = ("BR-OPENCASE", "BR-PAUSED00", "BR-REPRO000", "BR-NOCONTACT")

        def mask(value):
            # a case opened by the run gets a random reference: compare it by its place
            if isinstance(value, str) and value.startswith("BR-") and not value.startswith(known):
                return "BR-<new>" + value[11:]
            return value

        def rows(sql):
            return sorted((tuple(mask(v) for v in r) for r in conn.execute(sql)), key=repr)
        return {
            "cases": rows("SELECT ref, stage, stage_reason, paused_at FROM cases ORDER BY ref"),
            "deadlines": rows(
                "SELECT c.ref, d.kind, d.due_date, d.status FROM deadlines d JOIN cases c "
                "ON c.id = d.case_id ORDER BY c.ref, d.kind, d.id"),
            "requests": rows(
                "SELECT ref, kind, state, parent_ref FROM requests ORDER BY ref"),
            "tasks": rows("SELECT kind, task_key, status FROM human_tasks "
                          "ORDER BY kind, task_key"),
            "incidents": rows("SELECT kind, COUNT(*) FROM incidents GROUP BY kind ORDER BY kind"),
        }

    def _real_time_step(self, home) -> tuple:
        """Run the time step as a real run does, on the database in *home*."""
        previous = os.environ["BR_HOME"]
        os.environ["BR_HOME"] = str(home)
        try:
            conn = db.connect()
            try:
                db.migrate(conn)
                ctx = SimpleNamespace(conn=conn, cfg=config.load_config(), send=True,
                                      warnings=[], results={})
                result = followup.handle_time(ctx)
                return result, self._semantic_state(conn)
            finally:
                conn.close()
        finally:
            os.environ["BR_HOME"] = previous

    def test_offline_auto_changes_nothing_but_documented_outputs(self):
        self._assert_pure(offline=True)

    def test_dry_auto_changes_nothing_but_documented_outputs(self):
        self._assert_pure()

    def test_a_real_run_after_a_dry_run_equals_a_real_run_without_it(self):
        self._checkpoint()
        twin = self.home.parent / "twin"
        shutil.copytree(self.home, twin)
        routine._execute(send=False)
        routine._execute(send=False, offline=True)
        after_dry, state_after_dry = self._real_time_step(self.home)
        alone, state_alone = self._real_time_step(twin)
        self.assertEqual(after_dry, alone)
        self.assertEqual(state_after_dry, state_alone)
        # the repro: the real run resumes the case and moves the window; nothing escalates
        cases = {row[0]: row for row in state_alone["cases"]}
        self.assertIsNone(cases["BR-REPRO000"][3])
        self.assertNotEqual(cases["BR-REPRO000"][1], "escalation_ready")
        window = [row for row in state_alone["deadlines"]
                  if row[0] == "BR-REPRO000" and row[1] == "reminder_window"]
        self.assertEqual(window, [("BR-REPRO000", "reminder_window", "2027-06-21", "open")])
        self.assertEqual(after_dry["escalated"], 1, "only the no-contact case escalates")

    def test_the_dry_preview_counts_equal_the_real_run_counts(self):
        # FIX54: the dry run must resume the case in its copy, or it shows the window unmoved
        # and previews two escalations (and an erasure draft) where a real run does one.
        twin = self.home.parent / "twin54"
        self._checkpoint()
        shutil.copytree(self.home, twin)

        def run(home, send):
            previous = os.environ["BR_HOME"]
            os.environ["BR_HOME"] = str(home)
            try:
                conn = db.connect()
                try:
                    db.migrate(conn)
                    ctx = SimpleNamespace(conn=conn, cfg=config.load_config(), send=send,
                                          warnings=[], results={})
                    result = followup.handle_time(ctx)
                    # drafts the time step made; the fixture's stale draft is real-run-only
                    tasks = conn.execute(
                        "SELECT COUNT(*) FROM human_tasks WHERE kind = 'erasure_draft' "
                        "AND task_key != ?", (DRAFT_KEY + "BR-OPENCASE",)).fetchone()[0]
                    return result, tasks
                finally:
                    conn.close()
            finally:
                os.environ["BR_HOME"] = previous

        dry, dry_drafts = run(self.home, False)
        real, real_drafts = run(twin, True)
        for key in ("reminders", "escalated", "rescans", "resumed"):
            self.assertEqual(dry[key], real[key], key)
        self.assertEqual(dry_drafts, real_drafts)
        self.assertEqual(real["escalated"], 1)
        self.assertEqual(dry["scope_pauses"]["would_resume"],
                         real["scope_pauses"]["resumed"])

    def test_a_dry_run_reports_would_resume_not_paused(self):
        self._checkpoint()
        ctx = SimpleNamespace(conn=self.conn, cfg=config.load_config(), send=False,
                              warnings=[])
        followup._scope_pauses(ctx, util.today_local())
        mine = [w for w in ctx.warnings if "BR-REPRO000" in w]
        self.assertEqual(len(mine), 1, mine)
        self.assertIn("would resume", mine[0])
        self.assertNotIn("put the broker back in scope", mine[0])

    def test_the_real_home_is_guarded_while_a_dry_run_works_in_its_copy(self):
        paths.protect(self.home)
        try:
            with self.assertRaises(errors.SafetyRefusal):
                db.connect()
            with self.assertRaises(errors.SafetyRefusal):
                util.atomic_write(self.home / "reports" / "x.txt", b"x")
        finally:
            paths.unprotect()
        util.atomic_write(self.home / "reports" / "x.txt", b"x")

    def test_discard_stale_drafts_is_real_run_only(self):
        ctx = SimpleNamespace(conn=self.conn, cfg=config.load_config(), send=False)
        self.assertEqual(followup._discard_stale_drafts(ctx), 0)
        self.assertEqual(self._draft_status(self.conn), "open")
        ctx.send = True
        self.assertEqual(followup._discard_stale_drafts(ctx), 1)
        self.assertEqual(self._draft_status(self.conn), "done")


SENTINEL = b"SENTINEL-FIX46-REPLY"


class DryRunPurityFileWriters(DryRunPurity):
    """FIX46: the same purity check with every file-writing path armed (bounces, heal, recovery,
    the maildrop).  Inherits the FIX43 tests, so they run again on the richer seed."""

    def setUp(self):
        super().setUp()
        conn = self.conn
        # 10 bounced requests: a real run's heal step would create the KILL file
        for n in range(10):
            self._request(self.open_case, "access", f"BR-BOUNCE{n:02d}-01", "bounced",
                          f"BR-BOUNCE-PARENT{n:02d}")
        # one hard bounce plus one DNS failure: learn_from_bounces would mark it dead
        conn.execute(
            "UPDATE broker_contacts SET hard_bounces = 1, dns_fail_count = 1 "
            "WHERE broker_id = ?", (OTHER,))
        # a request left in 'sending': recover_interrupted would open an unknown_outcome task
        self._request(self.paused_case, "reminder", "BR-SENDING0-01", "sending", "BR-PAUSED00-01")
        # a dropped multipart reply with a sentinel, and one malformed file
        reply = EmailMessage()
        reply["From"] = "dpo@d-pt-people-example.example"
        reply["To"] = "person@example.org"
        reply["Subject"] = "Re: BR-OPENCASE-01"
        reply["Message-ID"] = "<fix46@example.net>"
        reply.set_content(SENTINEL.decode("ascii"))
        reply.add_alternative("<p>" + SENTINEL.decode("ascii") + "</p>", subtype="html")
        (self.home / "inbox-drop" / "reply-multipart.eml").write_bytes(reply.as_bytes())
        (self.home / "inbox-drop" / "broken.eml").write_bytes(b"\x00\xff\xfe not a mail \x00")
        conn.commit()

    def _drop(self):
        return sorted(p.name for p in (self.home / "inbox-drop").iterdir())

    def test_the_four_situations_leave_no_trace_and_the_mail_stays_in_the_drop(self):
        before = self._drop()
        self.assertIn("reply-multipart.eml", before)
        for kwargs in ({"offline": True}, {}):
            self._assert_pure(**kwargs)
            self.assertEqual(self._drop(), before, "the dry run moved or consumed mail")
            self.assertFalse((self.home / "inbox-drop" / "done").exists())
            self.assertFalse((self.home / paths.KILL_NAME).exists(), "a dry run made KILL")

    def test_the_dry_report_says_what_would_be_ingested(self):
        _code, data, _path = routine._execute(send=False, offline=True)
        step = data["steps"]["ingest"]
        self.assertEqual(step["would_ingest"] + step["would_reject"], 3, step)
        self.assertGreaterEqual(step["would_ingest"], 2, step)
        self.assertIn("would be ingested", step["dry_note"])
        self.assertIn("would be rejected", step["dry_note"])

    def test_a_dry_run_cannot_move_a_file_in_the_real_drop(self):
        from brokerrights import inbound

        paths.protect(self.home)
        try:
            result = {"files": 0, "new": 0, "duplicates": 0, "needs_review": 0,
                      "by_kind": {}, "errors": []}
            inbound._ingest_maildrop(self.conn, config.load_config(), result)
        finally:
            paths.unprotect()
        self.assertEqual(result["files"], 0)
        self.assertTrue(result["errors"], "the guard did not stop the move")
        self.assertIn("reply-multipart.eml", self._drop())

    def test_dry_runs_leave_the_drop_and_the_kill_file_as_a_lone_real_run_finds_them(self):
        self._checkpoint()
        twin = self.home.parent / "twin"
        shutil.copytree(self.home, twin)
        routine._execute(send=False)
        routine._execute(send=False, offline=True)
        self.assertEqual(self._drop(), sorted(p.name for p in (twin / "inbox-drop").iterdir()))
        self.assertFalse((self.home / paths.KILL_NAME).exists())


class DryCopyRemoval(DryRunPurity):
    """FIX52: the throwaway copy is always removed, even with read-only receipts."""

    def _run_recording_copies(self, **patches):
        real = tempfile.mkdtemp
        made = []

        def spy(*args, **kwargs):
            path = real(*args, **kwargs)
            made.append(Path(path))
            return path

        with unittest.mock.patch.object(routine.tempfile, "mkdtemp", spy):
            with unittest.mock.patch.object(
                    routine.shutil, "rmtree", patches.get("rmtree", shutil.rmtree)):
                result = routine._execute(send=False)
        return made, result

    def test_a_dry_run_start_sweeps_old_copies_a_killed_run_left_behind(self):
        self.assertTrue(hasattr(routine, "sweep_stale_copies"), "no sweep of stale dry copies")
        old = Path(tempfile.mkdtemp(prefix="br-dry-"))
        young = Path(tempfile.mkdtemp(prefix="br-dry-"))
        other = Path(tempfile.mkdtemp(prefix="br-other-"))
        self.addCleanup(shutil.rmtree, young, True)
        self.addCleanup(shutil.rmtree, other, True)
        self.addCleanup(shutil.rmtree, old, True)
        (old / routine._DRY_SENTINEL).write_bytes(b"x")
        receipt = old / "receipts" / "r.bin"
        receipt.parent.mkdir()
        receipt.write_bytes(b"x")
        os.chmod(receipt, 0o400)  # receipts are read-only
        for folder in (old, other):
            os.utime(folder, (1, 1))
        made, (_code, data, _report) = self._run_recording_copies()
        self.assertFalse(old.exists(), "a day-old br-dry copy was not swept")
        self.assertTrue(young.exists(), "a young br-dry copy (maybe a live run) was swept")
        self.assertTrue(other.exists(), "a folder that is not a br-dry copy was swept")
        self.assertNotIn("error", data)

    def _stale_copy(self, sentinel=True):
        folder = Path(tempfile.mkdtemp(prefix="br-dry-"))
        self.addCleanup(shutil.rmtree, folder, True)
        if sentinel:
            (folder / routine._DRY_SENTINEL).write_bytes(b"x")
        os.utime(folder, (1, 1))
        return folder

    def _junction(self, link, target):
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                              capture_output=True)
        if made.returncode != 0:
            self.skipTest("cannot create a junction here")
        self.addCleanup(lambda: os.path.isdir(link) and os.rmdir(link))

    def _read_only_target(self):
        target = Path(tempfile.mkdtemp(prefix="br-target-"))
        self.addCleanup(shutil.rmtree, target, True)
        keep = target / "keep.bin"
        keep.write_bytes(b"x")
        os.chmod(keep, 0o400)
        self.addCleanup(os.chmod, keep, 0o600)
        return target, keep

    def test_a_br_dry_folder_without_the_sentinel_is_not_swept(self):
        mine = self._stale_copy(sentinel=False)
        (mine / "keep.txt").write_bytes(b"a person's own file")
        two_days_ago = time.time() - 2 * 86400  # writing the file made the folder new again
        os.utime(mine, (two_days_ago, two_days_ago))
        routine.sweep_stale_copies()
        self.assertTrue((mine / "keep.txt").exists(), "a br-dry folder without the sentinel was swept")

    def test_an_old_folder_with_the_sentinel_is_swept(self):
        ours = self._stale_copy()
        self.assertGreaterEqual(routine.sweep_stale_copies(), 1)
        self.assertFalse(ours.exists())

    @unittest.skipUnless(sys.platform == "win32", "junctions are Windows only")
    def test_a_junction_named_br_dry_is_not_followed_or_chmodded(self):
        target, keep = self._read_only_target()
        (target / routine._DRY_SENTINEL).write_bytes(b"x")
        link = Path(tempfile.gettempdir()) / ("br-dry-junction-" + target.name)
        self._junction(link, target)
        os.utime(target, (1, 1))
        routine.sweep_stale_copies()
        self.assertTrue(keep.exists(), "the junction target lost its file")
        self.assertFalse(os.stat(keep).st_mode & 0o200, "the junction target was made writable")

    @unittest.skipUnless(sys.platform == "win32", "junctions are Windows only")
    def test_a_junction_inside_a_stale_copy_is_removed_but_its_target_is_kept(self):
        ours = self._stale_copy()
        target, keep = self._read_only_target()
        deep = ours / "a" / "b"
        deep.mkdir(parents=True)
        self._junction(deep / "link", target)
        os.utime(ours, (1, 1))
        routine.sweep_stale_copies()
        self.assertFalse(ours.exists())
        self.assertTrue(keep.exists(), "a nested junction was followed and its target emptied")
        self.assertFalse(os.stat(keep).st_mode & 0o200, "a nested junction target was chmodded")

    def test_no_dry_copy_remains_after_a_dry_run_that_stores_a_receipt(self):
        made, (code, data, _report) = self._run_recording_copies()
        self.assertEqual(len(made), 1)
        self.assertFalse(made[0].exists(), "the br-dry copy was left behind")
        self.assertNotIn("error", data)

    def test_a_copy_that_cannot_be_removed_fails_the_run_loudly(self):
        made, (code, data, _report) = self._run_recording_copies(rmtree=lambda *a, **k: None)
        try:
            self.assertEqual(len(made), 1)
            self.assertTrue(made[0].exists())
            self.assertNotEqual(code, 0)
            self.assertIn("could not be removed", data.get("error", ""))
        finally:
            for folder, dirs, names in os.walk(made[0]):
                for name in dirs + names:
                    os.chmod(os.path.join(folder, name), 0o700)
            shutil.rmtree(made[0], ignore_errors=True)

    def test_an_unremovable_copy_exits_in_the_error_class_not_human_waiting(self):
        root = Path(__file__).resolve().parent.parent
        table = (root / "reference" / "TROUBLESHOOTING.md").read_text(encoding="utf-8")
        skill = (root / "SKILL.md").read_text(encoding="utf-8")
        self.assertRegex(table, r"\| 1 \| unexpected error \|[^\n]*could not be removed")
        self.assertRegex(skill, r"\| 1, 2 \|[^\n]*could not be removed")
        for earlier in (0, 10):
            def fake(*, leftover, earlier=earlier, **_kw):
                leftover.append("dry-run copy could not be removed: /x")
                return earlier, {"exit_code": earlier}, None

            with unittest.mock.patch.object(routine, "_execute_run", fake), \
                    contextlib.redirect_stderr(io.StringIO()):
                code, data, _report = routine._execute(send=False)
            self.assertEqual(code, 1, f"earlier exit {earlier} must become the error exit 1")
            self.assertEqual(data["exit_code"], 1)

    def test_fix75_an_unremovable_copy_is_exit_1_whatever_the_runs_own_code(self):
        for earlier in (20, 30, 40, 50):
            def fake(*, leftover, earlier=earlier, **_kw):
                leftover.append("dry-run copy could not be removed: /x")
                return earlier, {"exit_code": earlier}, None

            with unittest.mock.patch.object(routine, "_execute_run", fake), \
                    contextlib.redirect_stderr(io.StringIO()):
                code, data, _report = routine._execute(send=False)
            self.assertEqual(code, 1, f"earlier exit {earlier} must become the error exit 1")
            self.assertEqual(data["exit_code"], 1)

    def test_fix75_clearing_a_tree_does_not_chmod_through_a_hard_link(self):
        outside = Path(tempfile.mkdtemp(prefix="br-outside-"))
        self.addCleanup(shutil.rmtree, outside, True)
        original = outside / "receipt.bin"
        original.write_bytes(b"x")
        os.chmod(original, 0o400)
        self.addCleanup(os.chmod, original, 0o600)
        folder = Path(tempfile.mkdtemp(prefix="br-dry-"))

        def drop():  # R16-4: a read-only file keeps its folder on Windows, so make it writable first
            for item in folder.glob("*"):
                os.chmod(item, 0o600)
            shutil.rmtree(folder, ignore_errors=True)
            self.assertFalse(folder.exists(), "this test left its br-dry folder in the temp area")

        self.addCleanup(drop)
        try:
            os.link(original, folder / "linked.bin")
        except (OSError, NotImplementedError, AttributeError):
            self.skipTest("hard links are not supported here")
        plain = folder / "plain.bin"
        plain.write_bytes(b"y")
        os.chmod(plain, 0o400)
        before = os.stat(original).st_mode
        routine._clear_tree(str(folder))
        self.assertEqual(os.stat(original).st_mode, before, "a hard link was chmodded")
        self.assertTrue(os.stat(plain).st_mode & 0o200, "a plain file was not made writable")

    def _stuck_copy(self, person):
        """Run with an unremovable copy; return ``(code, data, stderr text, copy path)``."""
        err = io.StringIO()
        with unittest.mock.patch("brokerrights.agentview.is_person", return_value=person), \
                contextlib.redirect_stderr(err):
            made, (code, data, _report) = self._run_recording_copies(
                rmtree=lambda *a, **k: None)
        try:
            return code, data, err.getvalue(), str(made[0])
        finally:
            for folder, dirs, names in os.walk(made[0]):
                for name in dirs + names:
                    os.chmod(os.path.join(folder, name), 0o700)
            shutil.rmtree(made[0], ignore_errors=True)

    def test_a_person_is_told_the_reason_and_the_path_on_stderr_and_the_steps_stay(self):
        code, data, stderr, copy = self._stuck_copy(person=True)
        self.assertIn("could not be removed", stderr)
        self.assertIn(copy, stderr)
        self.assertIn("could not be removed", data["error"])
        self.assertNotIn(copy, json.dumps(data))
        self.assertTrue(data.get("steps"), "the step results are kept for --json")
        self.assertNotEqual(code, 0)
        self.assertEqual(data.get("exit_code", code), code)

    def test_the_agent_view_gets_the_reason_without_the_path(self):
        code, data, stderr, copy = self._stuck_copy(person=False)
        self.assertIn("could not be removed", stderr)
        self.assertNotIn(copy, stderr)
        self.assertNotIn(copy, json.dumps(data))
        self.assertNotEqual(code, 0)


class DryPublishOnlyWhatItCreated(unittest.TestCase):
    """FIX53: publish copies back only files the dry run made, never overwrites, and is capped."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        env = helpers.clean_env(BR_HOME=str(self.home))
        env.__enter__()
        self.addCleanup(env.__exit__, None, None, None)
        paths.ensure_home()
        helpers.enable_test_mode(self.home)
        (self.home / "outbox").mkdir(exist_ok=True)
        (self.home / "reports").mkdir(exist_ok=True)
        (self.home / "outbox" / "old.eml").write_bytes(b"old letter")
        (self.home / "reports" / "human.txt").write_bytes(b"before")

    def _sandbox(self):
        box = routine._DrySandbox()
        self.addCleanup(box.discard)
        box.enter()
        return box

    def test_publish_skips_drafts_and_copies_and_never_overwrites(self):
        box = self._sandbox()
        # what a dry run with draft_erasure_on_silence = true leaves in its copy
        (box.root / "outbox" / "drafts").mkdir(parents=True, exist_ok=True)
        (box.root / "outbox" / "drafts" / "BR-X.eml").write_bytes(b"erasure draft")
        (box.root / "outbox" / "BR-X-01-abc.eml").write_bytes(b"dry letter")
        (box.root / "reports" / "run.json").write_bytes(b"{}")
        # the dry run touches a copy of an existing file; a human changes the real one meanwhile
        (box.root / "reports" / "human.txt").write_bytes(b"dry copy edit")
        (self.home / "reports" / "human.txt").write_bytes(b"human edit")
        paths.unprotect()
        box.publish({}, "")
        self.assertFalse((self.home / "outbox" / "drafts").exists(), "a draft was published")
        self.assertEqual((self.home / "outbox" / "BR-X-01-abc.eml").read_bytes(), b"dry letter")
        self.assertEqual((self.home / "reports" / "run.json").read_bytes(), b"{}")
        self.assertEqual((self.home / "reports" / "human.txt").read_bytes(), b"human edit",
                         "publish wrote a stale copy over a human change")
        self.assertEqual((self.home / "outbox" / "old.eml").read_bytes(), b"old letter")

    def test_a_file_a_human_made_during_the_run_is_not_overwritten(self):
        box = self._sandbox()
        (box.root / "outbox" / "BR-Y-01-abc.eml").write_bytes(b"dry letter")
        paths.unprotect()
        (self.home / "outbox" / "BR-Y-01-abc.eml").write_bytes(b"human made")
        box.publish({}, "")
        self.assertEqual((self.home / "outbox" / "BR-Y-01-abc.eml").read_bytes(), b"human made")

    def test_dry_letters_do_not_pile_up_past_the_cap(self):
        self.assertTrue(hasattr(routine, "MAX_DRY_LETTERS"), "the dry letter cap does not exist")
        box = self._sandbox()
        for n in range(5):
            (box.root / "outbox" / f"BR-{n}-01-abc.eml").write_bytes(b"dry letter")
        with unittest.mock.patch.object(routine, "MAX_DRY_LETTERS", 3):
            box.publish({}, "")
        self.assertEqual(len(list((self.home / "outbox").glob("*.eml"))), 3)
        self.assertTrue((self.home / "outbox" / "old.eml").is_file())

    def _dry_run_with(self, *names):
        box = self._sandbox()
        for name in names:
            (box.root / "outbox" / name).write_bytes(b"dry " + name.encode())
        paths.unprotect()
        self.assertTrue(hasattr(box, "cap_warning"), "the sandbox has no cap_warning")
        warning = box.cap_warning()
        box.publish({}, "")
        return warning

    def _outbox(self):
        return sorted(p.name for p in (self.home / "outbox").glob("*.eml"))

    def test_two_dry_runs_in_a_row_leave_only_the_second_runs_letters(self):
        self._dry_run_with("BR-A-01-aaa.eml", "BR-B-01-bbb.eml")
        self.assertEqual(self._outbox(), ["BR-A-01-aaa.eml", "BR-B-01-bbb.eml", "old.eml"])
        self._dry_run_with("BR-C-01-ccc.eml")
        self.assertEqual(self._outbox(), ["BR-C-01-ccc.eml", "old.eml"])

    def test_a_real_or_edited_letter_is_never_removed_by_rotation(self):
        self._dry_run_with("BR-A-01-aaa.eml", "BR-B-01-bbb.eml")
        (self.home / "outbox" / "BR-B-01-bbb.eml").write_bytes(b"a human edited this")
        (self.home / "outbox" / "BR-real-01-zzz.eml").write_bytes(b"real letter")
        self._dry_run_with("BR-C-01-ccc.eml")
        self.assertEqual(self._outbox(), ["BR-B-01-bbb.eml", "BR-C-01-ccc.eml",
                                          "BR-real-01-zzz.eml", "old.eml"])

    def _dry_run_like_the_mailer(self, *names):
        """A dry run that, like mailer.send_drafted, skips a name already in its own outbox."""
        box = self._sandbox()
        written = []
        for name in names:
            if (box.root / "outbox" / name).exists():
                continue
            (box.root / "outbox" / name).write_bytes(b"dry " + name.encode())
            written.append(name)
        paths.unprotect()
        box.publish({}, "")
        return written

    def test_fixed_name_letters_are_there_after_two_and_three_dry_runs(self):
        fixed = ("BR-F-followup.eml", "BR-G-resumed.eml")
        for run in (1, 2, 3):
            written = self._dry_run_like_the_mailer(*fixed, f"BR-new{run}-01-abc.eml")
            self.assertEqual(written, list(fixed) + [f"BR-new{run}-01-abc.eml"], f"run {run}")
            self.assertEqual(self._outbox(), sorted(list(fixed) + [f"BR-new{run}-01-abc.eml",
                                                                    "old.eml"]), f"run {run}")
            for name in fixed:
                self.assertEqual((self.home / "outbox" / name).read_bytes(),
                                 b"dry " + name.encode())

    def test_a_fixed_name_letter_is_fresh_after_each_dry_run(self):
        self._dry_run_like_the_mailer("BR-F-followup.eml")
        box = self._sandbox()
        (box.root / "outbox" / "BR-F-followup.eml").write_bytes(b"fresh content")
        paths.unprotect()
        box.publish({}, "")
        self.assertEqual((self.home / "outbox" / "BR-F-followup.eml").read_bytes(), b"fresh content")

    def test_a_non_dry_file_with_a_fixed_name_is_never_touched_by_dry_runs(self):
        (self.home / "outbox" / "BR-F-followup.eml").write_bytes(b"a human wrote this")
        for _ in range(3):
            written = self._dry_run_like_the_mailer("BR-F-followup.eml", "BR-H-01-abc.eml")
            self.assertEqual(written, ["BR-H-01-abc.eml"])
            self.assertEqual((self.home / "outbox" / "BR-F-followup.eml").read_bytes(),
                             b"a human wrote this")

    def test_a_cap_hit_is_a_warning_in_the_summary_and_the_report(self):
        self.assertTrue(hasattr(routine, "MAX_DRY_LETTERS"), "the dry letter cap does not exist")
        safety.write_default_safety()

        def fake_send(ctx):
            for n in range(3):
                (paths.home() / "outbox" / f"BR-{n}-01-abc.eml").write_bytes(b"dry letter")
            return {}

        with unittest.mock.patch.object(routine, "MAX_DRY_LETTERS", 2),                 unittest.mock.patch.dict(routine.STEP_IMPL, {"send": fake_send, "preflight": lambda ctx: {}}):
            _code, data, report_path = routine._execute(send=False)
        self.assertTrue(any("dry letter" in w and "cap" in w for w in data["warnings"]), data)
        self.assertIn("dry letter", Path(report_path).read_text(encoding="utf-8"))
        self.assertEqual(len(self._outbox()), 2)

    def test_the_cap_warning_counts_the_withheld_letters(self):
        self.assertTrue(hasattr(routine, "MAX_DRY_LETTERS"), "the dry letter cap does not exist")
        box = self._sandbox()
        self.assertTrue(hasattr(box, "cap_warning"), "the sandbox has no cap_warning")
        for n in range(5):
            (box.root / "outbox" / f"BR-{n}-01-abc.eml").write_bytes(b"dry letter")
        with unittest.mock.patch.object(routine, "MAX_DRY_LETTERS", 3):
            warning = box.cap_warning()
        self.assertIsNotNone(warning)
        self.assertIn("3 dry letter", warning)  # old.eml fills one of the 3 places, 2 fit


if __name__ == "__main__":
    unittest.main()
