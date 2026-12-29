#!/usr/bin/env python3
"""End-to-end dry run of the whole routine against a fake mail server (WP22c).

Everything happens in a temporary ``BR_HOME`` with test mode on, one fake SMTP
server on ``127.0.0.1`` and replies dropped into ``inbox-drop/``.  The script
plays the scheduler task and the human where the plan needs one: it calls the
library directly and never contacts a real server.  It prints every check with
PASS or FAIL and exits 0 only if every check passed.

Usage::

    python tools/e2e_dryrun.py
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from brokerrights import (  # noqa: E402
    brokers, cli, config, db, drafting, paths, receipts, scheduler, subjects, util,
)
from tests import helpers  # noqa: E402
from tools import leakcheck  # noqa: E402
from tools.fakesmtp import FakeSMTP  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"
REPLIES = FIXTURES / "replies"

#: Environment variables the run must start without (PLAN.md section 6.0 rule 3).
_ENV_KEYS = ("BR_HOME", "BR_AGENT", "BR_SMTP_PASSWORD", "BR_IMAP_PASSWORD",
             "BR_HIBP_API_KEY", "BR_TEST_MODE", "BR_TODAY")

#: Brokers whose letters the plan counts, by the address the letter goes to.
ADDRESS = {
    "pt-people": "dpo@pt-people.example",
    "es-lists": "privacy@es-lists.example",
    "de-adr": "privacy@de-adr.example",
    "uk-search": "privacy@uk-search.example",
}
BROKER_ID = {
    "pt-people": "d-pt-people-example",
    "es-lists": "d-es-lists-example",
    "de-adr": "d-de-adr-example",
    "uk-search": "d-uk-search-example",
    "bounce-broker": "d-bounce-broker-example",
    "fr-mkt": "d-fr-mkt-example",
    "pt-alias": "d-pt-alias-example",
}

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    """Record and print one check."""
    ok = bool(ok)
    RESULTS.append((name, ok, detail))
    line = f"{'PASS' if ok else 'FAIL'}  {name}"
    if not ok and detail:
        line += f"  [{detail}]"
    print(line, flush=True)
    return ok


def run_cli(*argv: str) -> tuple[int, dict]:
    """Run one CLI command in-process; return the exit code and the envelope."""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = cli.main(list(argv))
    lines = [ln for ln in buffer.getvalue().splitlines() if ln.strip()]
    try:
        envelope = json.loads(lines[-1]) if lines else {}
    except ValueError:
        envelope = {}
    return code, envelope


def auto_send(today: str) -> tuple[int, dict]:
    """``auto --send --offline --json`` on *today*, with ``BR_AGENT`` unset."""
    os.environ["BR_TODAY"] = today
    os.environ.pop("BR_AGENT", None)
    os.environ["BR_SCHEDULER_TOKEN_FILE"] = str(scheduler.token_path())
    try:
        return run_cli("auto", "--send", "--offline", "--json")
    finally:
        os.environ.pop("BR_SCHEDULER_TOKEN_FILE", None)


def query(sql: str, *args) -> list:
    conn = db.connect()
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def requests_of(slug: str) -> list[tuple[str, str]]:
    rows = query("SELECT kind, state FROM requests WHERE broker_id = ? ORDER BY id",
                 BROKER_ID[slug])
    return [(row["kind"], row["state"]) for row in rows]


def case_of(slug: str):
    rows = query("SELECT * FROM cases WHERE broker_id = ? ORDER BY id", BROKER_ID[slug])
    return rows[0] if rows else None


def sent_kinds(slug: str) -> list[str]:
    """Kinds of the requests of *slug* that actually left (state ``sent``)."""
    return [kind for kind, state in requests_of(slug) if state == "sent"]


def due_date(slug: str, kind: str) -> str | None:
    rows = query(
        "SELECT d.due_date FROM deadlines d JOIN requests r ON r.id = d.request_id "
        "WHERE r.broker_id = ? AND r.kind = ? AND d.kind = 'statutory_response' "
        "ORDER BY d.id DESC LIMIT 1", BROKER_ID[slug], kind)
    return rows[0][0] if rows else None


def drop_reply(home: Path, slug: str, fixture: str, number: int) -> None:
    """Link a WP10 reply fixture to the first letter sent to *slug* and drop it."""
    rows = query(
        "SELECT m.message_id_hdr, c.ref FROM messages m JOIN requests r ON r.id = m.request_id "
        "JOIN cases c ON c.id = r.case_id WHERE m.direction = 'out' AND m.dry_run = 0 "
        "AND r.broker_id = ? AND r.kind = 'access' ORDER BY m.id LIMIT 1", BROKER_ID[slug])
    if not rows:
        check(f"reply for {slug} can be linked to a sent letter", False, "no sent letter")
        return
    raw = (REPLIES / fixture).read_bytes()
    linked = helpers.link_fixture(raw, rows[0]["message_id_hdr"], rows[0]["ref"])
    (home / "inbox-drop" / f"{number:02d}-{slug}.eml").write_bytes(linked)


def recipients(server: FakeSMTP, start: int = 0) -> list[str]:
    return sorted(addr for msg in server.messages[start:] for addr in msg["rcpt"])


def packs(home: Path) -> list[str]:
    root = home / "complaints"
    return sorted(p.name for p in root.iterdir()) if root.is_dir() else []


def main() -> int:
    saved = {key: os.environ.get(key) for key in _ENV_KEYS}
    for key in _ENV_KEYS:
        os.environ.pop(key, None)
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            home = Path(tmp) / "home"
            os.environ["BR_HOME"] = str(home)
            with FakeSMTP() as server:
                _run(home, server)
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    failed = [name for name, ok, _ in RESULTS if not ok]
    print(f"{len(RESULTS) - len(failed)} of {len(RESULTS)} checks passed", flush=True)
    return 1 if failed else 0


def _setup(home: Path, server: FakeSMTP) -> None:
    # 1-2. init, brokers, subject, config, consent and sample review.
    code, _ = run_cli("init", "--json")
    check("init exits 0", code == 0, str(code))
    helpers.enable_test_mode(home)

    conn = db.connect()
    try:
        db.migrate(conn)
        for table in ("list_health_events", "broker_sources", "broker_contacts", "brokers"):
            conn.execute(f"DELETE FROM {table}")
        brokers.import_seed(conn, path=FIXTURES / "brokers.fixture.jsonl")
        subjects.add(conn, "me", "Pessoa Exemplo", "PT",
                     ["person@example.org", "person2@example.org"])

        # The trusted authserv-id goes into config.toml before consent is
        # recorded, because the consent holds the config hash.
        current = config.DEFAULTS_PATH.read_text(encoding="utf-8")
        import tomllib
        base = tomllib.loads(current)
        mail = dict(base["mail"])
        mail["trusted_authserv_id"] = "mx.example.org"
        routine = dict(base["routine"])
        routine["inbound"] = "maildrop"
        scope = dict(base["scope"])
        scope["international"] = True  # the scenario has a GB broker (uk-search)
        (home / paths.CONFIG_NAME).write_bytes(helpers._render_toml(
            {"mail": mail, "routine": routine, "scope": scope}
        ).encode("utf-8"))

        helpers.make_send_ready(conn, home, server.port, lock=False)
        cfg = config.load_config()
        check("config: plain-localhost, trusted authserv-id, maildrop",
              cfg["mail"]["smtp_security"] == "plain-localhost"
              and cfg["mail"]["trusted_authserv_id"] == "mx.example.org"
              and cfg["routine"]["inbound"] == "maildrop")
        row = conn.execute("SELECT approved_langs_json, templates_sha256 FROM sample_reviews "
                           "ORDER BY id DESC LIMIT 1").fetchone()
        check("sample review covers en and pt at the current templates hash",
              row is not None and row["templates_sha256"] == drafting.templates_sha256()
              and json.loads(row["approved_langs_json"]) == ["en", "pt"])
    finally:
        conn.close()
    os.environ["BR_SMTP_PASSWORD"] = helpers.TEST_SMTP_PASSWORD
    # The scheduler task proves itself with the token file that scheduler-setup writes.
    conn = db.connect()
    try:
        scheduler.install_token(conn, "e2e-scheduler-token")
    finally:
        conn.close()


def _run(home: Path, server: FakeSMTP) -> None:
    _setup(home, server)

    # 3. Friday 2027-03-05: first letters.
    os.environ["BR_TODAY"] = "2027-03-05"
    os.environ["BR_AGENT"] = "1"
    code, _ = run_cli("auto", "--send", "--offline", "--json")
    check("auto --send under BR_AGENT=1 exits 30", code == 30, str(code))
    check("auto --send under BR_AGENT=1 sends nothing", server.messages == [],
          str(len(server.messages)))

    code, env = auto_send("2027-03-05")
    check("day 1: exit 10", code == 10, str(code))
    check("day 1: 4 messages at the fake server", len(server.messages) == 4,
          str(len(server.messages)))
    check("day 1: to pt-people, es-lists, de-adr, uk-search",
          recipients(server) == sorted(ADDRESS.values()), str(recipients(server)))
    check("day 1: bounce-broker bounced",
          requests_of("bounce-broker") == [("access", "bounced")],
          str(requests_of("bounce-broker")))
    tasks = query("SELECT payload_json FROM human_tasks WHERE kind = 'web_form' "
                  "AND status = 'open'")
    check("day 1: one web_form task for fr-mkt",
          len(tasks) == 1 and json.loads(tasks[0]["payload_json"]).get("broker_id")
          == BROKER_ID["fr-mkt"], str(len(tasks)))
    check("day 1: fr-mkt request is form_pending",
          requests_of("fr-mkt") == [("access", "form_pending")], str(requests_of("fr-mkt")))
    check("day 1: pt-alias has no case (shared address)", case_of("pt-alias") is None)
    check("day 1: statutory due date 2027-04-05 (pt-people)",
          due_date("pt-people", "access") == "2027-04-05", str(due_date("pt-people", "access")))

    # 4. Replies in the maildrop.
    drop = home / "inbox-drop"
    drop.mkdir(parents=True, exist_ok=True)
    drop_reply(home, "pt-people", "data_provided_en_csv.eml", 1)
    drop_reply(home, "es-lists", "no_data_en.eml", 2)
    drop_reply(home, "de-adr", "id_request_en.eml", 3)
    check("3 replies dropped, none for uk-search", len(list(drop.glob("*.eml"))) == 3)

    # 5. 2027-03-06: answers to the replies.
    before = len(server.messages)
    code, _ = auto_send("2027-03-06")
    new = recipients(server, before)
    check("day 2: 2 new messages", len(new) == 2, str(new))
    check("day 2: erasure_objection to pt-people",
          "erasure_objection" in sent_kinds("pt-people"), str(requests_of("pt-people")))
    check("day 2: erasure deadline 2027-04-06 (pt-people)",
          due_date("pt-people", "erasure_objection") == "2027-04-06",
          str(due_date("pt-people", "erasure_objection")))
    check("day 2: id_wall_reply to de-adr",
          "id_wall_reply" in sent_kinds("de-adr"), str(requests_of("de-adr")))
    check("day 2: es-lists is closed_no_data",
          (case_of("es-lists") or {"stage": None})["stage"] == "closed_no_data")

    # 5b. 2027-03-20: the ID demand paused de-adr's date (0 days, as the id_wall_reply left on day 2).  Under the owner's
    # ruling (R44) a date a pause changed waits for the person: the run restarts it and opens a confirm_date task, and
    # the person confirms the date shown (the gate itself: tests/test_wp28_confirm_date.py).  Nothing is sent that day.
    before = len(server.messages)
    auto_send("2027-03-20")
    check("day 2b: no new message", len(server.messages) == before, str(len(server.messages) - before))
    asks = query("SELECT t.id, t.payload_json FROM human_tasks t JOIN cases c ON c.id = t.case_id "
                 "WHERE t.kind = 'confirm_date' AND t.status = 'open' AND c.broker_id = ?", BROKER_ID["de-adr"])
    shown = [json.loads(row["payload_json"]).get("shown_date") for row in asks]
    check("day 2b: one confirm_date task for de-adr, date shown 2027-04-05", shown == ["2027-04-05"], str(shown))
    others = query("SELECT COUNT(*) FROM human_tasks t JOIN cases c ON c.id = t.case_id WHERE t.kind = 'confirm_date' "
                   "AND c.broker_id != ?", BROKER_ID["de-adr"])
    check("day 2b: no confirm_date task for a broker whose date no pause or form changed", others[0][0] == 0,
          str(others[0][0]))
    if asks:
        with helpers.human_gate_passes():  # the person, at a terminal, typing the phrase
            code, env = run_cli("tasks", "done", str(asks[0]["id"]), "--outcome", "confirmed", "--json")
        effect = ((env.get("data") or {}).get("effect") or {})
        check("day 2b: the person confirms the date shown (tasks done --outcome confirmed)",
              code == 0 and effect.get("date") == "2027-04-05", f"exit {code}, {effect.get('date')}")

    # 6. 2027-04-08: reminders.
    before = len(server.messages)
    auto_send("2027-04-08")
    new = recipients(server, before)
    check("day 3: 2 new messages", len(new) == 2, str(new))
    check("day 3: reminder to uk-search", "reminder" in sent_kinds("uk-search"),
          str(requests_of("uk-search")))
    check("day 3: reminder to de-adr", "reminder" in sent_kinds("de-adr"),
          str(requests_of("de-adr")))
    # The id_wall_reply leaves in the day-2 send step; the next run resumes the
    # paused deadline on that same receipt date, so the pause counts 0 days.
    paused = query(
        "SELECT d.paused_days, d.paused_from, d.due_date FROM deadlines d "
        "JOIN requests r ON r.id = d.request_id WHERE r.broker_id = ? "
        "AND r.kind = 'access' AND d.kind = 'statutory_response'", BROKER_ID["de-adr"])
    check("day 3: de-adr deadline paused and resumed the same day (0 days, due 2027-04-05)",
          len(paused) == 1 and paused[0]["paused_days"] == 0
          and paused[0]["paused_from"] is None and paused[0]["due_date"] == "2027-04-05",
          str([tuple(r) for r in paused]))
    check("day 3: no reminder to pt-people yet", "reminder" not in sent_kinds("pt-people"),
          str(requests_of("pt-people")))

    # 7. 2027-04-23: escalation.
    before = len(server.messages)
    auto_send("2027-04-23")
    new = recipients(server, before)
    # PLAN.md WP22 step 7: 3 messages, the third a reminder to pt-people.
    check("day 4: 3 new messages (erasure_objection to uk-search and de-adr, reminder to pt-people)",
          new == sorted([ADDRESS["uk-search"], ADDRESS["de-adr"], ADDRESS["pt-people"]]),
          str(new))
    for slug in ("uk-search", "de-adr"):
        case = case_of(slug)
        check(f"day 4: erasure_objection to {slug}, case reason silence_access",
              "erasure_objection" in sent_kinds(slug) and case is not None
              and case["stage"] == "escalation_ready"
              and case["stage_reason"] == "silence_access", str(requests_of(slug)))
        rows = query("SELECT reason FROM complaints c JOIN cases k ON k.id = c.case_id "
                     "WHERE k.broker_id = ?", BROKER_ID[slug])
        check(f"day 4: {slug} complaint reason silence_access",
              [r["reason"] for r in rows] == ["silence_access"],
              str([r["reason"] for r in rows]))
    check("day 4: reminder to pt-people (its data_provided reply predates the erasure letter)",
          "reminder" in sent_kinds("pt-people"), str(requests_of("pt-people")))
    check("day 4: 2 complaint packs under complaints/", len(packs(home)) == 2, str(packs(home)))

    # 8. Same date again: nothing new.
    messages, existing = len(server.messages), packs(home)
    auto_send("2027-04-23")
    check("re-run: no new message", len(server.messages) == messages,
          str(len(server.messages) - messages))
    check("re-run: no new pack", packs(home) == existing, str(packs(home)))

    # 9. Kill switch.
    code, _ = run_cli("stop", "--json")
    check("stop exits 0", code == 0, str(code))
    messages = len(server.messages)
    code, _ = auto_send("2027-04-23")
    check("stopped: auto exits 20", code == 20, str(code))
    check("stopped: no new message", len(server.messages) == messages)
    with helpers.human_gate_passes():
        code, _ = run_cli("resume", "--json")
    check("resume exits 0", code == 0, str(code))
    check("kill file removed", not (home / paths.KILL_NAME).exists())

    # 10. Receipts and health.
    conn = db.connect()
    try:
        verdict = receipts.verify(conn)
    finally:
        conn.close()
    check("receipts verify ok", verdict.get("ok") is True, str(verdict)[:200])
    code, env = run_cli("health", "--json")
    counts = (env.get("data") or {}).get("counts") or {}
    check("health: no error", code == 0 and counts.get("error", 1) == 0,
          f"exit {code}, counts {counts}")

    # 11. Reports must not hold identifiers.
    hits = leakcheck.scan([home / "reports"],
                          forbidden=["person@example.org", "Pessoa Exemplo"])
    check("leakcheck over reports/ is clean", not hits, str(hits)[:200])


if __name__ == "__main__":
    sys.exit(main())
