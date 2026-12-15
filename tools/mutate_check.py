#!/usr/bin/env python3
"""Mutation check for the model test (FIX88): break the product on purpose, see the tests catch it.

Each mutation is one exact text replacement in one product module.  It is applied to a TEMPORARY COPY
of the repository (the real files are never touched), and the tests named for it in ``KILLERS`` are
run there with ``python -m unittest``.  A mutation is:

* ``killed``    the tests failed on an ASSERTION (a ``FAIL:`` line: the product behaved differently);
* ``errored``   the tests only raised an exception (``ERROR:``), which proves nothing about the
                behaviour, so it does not count as killed;
* ``survived``  the tests passed on the broken product.

``python tools/mutate_check.py`` exits 0 when every mutation is killed and 1 otherwise;
``--list`` prints the mutations; ``--only M1 M3`` runs some; ``--tests ID ...`` replaces the killer
tests (for trying a new test against a mutation).  Standard library only; no network.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = "brokerrights"

#: name -> (module under brokerrights/, exact old text, new text, what breaks)
MUTATIONS = {
    "M1": ("followup.py",
           "    if stage is not None and not drafting.case_is_open(current):\n"
           "        if not ((human_filed and stage == \"complaint_filed\")\n"
           "                or (human_closed and stage == \"closed_by_human\"\n"
           "                    and current[\"stage\"] == \"complaint_filed\")):\n"
           "            return False\n",
           "",
           "stage guard: a closed case moves again"),
    "M2": ("followup.py",
           "    due = _date(last[\"due_date\"])\n"
           "    if due is None or today <= due + _dt.timedelta(days=_REMINDER_GRACE_DAYS):",
           "    due = _date(last[\"due_date\"])\n    if due is None:",
           "send gate date check: the grace after the current date is not required"),
    "M2b": ("mailer.py",
            "            gate = silence_gate(conn, request)\n",
            "            gate = None\n",
            "the send gate is not called at all"),
    "M3": ("followup.py",
           "\"ORDER BY sent_at DESC, id DESC LIMIT 1\"",
           "\"ORDER BY sent_at ASC, id ASC LIMIT 1\"",
           "per-request attribution: an unlinked reply answers the first request, not the one current when it came"),
    "M3b": ("followup.py",
            "    if row[\"request_id\"] is not None and row[\"match_method\"] == \"in_reply_to\":",
            "    if False:",
            "per-request attribution: a linked reply is attributed by date window only"),
    "M4": ("followup.py",
           "    _cancel_reminders(m.conn, m.case, m.request, extended_due)\n",
           "    pass\n",
           "extension cancel: an accepted extension cancels no reminder and no window"),
    "M5": ("followup.py",
           "    conn.execute(\n"
           "        \"UPDATE deadlines SET due_date = ?, updated_at = ? WHERE status = 'open' \"\n"
           "        \"AND kind = 'reminder_window' AND request_id IN (SELECT id FROM requests \"\n"
           "        \"WHERE case_id = ? AND kind = 'reminder' AND parent_ref = ? AND state = 'sent')\",\n"
           "        ((extended_due + _dt.timedelta(days=_REMINDER_GRACE_DAYS)).isoformat(), now,\n"
           "         int(case[\"id\"]), parent))\n",
           "",
           "FIX80 re-date: a reminder already sent keeps its old window after a late extension notice"),
    "M6": ("followup.py",
           "        if detail.get(\"request_ref\") == parent_ref and not detail.get(\"data_driven\"):\n"
           "            detail[\"data_driven\"] = True\n",
           "        if detail.get(\"request_ref\") == parent_ref and not detail.get(\"data_driven\"):\n"
           "            detail[\"data_driven\"] = False\n",
           "FIX82 re-tag: a silence erasure letter justified by a data reply stays a silence letter"),
    "M7": ("followup.py",
           "        if not ((human_filed and stage == \"complaint_filed\")\n",
           "        if not ((False and stage == \"complaint_filed\")\n",
           "FIX84 allowance: the person cannot record a filed complaint on a closed case"),
    "M8": ("followup.py",
           "    root = None if m.request is None else _chain_root(m.conn, m.request)\n"
           "    if root is not None and root[\"kind\"] == \"access\":",
           "    root = m.request\n"
           "    if root is not None and root[\"kind\"] == \"access\":",
           "FIX86 chain root: a data reply to a reminder is not read as the answer to the access request"),
    "M9": ("mailer.py",
           "            if tries is not None and int(tries[\"attempts\"]) >= MAX_TEMPFAIL_ATTEMPTS:\n",
           "            if False:\n",
           "FIX89: a letter that failed its last allowed attempt opens no task and the case goes silent"),
    # FIX97: the mutants of the second review (N1 to N8; C6 to C8 are M6 to M8 above, M2 to M3b are the same
    # texts as the review's) and one per round-14 fix (R14*; named so that none shares a name with the above)
    "N1": ("followup.py",
           "            _erasure_not_silence_driven(conn, case, parent_ref)\n"
           "            decision = \"release_erasure\"",
           "            decision = \"release_erasure\"",
           "FIX82: release-erasure no longer exempts the released letter from the silence gate"),
    "N3": ("followup.py",
           "    return _request_by_date(conn, int(case_id), row[\"received_at\"])\n",
           "    return conn.execute(\"SELECT * FROM requests WHERE case_id = ? \"\n"
           "                        \"ORDER BY (state = 'sent') DESC, id DESC LIMIT 1\", (int(case_id),)).fetchone()\n",
           "FIX81: an unlinked reply is attributed to the newest request again, not by date"),
    "N4": ("followup.py",
           "        reason = None  # a note never overwrites the escalation reason, so it never makes a pack (FIX87)\n",
           "        pass\n",
           "FIX87: a note may overwrite the escalation reason (and so make a second pack)"),
    "N5": ("followup.py",
           "    _supersede_silence(m.conn, m.case, m.request, extended_due)\n",
           "",
           "FIX87/FIX98: an extension accepted after a silence escalation no longer withdraws it"),
    "N6": ("mailer.py",
           "             and not detail.get(\"data_driven\"))(json.loads(row[\"detail_json\"] or \"{}\"))\n",
           "             )(json.loads(row[\"detail_json\"] or \"{}\"))\n",
           "FIX82 (gate side): the gate ignores data_driven, a data-justified erasure is gated as silence"),
    "N8": ("followup.py",
           "        if str(previous).startswith(\"closed\"):\n",
           "        if False:\n",
           "FIX85: cases close accepted on a closed_* case too"),
    "R14B1": ("followup.py",
              "    return str((_chain_root(conn, request) or request)[\"ref\"])\n",
              "    return str(request[\"ref\"])\n",
              "FIX92 (B1): the erasure is keyed on the letter's own ref, not on the chain root"),
    "R14M3": ("followup.py",
              "            if states and states <= {\"planned\", \"drafted\"} and stage != \"erasure_sent\":\n",
              "            if stage != \"erasure_sent\":\n",
              "FIX93 (M3): the stage says erasure_queued whether or not an erasure letter exists"),
    "R14M2": ("followup.py",
              "                \"WHERE request_id = ? AND kind = 'reminder_window' AND status = 'missed'\",\n"
              "                (due, now, int(reminder[\"id\"])))\n",
              "                \"WHERE request_id = ? AND kind = 'reminder_window' AND status = 'nothing'\",\n"
              "                (due, now, int(reminder[\"id\"])))\n",
              "FIX98 (M2): a late-reviewed extension does not re-open the sent reminder's window"),
    "R14M4": ("complaints.py",
              "        if row[\"status\"] not in (\"ready\", \"closed\"):",
              "        if row[\"status\"] != \"ready\":",
              "FIX98 (M4): mark-filed refuses a pack the product closed after the person filed it"),
    "R14m6": ("followup.py",
              "            if states and states <= {\"planned\", \"drafted\"} and stage != \"erasure_sent\":\n",
              "            if states:\n",
              "FIX93 (m6): a data reply moves a case that is already erasure_sent back to erasure_queued"),
    "R14I4": ("followup.py",
              "        _withdraw_access_silence_pack(m.conn, m.case, root, m.row[\"received_at\"])\n",
              "        pass\n",
              "FIX97: a reply in time, reviewed after the silence escalated, leaves that silence's pack ready"),
    "R14I19": ("followup.py",
               "                         \"AND due_date < ?\",\n"
               "                         (util.utcnow_iso(), int(case[\"id\"]), util.today_local().isoformat()))\n",
               "                         \"AND due_date < ? AND ? = 'complaint_filed'\",\n"
               "                         (util.utcnow_iso(), int(case[\"id\"]), util.today_local().isoformat(),\n"
               "                          previous))\n",
               "FIX97 (I19): only a filed case records its passed dates missed; any other closed case cancels them"),
    # FIX106: one per fix of round 15 (FIX103 to FIX105); each is killed by the units and, where the model can
    # express it, by the model's fixed sequences of ``ROUND15_FINDINGS``
    "R15A": ("followup.py",
             "            deadline[\"kind\"] not in _RESPONSE_KINDS and deadline[\"kind\"] != \"reminder_window\"):\n"
             "        return None\n",
             "            deadline[\"kind\"] not in _RESPONSE_KINDS):\n"
             "        return None\n",
             "FIX103 (R15-A): a reminder window is read by its status only, not by the reply attribution"),
    "R15A2": ("followup.py",
              "    if not any(deadline_outcome(conn, d)[0] == \"met\" for d in dates):\n",
              "    if not any(deadline_outcome(conn, d)[0] == \"met\" for d in dates[:1]):\n",
              "FIX103 (R15-A): the pack withdrawal compares the reply with the response date only, not the reminder window"),
    "R15m3": ("followup.py",
              "        if row[\"kind\"] != \"extended_response\":\n"
              "            continue\n",
              "        if row[\"kind\"] != \"extended_response\" or row[\"request_id\"] != deadline[\"request_id\"]:\n"
              "            continue\n",
              "FIX103 (m3): an extension notice of the chain root does not stop the readdress letter's own reminder"),
    "R15B": ("followup.py",
             "            \"AND state = 'cancelled' AND (state_reason LIKE 'released draft changed%' \"\n"
             "            \"OR state_reason LIKE 'send gate:%') ORDER BY id DESC\",\n",
             "            \"AND state = 'cancelled' AND (state_reason LIKE 'released draft changed%') \"\n"
             "            \"ORDER BY id DESC\",\n",
             "FIX104 (R15-B): release-erasure does not revive a send-gate-cancelled erasure row, so nothing is queued"),
    "R15m1": ("followup.py",
              "\"SELECT * FROM requests WHERE case_id = ? AND sent_at IS NOT NULL AND sent_at < ? \"\n",
              "\"SELECT * FROM requests WHERE case_id = ? AND sent_at IS NOT NULL AND sent_at <= ? \"\n",
              "FIX104 (F3/m1): a reply stamped in the second a letter left answers that letter"),
    "R15m2": ("complaints.py",
              "        pack.rename(pack.with_name(f\"{name}-withdrawn-{n}\"))\n",
              "        pass\n",
              "FIX105 (m2): a rebuilt pack overwrites the files of the withdrawn pack in place"),
    # FIX111: one per fix of round 16 (FIX108 to FIX110), killed by the units and by the model's fixed sequences of
    # ``ROUND16_FINDINGS`` (``Round16Direct``); then one per mutant the round-16 review kept alive in BOTH tiers
    "R16A": ("followup.py",
             "    last = chain_current_response(conn, parent) or rows[-1]\n",
             "    last = rows[-1]\n",
             "FIX108 (R16-1): the gate reads the letter's own response row, not the chain's current response date"),
    "R16B": ("followup.py",
             "        if cancelled or (due is not None and later is not None and later > due):\n",
             "        if cancelled or int(row[\"id\"]) > int(deadline[\"id\"]):\n",
             "FIX108 (16b-1): an extension counts for a readdress letter only when its row was made later"),
    "R16C": ("followup.py",
             "    replied = routine._local_date(m.row[\"received_at\"])\n"
             "    _withdraw_silence_pack_for_reply(m)\n",
             "    replied = routine._local_date(m.row[\"received_at\"])\n",
             "FIX109 (R16-2): a refusal reviewed after the silence escalated leaves the silence pack ready"),
    "R16C2": ("followup.py",
              "    _incident(m.conn, m.case, incident_kind, m.id, detail)\n"
              "    _withdraw_silence_pack_for_reply(m)\n",
              "    _incident(m.conn, m.case, incident_kind, m.id, detail)\n",
              "FIX109 (R16-2): a no_data or erasure_confirmed reply reviewed late leaves the silence pack ready"),
    "R16D": ("complaints.py",
             "    if kept is not None and (paths.home() / \"complaints\" / ref).is_dir():\n",
             "    if False:\n",
             "FIX110 (R16-3): the kept withdrawn pack has no name that show or mark-filed can use"),
    "R16E": ("followup.py",
             "        \"'released draft changed%' OR state_reason LIKE 'send gate:%') ORDER BY id DESC\",\n",
             "        \"'released draft changed%') ORDER BY id DESC\",\n",
             "FIX110 (16b-2): the draft of a gate-cancelled letter carries a new ref, so the release is refused at the send"),
    "SP1": ("mailer.py",
            "    if case is None or not drafting.case_is_open(case):\n        return \"cancelled\", \"the case is closed\"\n",
            "    if case is None:\n        return \"cancelled\", \"the case is closed\"\n",
            "silence_gate no longer cancels a letter of a closed case"),
    "RP8": ("followup.py",
            "    if not mine:\n        return  # the extension belongs to another request than the one whose silence escalated\n",
            "    if not mine:\n        mine = []\n",
            "the replay runs for an extension that belongs to no silence of the chain (it reopens a missed window)"),
    "E2": ("followup.py",
           "    if row[\"request_id\"] is not None and row[\"match_method\"] == \"in_reply_to\":\n",
           "    if row[\"request_id\"] is not None:\n",
           "per-request attribution trusts any stored request_id, not only an In-Reply-To link"),
    "AT6": ("followup.py",
            "    if outcome == \"extended\":  # a later extended row of the chain owns the date this row reads\n",
            "    if False:  # a later extended row of the chain owns the date this row reads\n",
            "silence_verdict: a statutory row read extended no longer makes the letter obsolete"),
    "RB1": ("followup.py",
            "            \"AND NOT (state = 'cancelled' AND (state_reason LIKE 'released draft changed%' \"\n"
            "            \"OR state_reason LIKE 'send gate:%'))\",\n",
            "            \"AND NOT (state = 'cancelled' AND (state_reason LIKE 'released draft changed%'))\",\n",
            "FIX104 (R15-B): a gate-cancelled row counts as a live letter in the release, so a stale draft is not refused"),
}

H = "tests.test_wp27_model_harness.MutationKillers"
#: name -> unittest ids that must FAIL (on an assertion) with the mutation applied.
KILLERS = {name: [f"{H}.test_{name.lower()}"] for name in MUTATIONS}
_F = "tests.test_wp13_followup.TestWindowAttribution"
_R = "tests.test_wp27_model_harness.Round15Findings"
_D = "tests.test_wp27_model_harness.Round15Direct"
_W = "tests.test_wp13_followup.TestWindowAttribution"
_S = "tests.test_wp13_followup.TestSupersedeReplay"
_M = "tests.test_wp27_model_harness.Round16Direct"
_C = "tests.test_wp15_complaints.TestComplaints"
KILLERS.update({
    "R15A": [f"{_F}.test_a_reply_inside_the_window_reviewed_late_leaves_no_ready_pack_and_the_window_met",
             f"{_R}.test_a_late_reviewed_reply_no_longer_leaves_the_reminder_window_missed"],
    "R15A2": [f"{_F}.test_a_reply_before_the_reminder_reviewed_late_leaves_no_ready_pack",
              f"{_R}.test_the_twin_no_longer_fires_for_a_late_reviewed_reply_also_when_the_two_runs_sent_different_letters"],
    "R15m3": [f"{_F}.test_m3_a_readdress_letter_gets_no_reminder_after_a_timely_access_extension",
              f"{_D}.test_m3_a_readdress_letter_gets_no_reminder_after_a_timely_access_extension"],
    "R15B": ["tests.test_wp13_followup.TestSupersedeReplay.test_r15b_a_release_after_a_gate_cancelled_erasure_and_a_mode_switch_queues_the_letter",
             f"{_R}.test_a_release_after_a_gate_cancelled_erasure_and_a_mode_switch_no_longer_queues_nothing"],
    "R15m1": [f"{_D}.test_same_second_unit_a_reply_stamped_when_a_later_letter_left_answers_the_earlier_letter",
              f"{_R}.test_a_reply_stamped_in_the_second_a_later_letter_left_no_longer_answers_nobody"],
    "R15m2": ["tests.test_wp15_complaints.TestComplaints.test_fix105_m2_a_rebuilt_pack_keeps_the_withdrawn_pack"],
    "R16A": [f"{_W}.test_r16_1_an_extension_on_a_readdress_letter_leaves_the_silence_erasure_to_the_gate",
             f"{_M}.test_r16_1_the_gate_reads_the_chains_current_response_date"],
    # units only: the model reads sent letters (I25) and the send gate cancels the early reminder this mutant plans
    "R16B": [f"{_W}.test_16b_1_a_readdress_letter_made_after_an_extension_gets_no_early_reminder"],
    "R16C": [f"{_W}.test_r16_2_a_late_reviewed_reply_of_every_class_in_the_window_leaves_no_silence_pack",
             f"{_M}.test_r16_2_a_late_reviewed_refused_reply_leaves_no_silence_pack"],
    "R16C2": [f"{_W}.test_r16_2_a_late_reviewed_reply_of_every_class_in_the_window_leaves_no_silence_pack",
              f"{_M}.test_r16_2_a_late_reviewed_no_data_and_erasure_confirmed_reply_leave_no_silence_pack"],
    "R16D": [f"{_C}.test_fix110_r16_3_the_kept_withdrawn_pack_can_be_marked_filed",
             f"{_C}.test_fix110_r16_3_show_names_the_kept_withdrawn_pack_and_a_stranger_name_is_refused"],
    "R16E": [f"{_S}.test_fix110_16b2_one_release_sends_the_letter_the_person_read",
             f"{_M}.test_16b_2_one_release_after_a_gate_cancelled_letter_sends_it"],
    "SP1": ["tests.test_wp13_followup.TestEraseDraft.test_fix111_sp1_the_gate_cancels_a_letter_of_a_closed_case_"
            "whatever_the_silence_says"],
    "RP8": [f"{_S}.test_fix111_rp8_an_extension_with_no_silence_of_its_chain_reopens_no_window"],
    "E2": [f"{_W}.test_fix111_e2_a_stored_request_id_is_trusted_only_for_an_in_reply_to_link"],
    "AT6": [f"{_W}.test_at6_a_statutory_row_read_extended_makes_the_letter_obsolete_not_early"],
    "RB1": [f"{_S}.test_fix111_rb1_a_release_refuses_a_stale_draft_while_a_gate_cancelled_letter_waits"],
})

_COPY_SKIP = shutil.ignore_patterns(".git", ".plan", "__pycache__", "*.pyc")


def apply_mutation(root: Path, name: str) -> str:
    """Apply *name* to the copy at *root* (exact text, exactly once); return the module it changed."""
    rel, old, new, _what = MUTATIONS[name]
    path = root / PY / rel
    data = path.read_bytes()
    count = data.count(old.encode("utf-8"))
    if count != 1:
        raise RuntimeError(f"{name}: the old text occurs {count} times in {rel}, not once")
    path.write_bytes(data.replace(old.encode("utf-8"), new.encode("utf-8")))
    return rel


def classify(code: int, output: str) -> str:
    """``killed`` / ``errored`` / ``survived`` from a unittest run."""
    if code == 0:
        return "survived"
    if re.search(r"^FAIL: ", output, re.M):
        return "killed"
    return "errored"


def run_one(name: str, tests=None, source: Path = ROOT, timeout: int = 900) -> dict:
    """Mutate a temporary copy of *source* and run the tests named for *name* there."""
    ids = list(tests or KILLERS[name])
    with tempfile.TemporaryDirectory(prefix=f"mutant-{name}-") as tmp:
        copy = Path(tmp) / "repo"
        shutil.copytree(source, copy, ignore=_COPY_SKIP)
        module = apply_mutation(copy, name)
        env = {k: v for k, v in os.environ.items() if not k.startswith("BR_")}
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        done = subprocess.run([sys.executable, "-m", "unittest", *ids], cwd=copy, env=env, text=True,
                              encoding="utf-8", errors="replace", capture_output=True, timeout=timeout)
        output = done.stdout + done.stderr
    return {"name": name, "module": module, "what": MUTATIONS[name][3], "tests": ids,
            "result": classify(done.returncode, output),
            "tail": "\n".join(output.strip().splitlines()[-12:])}


def run_all(names=None, tests=None, workers: int | None = None, source: Path = ROOT) -> list[dict]:
    names = list(names or MUTATIONS)
    workers = workers or min(len(names), os.cpu_count() or 1)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda n: run_one(n, tests, source), names))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Apply each product mutation to a temp copy and report killed/survived.")
    parser.add_argument("--list", action="store_true", help="print the mutations and exit")
    parser.add_argument("--only", nargs="+", metavar="NAME", help="run only these mutations")
    parser.add_argument("--tests", nargs="+", metavar="ID", help="unittest ids to run instead of the killers")
    args = parser.parse_args(argv)
    if args.list:
        for name, (rel, _old, _new, what) in MUTATIONS.items():
            print(f"{name:4} {rel:12} {what}   killers: {', '.join(KILLERS[name])}")
        return 0
    unknown = [n for n in (args.only or []) if n not in MUTATIONS]
    if unknown:
        print("unknown mutation: " + ", ".join(unknown), file=sys.stderr)
        return 2
    results = run_all(args.only, args.tests)
    for item in results:
        print(f"{item['name']:4} {item['result']:9} {item['module']}: {item['what']}")
        if item["result"] != "killed":
            print("     " + item["tail"].replace("\n", "\n     "))
    bad = [item["name"] for item in results if item["result"] != "killed"]
    print(f"mutations: {len(results) - len(bad)} of {len(results)} killed"
          + (f"; NOT killed: {', '.join(bad)}" if bad else ""))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
