"""Reply-pattern proposals (PLAN.md WP18, D20).

``propose`` looks at replies a human classified and suggests phrases that three or
more brokers share, so the classifier can learn them.  Nothing changes on its own:
only ``learn accept`` (human-only) writes ``rules.local.json``; ``learn reject`` is
always safe.  No code path other than ``learn accept`` writes that file.
"""

from __future__ import annotations

import json
import logging
import re

from . import classify, db, paths, receipts, replysafety, safety, util
from .errors import UsageError

logger = logging.getLogger(__name__)

MIN_WORDS = 3
MAX_WORDS = 8
MIN_BROKERS = 3
MAX_NEW_PER_RUN = 20
LIST_PHRASE_CHARS = 80
#: Classes a phrase can be proposed for (``bounce`` and ``unknown`` have no rule list).
_SKIP_CLASSES = ("bounce", "unknown")

_SEGMENT_END = re.compile(r"[.!?;:,()\[\]\"“”\n]")
_TOKEN = re.compile(r"[^\W\d_]+(?:['-][^\W\d_]+)*")
_EDGE = ".!?;:,()[]\"“”'-"


# ---------------------------------------------------------------------------
# Proposing
# ---------------------------------------------------------------------------


def _words(text: str) -> list[list[str]]:
    """Split *text* into runs of clean lower-case words; any other token ends a run."""
    runs: list[list[str]] = []
    for segment in _SEGMENT_END.split(text.replace("’", "'")):
        run: list[str] = []
        for token in segment.split():
            token = token.strip(_EDGE)
            if token and _TOKEN.fullmatch(token):
                run.append(token.casefold())
                continue
            if run:
                runs.append(run)
            run = []
        if run:
            runs.append(run)
    return runs


def _ngrams(text: str) -> set[tuple[str, ...]]:
    found: set[tuple[str, ...]] = set()
    for run in _words(text):
        for size in range(MIN_WORDS, MAX_WORDS + 1):
            for i in range(len(run) - size + 1):
                found.add(tuple(run[i:i + size]))
    return found


def _phrase_matched(pack: dict, cls: str, phrase: str) -> bool:
    return any(rule["rx"].search(phrase) for rule in pack["classes"].get(cls, []))


def _mentions_subject(words: tuple[str, ...], values: list[str]) -> bool:
    phrase = " ".join(words)
    for value in values:
        folded = (value or "").casefold().strip()
        if not folded:
            continue
        if folded in phrase or any(len(part) >= 3 and part in words for part in folded.split()):
            return True
    return False


def _all_subject_values(conn) -> list[str]:
    """Every stored subject name and identifier: a phrase must never carry one of them."""
    values = [r[0] for r in conn.execute("SELECT full_name FROM subjects")]
    values += [r[0] for r in conn.execute("SELECT value FROM subject_identifiers")]
    return values


def _candidates(conn, rules: dict):
    """Yield ``(row, lang, cls, ngrams)`` for each human-corrected reply that can teach a phrase."""
    rows = conn.execute(
        "SELECT * FROM messages WHERE direction = 'in' AND broker_id IS NOT NULL "
        "AND rule_ids_json = ? ORDER BY id", (json.dumps(["human"]),)).fetchall()
    everyone = _all_subject_values(conn)
    for row in rows:
        cls = row["classification"]
        if cls in _SKIP_CLASSES or cls not in classify.CLASSES:
            continue
        prepared = classify._prepare_message(conn, row)
        if prepared is None or set(prepared.flags) & set(classify.FORCED_REVIEW_FLAGS):
            continue
        lang = classify.detect_lang(prepared.text, rules)
        pack = rules["packs"].get(lang)
        if pack is None or cls not in pack["classes"]:
            continue
        grams = _ngrams(prepared.text)
        values = everyone + classify._subject_values(conn, row["case_id"])
        grams = {g for g in grams if not _mentions_subject(g, values)}
        yield row, lang, cls, grams


def _contains(long: tuple[str, ...], short: tuple[str, ...]) -> bool:
    n = len(short)
    return any(long[i:i + n] == short for i in range(len(long) - n + 1))


def propose(conn) -> int:
    """Store new ``rule_proposals`` rows; return how many were added (at most 20)."""
    rules = classify.load_rules()
    seen: dict = {}  # (lang, cls) -> {ngram: {broker_id: set(message ids)}}
    for row, lang, cls, grams in _candidates(conn, rules):
        group = seen.setdefault((lang, cls), {})
        for gram in grams:
            group.setdefault(gram, {}).setdefault(row["broker_id"], set()).add(int(row["id"]))
    known = {(r["lang"], r["class"], r["phrase"])
             for r in conn.execute("SELECT lang, class, phrase FROM rule_proposals")}
    picked = []
    for (lang, cls), group in seen.items():
        shared = {g: b for g, b in group.items() if len(b) >= MIN_BROKERS}
        for gram, brokers in shared.items():
            # a longer shared phrase from the same brokers already says it
            if any(len(other) > len(gram) and len(ob) == len(brokers) and _contains(other, gram)
                   for other, ob in shared.items()):
                continue
            phrase = " ".join(gram)
            if (lang, cls, phrase) in known or _phrase_matched(rules["packs"][lang], cls, phrase):
                continue
            ids = sorted({m for ms in brokers.values() for m in ms})
            picked.append((-len(brokers), -len(gram), lang, cls, phrase, ids))
    picked.sort()
    now = util.utcnow_iso()
    added = 0
    with db.transaction(conn):
        for _, _, lang, cls, phrase, ids in picked[:MAX_NEW_PER_RUN]:
            conn.execute(
                "INSERT INTO rule_proposals (lang, class, phrase, examples_json, status, "
                "created_at) VALUES (?, ?, ?, ?, 'proposed', ?)",
                (lang, cls, phrase, json.dumps(ids), now))
            added += 1
    return added


