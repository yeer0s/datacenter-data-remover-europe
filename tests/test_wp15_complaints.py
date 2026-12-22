"""Tests for WP15: authorities and complaint packs (WP15a: ``authorities.py``, ``TestAuthorities``)."""

from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import io
import json
import os
import tempfile
import types
import unittest
from pathlib import Path

from brokerrights import (
    authorities, cli, clock, complaints, db, drafting, followup, legal, mailer, paths, receipts, routine,
    subjects)
from brokerrights.errors import UsageError
from tests import helpers
from tests import test_wp13_followup as wp13

ACCESS_REF = wp13.ACCESS_REF
PACK_NAME = "BR-ABCDEFGH-silence_access"


class TestAuthorities(unittest.TestCase):
    """WP15a: ``authorities.load`` and ``authorities.for_subject`` (test 6)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        env = helpers.clean_env(BR_HOME=str(self.home))
        env.__enter__()
        self.addCleanup(env.__exit__, None, None, None)
        paths.ensure_home()
        self.conn = db.connect()
        self.addCleanup(self.conn.close)
        db.migrate(self.conn)

    def _subject(self, sid):
        return self.conn.execute("SELECT * FROM subjects WHERE id = ?", (sid,)).fetchone()

    def test_load_twice_gives_one_pt_row(self):
        authorities.load(self.conn)
        authorities.load(self.conn)
        rows = self.conn.execute("SELECT * FROM authorities").fetchall()
        self.assertEqual([r["code"] for r in rows], ["PT"])
        row = rows[0]
        self.assertEqual(row["country"], "Portugal")
        self.assertEqual(row["name"], "Comissão Nacional de Proteção de Dados")
        self.assertEqual(row["acronym"], "CNPD")
        self.assertEqual(row["website"], "https://www.cnpd.pt/")
        self.assertEqual(row["complaint_url"], "https://www.cnpd.pt/cidadaos/participacoes/")
        self.assertEqual(row["postal_address"], "Av. D. Carlos I, 134, 1º, 1200-651 Lisboa, Portugal")
        self.assertEqual(row["email"], "geral@cnpd.pt")
        self.assertEqual(json.loads(row["languages_json"]), ["pt"])
        self.assertEqual(
            json.loads(row["source_urls_json"]),
            ["https://www.edpb.europa.eu/about-edpb/about-edpb/members_en",
             "https://www.cnpd.pt/cidadaos/participacoes/"])
        self.assertEqual(row["checked_on"], "2026-12-07")

    def test_for_subject_matches_country(self):
        authorities.load(self.conn)
        pt = subjects.add(self.conn, "me", "Pessoa Exemplo", "PT", ["person@example.org"])
        es = subjects.add(self.conn, "other", "Pessoa Exemplo", "ES", ["person2@example.org"])
        found = authorities.for_subject(self.conn, self._subject(pt))
        self.assertIsNotNone(found)
        self.assertEqual(found["code"], "PT")
        self.assertIsNone(authorities.for_subject(self.conn, self._subject(es)))

    def test_load_overwrites_changed_values(self):
        authorities.load(self.conn)
        self.conn.execute("UPDATE authorities SET email = 'old@example.org' WHERE code = 'PT'")
        authorities.load(self.conn)
        self.assertEqual(
            self.conn.execute("SELECT email FROM authorities WHERE code = 'PT'").fetchone()[0],
            "geral@cnpd.pt")

    def test_load_returns_entry_count(self):
        self.assertEqual(authorities.load(self.conn), 1)

    def test_for_subject_empty_table_gives_none(self):
        self.assertIsNone(authorities.for_subject(self.conn, {"country": "PT"}))
        authorities.load(self.conn)
        self.assertEqual(authorities.for_subject(self.conn, {"country": "pt"})["code"], "PT")

    def test_init_loads_authorities(self):
        from brokerrights import cli
        self.addCleanup(cli._close_logging)
        cli.cmd_init(None)
        conn = db.connect()
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM authorities").fetchone()[0], 1)


class TestComplaints(wp13._FollowupBase):
    """WP15b: ``complaints.py`` and the two ``complaint.txt`` templates (tests 1-5)."""

    def setUp(self):
        super().setUp()
        request = self.conn.execute("SELECT * FROM requests WHERE ref = ?", (ACCESS_REF,)).fetchone()
        receipts.store(
            self.conn,
            "outbound_eml",
            b"From: person@example.org\r\nTo: dpo@pt-people.example\r\n"
            b"Subject: Access request [BR-ABCDEFGH-01]\r\n\r\nPlease give me access.\r\n",
            {"request_ref": ACCESS_REF},
            ref_table="requests", ref_id=request["id"], ext="eml")

    # -- helpers ----------------------------------------------------------------
    def _step(self, day):
        os.environ["BR_TODAY"] = day
        return followup.step(self._ctx())

    def _window(self, reminder, start, due):
        return wp13.TestTime._window(self, reminder, start, due)

    def _sent_reminder(self, parent_ref, receipt, due):
        return wp13.TestTime._sent_reminder(self, parent_ref, receipt, due)

    def _escalate(self, ctx=None):
        """Drive the case to ``escalation_ready`` by silence (the WP13 route); the hook runs in the step."""
        self.conn.execute("UPDATE deadlines SET status = 'missed'")
        self._sent_reminder(ACCESS_REF, "2027-04-08", "2027-04-22")
        os.environ["BR_TODAY"] = "2027-04-23"
        result = followup.step(ctx or self._ctx())
        self.assertEqual(self._case_now()["stage"], "escalation_ready")
        return result

    def _pack(self):
        return self.home / "complaints" / PACK_NAME

    def _run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        self.addCleanup(cli._close_logging)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return cli.main(list(argv))

    # -- test 1 -----------------------------------------------------------------
    def test_01_silence_gives_a_pack_with_the_six_kinds_of_content(self):
        result = self._escalate()
        self.assertEqual(result["hooks"]["brokerrights.complaints"]["built"], 1)
        pack = self._pack()
        for name in ("complaint.txt", "timeline.csv", "receipts_verify.txt", "README.txt", "index.json"):
            self.assertTrue((pack / name).is_file(), name)
        emls = list((pack / "eml").glob("*.eml"))
        self.assertEqual(len(emls), 1)
        self.assertIn(b"Please give me access.", emls[0].read_bytes())

        index = json.loads((pack / "index.json").read_text(encoding="utf-8"))
        listed = {item["path"]: item["sha256"] for item in index["files"]}
        on_disk = {p.relative_to(pack).as_posix() for p in pack.rglob("*") if p.is_file()} - {"index.json"}
        self.assertEqual(set(listed), on_disk)
        self.assertIn("eml/chain_excerpt.json", listed)
        for path, digest in listed.items():
            self.assertEqual(hashlib.sha256((pack / path).read_bytes()).hexdigest(), digest, path)

        row = self.conn.execute("SELECT * FROM complaints").fetchone()
        self.assertEqual((row["authority_code"], row["reason"], row["status"]),
                         ("PT", "silence_access", "ready"))
        self.assertEqual(row["pack_sha256"], hashlib.sha256((pack / "index.json").read_bytes()).hexdigest())
        self.assertEqual(row["pack_dir"], f"complaints/{PACK_NAME}")
        stored = self.conn.execute("SELECT * FROM receipts WHERE kind = 'complaint_pack'").fetchall()
        self.assertEqual(len(stored), 1)
        self.assertEqual((stored[0]["ref_table"], stored[0]["ref_id"]), ("complaints", str(row["id"])))
        tasks = self._tasks("complaint_filing")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(json.loads(tasks[0]["payload_json"])["complaint_ref"], PACK_NAME)

        text = (pack / "complaint.txt").read_text(encoding="utf-8")
        for needle in ("Pessoa Exemplo", "person@example.org", "PT People", "pt-people.example",
                       "dpo@pt-people.example", ACCESS_REF, "10 April 2027", "5 April 2027",
                       "Comissão Nacional de Proteção de Dados"):
            self.assertIn(needle, text)
        self.assertNotIn("$", text)
        timeline = (pack / "timeline.csv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(timeline[0], "date,direction,kind,ref,class,detail")
        self.assertTrue(any(line.startswith("2027-04-10,out,access,BR-ABCDEFGH-01") for line in timeline))
        self.assertTrue(any(",deadline," in line for line in timeline))
        verify = (pack / "receipts_verify.txt").read_text(encoding="utf-8")
        self.assertIn("ok: True", verify)
        self.assertIn("chain excerpt:", verify)
        readme = (pack / "README.txt").read_text(encoding="utf-8")
        self.assertIn("check the identifier mailboxes for broker replies before filing", readme)
        self.assertIn("the program did not file this complaint", readme)
        self.assertIn("https://www.cnpd.pt/cidadaos/participacoes/", readme)
        self.assertIn("Av. D. Carlos I, 134", readme)
        self.assertIn("attach the .eml files", readme)
        self.assertIn("is in English", readme)  # the Portuguese text is not approved yet (B14)

    # -- test 2 -----------------------------------------------------------------
    def test_02_english_text_quotes_l16_and_states_no_conclusion(self):
        self._escalate()
        text = (self._pack() / "complaint.txt").read_text(encoding="utf-8")
        self.assertIn(legal.quote("L16"), text)
        self.assertIn("I ask the authority to examine these facts.", text)
        for word in ("violated", "breached the gdpr", "illegal", "unlawful"):
            self.assertNotIn(word, text.lower())
        for lang in ("en", "pt"):
            template = drafting._template_path(lang, "complaint").read_text(encoding="utf-8")
            for word in ("violated", "breached the gdpr", "illegal", "unlawful", "ilegal", "violou"):
                self.assertNotIn(word, template.lower())

    def test_02b_portuguese_text_when_approved_cites_without_quoting(self):
        self.conn.execute(
            "INSERT INTO sample_reviews (approved_at, templates_sha256, approved_langs_json, samples_json) "
            "VALUES ('2027-04-01T00:00:00Z', ?, '[\"pt\"]', '[]')", (drafting.templates_sha256(),))
        self._escalate()
        text = (self._pack() / "complaint.txt").read_text(encoding="utf-8")
        self.assertIn("artigo 77.º, n.º 1, do RGPD", text)
        self.assertIn("5 de abril de 2027", text)
        self.assertNotIn("Without prejudice", text)
        self.assertNotIn("is in English", (self._pack() / "README.txt").read_text(encoding="utf-8"))

    # -- test 3 -----------------------------------------------------------------
    def test_03_subject_in_spain_gets_a_task_and_no_pack(self):
        self.conn.execute("UPDATE subjects SET country = 'ES'")
        ctx = self._ctx()
        self._escalate(ctx)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM complaints").fetchone()[0], 0)
        self.assertFalse(self._pack().exists())
        tasks = self._tasks("complaint_filing")
        self.assertEqual(len(tasks), 1)
        note = json.loads(tasks[0]["payload_json"])["note"]
        self.assertIn("no verified authority entry for ES", note)
        self.assertIn("add one to data/authorities.json from the authority's own site", note)
        self.assertTrue(any(w.startswith("H007") and "ES" in w for w in ctx.warnings))
        # A task the human closed is not opened again by the next run.
        self.conn.execute("UPDATE human_tasks SET status = 'dismissed'")
        self._step("2027-04-24")
        self.assertEqual(len(self._tasks("complaint_filing")), 0)

    # -- test 4 -----------------------------------------------------------------
    def test_04_mark_filed_is_human_only(self):
        self._escalate()
        os.environ["BR_AGENT"] = "1"
        self.addCleanup(os.environ.pop, "BR_AGENT", None)
        code = self._run_cli("complaint", "mark-filed", PACK_NAME, "--authority-ref", "CNPD-1")
        self.assertEqual(code, 30)
        self.assertEqual(self.conn.execute("SELECT status FROM complaints").fetchone()[0], "ready")
        self.assertEqual(self._case_now()["stage"], "escalation_ready")

    def test_04b_mark_filed_by_a_human_records_the_filing(self):
        self._escalate()
        with helpers.human_gate_passes():
            code = self._run_cli("complaint", "mark-filed", PACK_NAME, "--authority-ref", "CNPD-1")
            self.assertEqual(code, 0)
            # A second filing of the same pack is refused.
            self.assertEqual(self._run_cli("complaint", "mark-filed", PACK_NAME, "--authority-ref", "X"), 2)
        row = self.conn.execute("SELECT * FROM complaints").fetchone()
        self.assertEqual((row["status"], row["authority_ref"]), ("filed_by_human", "CNPD-1"))
        self.assertIsNotNone(row["filed_at"])
        self.assertEqual(self._case_now()["stage"], "complaint_filed")
        self.assertEqual(len(self._tasks("complaint_filing")), 0)
        self.assertEqual(len(self._tasks("complaint_filing", "done")), 1)
        decision = self.conn.execute(
            "SELECT meta_json FROM receipts WHERE kind = 'human_decision' ORDER BY seq DESC").fetchone()[0]
        self.assertIn("complaint_mark_filed", decision)
        self.assertEqual(self._run_cli("complaint", "list", "--json"), 0)
        self.assertEqual(self._run_cli("complaint", "show", PACK_NAME), 0)
        self.assertEqual(self._run_cli("complaint", "show", "BR-NOPE-silence_access"), 2)

    def test_04c_mark_filed_works_on_a_case_a_reply_already_closed(self):
        self._escalate()
        followup.close_case(self.conn, self._case_now(), stage="closed_no_data", reason="reply: no_data")
        self.assertEqual(self._case_now()["stage"], "closed_no_data")
        with helpers.human_gate_passes():
            code = self._run_cli("complaint", "mark-filed", PACK_NAME, "--authority-ref", "CNPD-2")
        self.assertEqual(code, 0)
        self.assertEqual(self.conn.execute("SELECT status FROM complaints").fetchone()[0], "filed_by_human")
        self.assertEqual(self._case_now()["stage"], "complaint_filed")
        self.assertEqual(len(self._tasks("complaint_filing", "done")), 1)
        decision = self.conn.execute(
            "SELECT meta_json FROM receipts WHERE kind = 'human_decision' ORDER BY seq DESC").fetchone()[0]
        self.assertIn("complaint_mark_filed", decision)

    def test_04d_no_engine_path_can_move_a_closed_case_to_complaint_filed(self):
        self._escalate()
        followup.close_case(self.conn, self._case_now(), stage="closed_no_data", reason="reply: no_data")
        # The engine form (no human_filed) never moves a closed case.
        self.assertEqual(followup.close_case(self.conn, self._case_now(), stage="complaint_filed", reason=None), 0)
        self.assertFalse(followup._set_case(self.conn, self._case_now(), stage="complaint_filed"))
        # The human allowance is narrow: no other stage passes, even with the flag.
        self.assertFalse(followup._set_case(self.conn, self._case_now(), stage="escalation_ready",
                                            human_filed=True))
        self.assertEqual(self._case_now()["stage"], "closed_no_data")

    # -- test 5 -----------------------------------------------------------------
    def test_05_a_second_step_builds_no_second_pack(self):
        self._escalate()
        before = (self._pack() / "index.json").read_bytes()
        result = self._step("2027-04-24")
        self.assertEqual(result["hooks"]["brokerrights.complaints"]["built"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM complaints").fetchone()[0], 1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM receipts WHERE kind = 'complaint_pack'").fetchone()[0], 1)
        self.assertEqual(len(self._tasks("complaint_filing")), 1)
        self.assertEqual((self._pack() / "index.json").read_bytes(), before)
        self.assertEqual(len(list((self.home / "complaints").iterdir())), 1)

    # -- FIX87 ------------------------------------------------------------------
    def test_fix87_a_note_never_overwrites_the_reason_or_builds_a_second_pack(self):
        self._escalate()
        self._msg("acknowledged", day="2027-04-24")
        followup.handle_messages(self._ctx())
        self.assertEqual(self._case_now()["stage_reason"], "silence_access")
        self.assertTrue(followup._set_case(self.conn, self._case_now(), reason="a note"))
        self.assertEqual(self._case_now()["stage_reason"], "silence_access")
        self._step("2027-04-25")
        rows = self.conn.execute("SELECT reason FROM complaints").fetchall()
        self.assertEqual([r["reason"] for r in rows], ["silence_access"])
        self.assertEqual(len(list((self.home / "complaints").iterdir())), 1)

    def test_fix87_an_accepted_extension_withdraws_the_silence_pack(self):
        self._escalate()
        self.assertEqual(self.conn.execute("SELECT status FROM complaints").fetchone()[0], "ready")
        self._msg("extension", day="2027-04-01")
        followup.handle_messages(self._ctx())
        self.assertEqual(self.conn.execute("SELECT status FROM complaints").fetchone()[0], "closed")
        self.assertEqual(self._case_now()["stage"], "access_sent")
        self.assertEqual(len(self._tasks("complaint_filing")), 0)
        self._step("2027-04-26")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM complaints").fetchone()[0], 1)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM complaints WHERE status = 'ready'").fetchone()[0], 0)

    def _withdrawn(self):
        self._escalate()
        self._msg("extension", day="2027-04-01")
        followup.handle_messages(self._ctx())
        self.assertEqual(self.conn.execute("SELECT status FROM complaints").fetchone()[0], "closed")

    def test_fix98_a_withdrawn_pack_does_not_block_the_pack_of_a_new_silence(self):
        self._withdrawn()
        self.assertEqual(len(self._tasks("complaint_filing")), 0)
        self._step("2027-06-10")  # the extended date passed in silence
        case = self._case_now()
        self.assertEqual((case["stage"], case["stage_reason"]), ("escalation_ready", "silence_access"))
        rows = self.conn.execute("SELECT status FROM complaints ORDER BY id").fetchall()
        self.assertEqual([r["status"] for r in rows], ["withdrawn", "ready"])  # FIX115: own row each
        self.assertEqual(len(self._tasks("complaint_filing")), 1)
        self.assertTrue((self._pack() / "complaint.txt").is_file())

    def test_fix105_m2_a_rebuilt_pack_keeps_the_withdrawn_pack(self):
        self._withdrawn()
        first = self._pack()
        marker = first / "complaint.txt"
        old = marker.read_bytes()
        self._step("2027-06-10")  # the extended date passed in silence: the pack is rebuilt
        kept = first.with_name(first.name + "-withdrawn-1")
        self.assertTrue(kept.is_dir(), kept)
        self.assertEqual((kept / "complaint.txt").read_bytes(), old)
        self.assertNotEqual(marker.read_bytes(), old)
        self.assertEqual(self.conn.execute(
            "SELECT pack_dir FROM complaints WHERE status = 'ready'").fetchone()[0],
            f"complaints/{first.name}")

    def test_fix98_mark_filed_works_on_a_pack_an_extension_withdrew(self):
        self._withdrawn()
        with helpers.human_gate_passes():
            code = self._run_cli("complaint", "mark-filed", PACK_NAME, "--authority-ref", "CNPD-3")
        self.assertEqual(code, 0)
        row = self.conn.execute("SELECT * FROM complaints").fetchone()
        self.assertEqual((row["status"], row["authority_ref"]), ("filed_by_human", "CNPD-3"))
        self.assertEqual(self._case_now()["stage"], "complaint_filed")

    def test_fix110_r16_3_the_kept_withdrawn_pack_can_be_marked_filed(self):
        self._withdrawn()
        first = self._pack()
        self._step("2027-06-10")  # rebuilt: the old folder is kept as -withdrawn-1
        kept = first.name + "-withdrawn-1"
        with helpers.human_gate_passes():
            code = self._run_cli("complaint", "mark-filed", kept, "--authority-ref", "CNPD-7")
        self.assertEqual(code, 0)
        rows = {r["pack_dir"]: r for r in self.conn.execute("SELECT * FROM complaints")}
        filed = rows[f"complaints/{kept}"]
        self.assertEqual((filed["status"], filed["authority_ref"]), ("withdrawn", "CNPD-7"))
        self.assertIsNotNone(filed["filed_at"])
        self.assertEqual(self._case_now()["stage"], "complaint_filed")
        self.assertEqual(len(self._tasks("complaint_filing")), 0)

    def test_fix115_the_withdrawn_pack_has_its_own_row_and_the_new_pack_is_untouched(self):
        self._withdrawn()
        first = self._pack()
        old_sha = self.conn.execute("SELECT pack_sha256 FROM complaints").fetchone()[0]
        self._step("2027-06-10")
        kept = first.name + "-withdrawn-1"
        rows = {r["pack_dir"]: r for r in self.conn.execute("SELECT * FROM complaints")}
        self.assertEqual(set(rows), {f"complaints/{first.name}", f"complaints/{kept}"})
        self.assertEqual(rows[f"complaints/{kept}"]["status"], "withdrawn")
        self.assertEqual(rows[f"complaints/{kept}"]["pack_sha256"], old_sha)
        self.assertEqual(rows[f"complaints/{first.name}"]["status"], "ready")
        self.assertNotEqual(rows[f"complaints/{first.name}"]["pack_sha256"], old_sha)
        self.assertEqual(self._run_cli("complaint", "show", kept), 0)
        with helpers.human_gate_passes():
            self.assertEqual(self._run_cli("complaint", "mark-filed", kept, "--authority-ref", "CNPD-7"), 0)
        new = self.conn.execute("SELECT * FROM complaints WHERE pack_dir = ?",
                                (f"complaints/{first.name}",)).fetchone()
        self.assertIsNone(new["authority_ref"])
        self.assertIsNone(new["filed_at"])
        self.assertEqual(self.conn.execute("SELECT authority_ref FROM complaints WHERE pack_dir = ?",
                                           (f"complaints/{kept}",)).fetchone()[0], "CNPD-7")

    def test_fix115_list_reports_each_pack_by_its_own_name_and_status(self):
        self._withdrawn()
        first = self._pack()
        self._step("2027-06-10")
        kept = first.name + "-withdrawn-1"
        by_ref = {complaints._summary(r)["ref"]: complaints._summary(r)
                  for r in self.conn.execute(complaints._SELECT)}
        self.assertEqual(by_ref[kept]["status"], "withdrawn")
        self.assertEqual(by_ref[first.name]["status"], "ready")

    def _legacy_home(self):
        """A home as v0.3.1 left it: the kept folder is on disk, its row never existed (R18-F)."""
        self._withdrawn()
        first = self._pack()
        old_sha = self.conn.execute("SELECT pack_sha256 FROM complaints").fetchone()[0]
        self._step("2027-06-10")
        kept = first.name + "-withdrawn-1"
        live_sha = self.conn.execute("SELECT pack_sha256 FROM complaints WHERE pack_dir = ?",
                                     (f"complaints/{first.name}",)).fetchone()[0]
        self.conn.execute("DELETE FROM complaints WHERE pack_dir = ?", (f"complaints/{kept}",))
        self.conn.commit()
        self.assertNotEqual(old_sha, live_sha)
        return first.name, kept, old_sha, live_sha

    def test_r18_f_a_kept_folder_without_a_row_gets_its_own_withdrawn_row_with_its_own_sha(self):
        live, kept, old_sha, live_sha = self._legacy_home()
        with self.assertRaises(UsageError):  # no fallback to the live pack's row any more
            complaints._find(self.conn, kept)
        complaints._adopt_kept_packs(self.conn)
        try:
            row = complaints._find(self.conn, kept)
        except UsageError as exc:  # a failure of the check, not an error of the test
            self.fail(f"the kept folder got no row: {exc}")
        self.assertEqual((row["status"], row["pack_sha256"], row["pack_dir"]),
                         ("withdrawn", old_sha, f"complaints/{kept}"))
        self.assertEqual(hashlib.sha256((self.home / "complaints" / kept / "index.json").read_bytes()).hexdigest(),
                         old_sha)
        live_row = complaints._find(self.conn, live)
        self.assertEqual((live_row["status"], live_row["pack_sha256"]), ("ready", live_sha))
        self.assertEqual((row["case_id"], row["reason"], row["authority_code"]),
                         (live_row["case_id"], live_row["reason"], live_row["authority_code"]))
        complaints._adopt_kept_packs(self.conn)  # a second pass adds nothing
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM complaints").fetchone()[0], 2)

    def test_r18_f_show_list_and_mark_filed_of_a_legacy_kept_pack_never_touch_the_live_pack(self):
        live, kept, old_sha, live_sha = self._legacy_home()
        try:
            shown = complaints.cmd_show(types.SimpleNamespace(ref=kept, json=True))  # first use adopts the folder
        except UsageError as exc:
            self.fail(f"the kept folder got no row: {exc}")
        self.assertEqual((shown["ref"], shown["status"], shown["pack_dir"], shown["pack_sha256"]),
                         (kept, "withdrawn", f"complaints/{kept}", old_sha))
        listed = complaints.cmd_list(types.SimpleNamespace(json=True))["complaints"]
        self.assertEqual({(c["ref"], c["status"]) for c in listed}, {(kept, "withdrawn"), (live, "ready")})
        with helpers.human_gate_passes():
            self.assertEqual(self._run_cli("complaint", "mark-filed", kept, "--authority-ref", "CNPD-7"), 0)
        rows = {r["pack_dir"]: r for r in self.conn.execute("SELECT * FROM complaints")}
        self.assertEqual((rows[f"complaints/{kept}"]["status"], rows[f"complaints/{kept}"]["authority_ref"]),
                         ("withdrawn", "CNPD-7"))
        self.assertEqual((rows[f"complaints/{live}"]["status"], rows[f"complaints/{live}"]["filed_at"]),
                         ("ready", None))
        with helpers.human_gate_passes():  # the live pack can still be recorded: no exit 2
            self.assertEqual(self._run_cli("complaint", "mark-filed", live, "--authority-ref", "CNPD-8"), 0)

    def test_r18_f_a_folder_without_an_index_or_a_base_row_gets_no_row(self):
        live, kept, _old, _live = self._legacy_home()
        (self.home / "complaints" / "BR-NOBASE-silence_access-withdrawn-1").mkdir()
        (self.home / "complaints" / kept / "index.json").unlink()
        complaints._adopt_kept_packs(self.conn)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM complaints").fetchone()[0], 1)

    def test_d10_a_withdrawn_row_does_not_block_the_pack_of_a_later_silence(self):
        self._withdrawn()
        self._step("2027-06-10")  # a kept row (withdrawn) and the live row (ready)
        self.conn.execute("UPDATE complaints SET status = 'closed' WHERE status = 'ready'")  # withdrawn again
        self.conn.commit()
        self.assertEqual(self._case_now()["stage"], "escalation_ready")
        result = complaints.build_ready(self._ctx())
        self.assertEqual(result["built"], 1)
        self.assertEqual(sorted(r["status"] for r in self.conn.execute("SELECT status FROM complaints")),
                         ["ready", "withdrawn", "withdrawn"])
        self.assertTrue((self.home / "complaints" / f"{PACK_NAME}-withdrawn-2").is_dir())

    def test_d11_a_pack_already_recorded_as_filed_is_refused_a_second_time(self):
        self._withdrawn()
        first = self._pack()
        self._step("2027-06-10")
        kept = first.name + "-withdrawn-1"
        with helpers.human_gate_passes():
            self.assertEqual(self._run_cli("complaint", "mark-filed", kept, "--authority-ref", "CNPD-7"), 0)
            self.assertEqual(self._run_cli("complaint", "mark-filed", kept, "--authority-ref", "CNPD-9"), 2)
        row = self.conn.execute("SELECT authority_ref FROM complaints WHERE pack_dir = ?",
                                (f"complaints/{kept}",)).fetchone()
        self.assertEqual(row[0], "CNPD-7")

    def test_fix110_r16_3_show_names_the_kept_withdrawn_pack_and_a_stranger_name_is_refused(self):
        self._withdrawn()
        first = self._pack()
        self._step("2027-06-10")
        kept = first.name + "-withdrawn-1"
        self.assertEqual(self._run_cli("complaint", "show", kept), 0)
        self.assertRaises(UsageError, complaints._find, self.conn, first.name + "-withdrawn-9")
        self.assertRaises(UsageError, complaints._find, self.conn, "nothing-withdrawn-1")

    def _clock_west_of_utc(self):
        old = clock.LOCAL_TZ
        clock.LOCAL_TZ = _dt.timezone(_dt.timedelta(hours=-10))
        self.addCleanup(setattr, clock, "LOCAL_TZ", old)

    def test_fix100_plain_dates_are_not_converted_through_utc_midnight(self):
        self._clock_west_of_utc()
        for module in (routine, mailer):
            self.assertEqual(module._local_date("2027-04-05"), _dt.date(2027, 4, 5), module.__name__)
            # a real UTC timestamp still moves to the local day
            self.assertEqual(module._local_date("2027-04-05T03:00:00Z"), _dt.date(2027, 4, 4), module.__name__)
        self.assertEqual(clock.receipt_date_from_smtp(
            _dt.datetime(2027, 4, 5, 3, 0, tzinfo=_dt.timezone.utc)), _dt.date(2027, 4, 4))

    def test_fix100_complaint_text_keeps_the_stored_due_date_west_of_utc(self):
        self._clock_west_of_utc()
        self._escalate()
        text = (self._pack() / "complaint.txt").read_text(encoding="utf-8")
        self.assertIn("5 April 2027", text)
        self.assertNotIn("4 April 2027", text)


if __name__ == "__main__":
    unittest.main()