def hook(ctx) -> dict:
    """Routine hook (picked up by ``classify._load_hooks``): propose after classifying."""
    return {"proposed": propose(ctx.conn)}


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _connect():
    conn = db.connect()
    db.migrate(conn)
    return conn


def _proposal(conn, proposal_id):
    row = conn.execute("SELECT * FROM rule_proposals WHERE id = ?", (proposal_id,)).fetchone()
    if row is None:
        raise UsageError(f"no rule proposal {proposal_id}")
    return row


def _defanged(phrase: str) -> str:
    return replysafety.excerpt(phrase[:LIST_PHRASE_CHARS], [], set())


def cmd_list(args) -> dict:
    from . import cli

    conn = _connect()
    try:
        rows = conn.execute("SELECT * FROM rule_proposals ORDER BY id").fetchall()
    finally:
        conn.close()
    items = [{"id": int(r["id"]), "lang": r["lang"], "class": r["class"],
              "phrase": _defanged(r["phrase"]), "examples": json.loads(r["examples_json"]),
              "status": r["status"]} for r in rows]
    data = {"proposals": items, "open": sum(1 for i in items if i["status"] == "proposed")}
    if not cli._wants_json(args):
        for item in items:
            print(f"{item['id']}  {item['status']}  {item['lang']}  {item['class']}  "
                  f"{item['phrase']}")
    return data


def _read_local(path):
    """Return ``(entries, wrapped)``; refuse a file we cannot parse so it is never overwritten."""
    if not path.is_file():
        return [], False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UsageError(f"{classify.LOCAL_RULES_NAME} is unreadable, fix it first: {exc}")
    return list(classify._local_entries(raw)), isinstance(raw, dict)


def _next_rule_id(entries: list, lang: str, cls: str) -> str:
    prefix = f"local.{lang}.{cls}."
    numbers = [int(e["id"][len(prefix):]) for e in entries
               if isinstance(e, dict) and isinstance(e.get("id"), str)
               and e["id"].startswith(prefix) and e["id"][len(prefix):].isdigit()]
    return f"{prefix}{max(numbers, default=0) + 1}"


def cmd_accept(args) -> dict:
    from . import cli

    weight = args.weight
    if weight not in range(1, classify.MAX_LOCAL_WEIGHT + 1):
        raise UsageError(f"weight must be 1 or {classify.MAX_LOCAL_WEIGHT}, not {weight}")
    safety.require_human("learn accept", f"ACCEPT RULE {args.id}")
    conn = _connect()
    try:
        with db.transaction(conn):
            row = _proposal(conn, args.id)
            if row["status"] != "proposed":
                raise UsageError(f"proposal {row['id']} is already {row['status']}")
            path = paths.ensure_home() / classify.LOCAL_RULES_NAME
            entries, wrapped = _read_local(path)
            rule_id = _next_rule_id(entries, row["lang"], row["class"])
            pattern = r"\s+".join(re.escape(w) for w in row["phrase"].split())
            entries.append({"id": rule_id, "re": pattern, "w": weight,
                            "negation_sensitive": True})
            conn.execute("UPDATE rule_proposals SET status = 'accepted', decided_at = ? "
                         "WHERE id = ?", (util.utcnow_iso(), row["id"]))
            receipts.store(
                conn, "human_decision", None,
                {"decision": "learn_accept", "proposal_id": int(row["id"]), "rule_id": rule_id,
                 "lang": row["lang"], "class": row["class"], "weight": weight},
                ref_table="rule_proposals", ref_id=int(row["id"]))
            body = {"rules": entries} if wrapped else entries
            util.atomic_write(path, json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8"))
    finally:
        conn.close()
    data = {"id": int(args.id), "rule_id": rule_id, "weight": weight, "status": "accepted"}
    if not cli._wants_json(args):
        print(f"proposal {data['id']} accepted as {rule_id} (weight {weight})")
    return data


def cmd_reject(args) -> dict:
    from . import cli

    conn = _connect()
    try:
        with db.transaction(conn):
            row = _proposal(conn, args.id)
            if row["status"] != "proposed":
                raise UsageError(f"proposal {row['id']} is already {row['status']}")
            conn.execute("UPDATE rule_proposals SET status = 'rejected', decided_at = ? "
                         "WHERE id = ?", (util.utcnow_iso(), row["id"]))
    finally:
        conn.close()
    data = {"id": int(args.id), "status": "rejected"}
    if not cli._wants_json(args):
        print(f"proposal {data['id']} rejected")
    return data


def register(subparsers) -> None:
    """Register the ``learn`` command group (PLAN.md WP18)."""
    from . import cli

    common = cli.common_parser()
    parser = subparsers.add_parser("learn", help="reply-pattern proposals", parents=[common])
    sub = parser.add_subparsers(dest="learn_command", metavar="SUBCOMMAND")

    list_parser = sub.add_parser("list", help="show proposed phrases", parents=[common])
    list_parser.set_defaults(func=cmd_list, command="learn list")

    accept_parser = sub.add_parser("accept", help="accept a phrase as a local rule (human only)",
                                   parents=[common])
    accept_parser.add_argument("id", type=int, metavar="ID")
    accept_parser.add_argument("--weight", type=int, default=1, metavar="1|2")
    accept_parser.set_defaults(func=cmd_accept, command="learn accept")

    reject_parser = sub.add_parser("reject", help="reject a proposed phrase", parents=[common])
    reject_parser.add_argument("id", type=int, metavar="ID")
    reject_parser.set_defaults(func=cmd_reject, command="learn reject")


__all__ = ["hook", "propose", "register"]
