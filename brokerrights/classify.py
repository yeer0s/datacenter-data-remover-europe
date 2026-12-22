"""Deterministic reply classifier (PLAN.md WP12b, D14).

Rule packs in ``data/rules/<lang>.json`` score the stripped reply text; the top
class, a confidence value and a forced-review flag come out.  No model is
involved.  ``step`` classifies every unclassified inbound message of the
routine; the ``classify`` command group offers ``run``, ``explain`` and the
human-only ``set``.
"""

from __future__ import annotations

import importlib
import json
import logging
import re
from pathlib import Path
from typing import NamedTuple

from . import db, paths, receipts, replysafety, safety
from .errors import UsageError

logger = logging.getLogger(__name__)

RULES_DIR = Path(__file__).resolve().parents[1] / "data" / "rules"
LOCAL_RULES_NAME = "rules.local.json"
DEFAULT_LANGS = ("en", "de", "fr", "pt", "es", "it", "nl")

#: Every class a reply can end up in (the plan's class table).
CLASSES = (
    "bounce", "auto_reply", "acknowledged", "extension", "id_request", "more_info_request",
    "use_form", "verify_link", "moved", "no_data", "data_provided", "erasure_confirmed",
    "refused", "unknown",
)

#: Tie-break order, strongest first (step 5 of the algorithm).
PRIORITY = (
    "bounce", "id_request", "more_info_request", "use_form", "verify_link", "refused", "moved",
    "extension", "no_data", "erasure_confirmed", "data_provided", "acknowledged", "auto_reply",
)

FORCED_REVIEW_FLAGS = ("injection_suspected", "hidden_text", "bidi_or_zero_width")
MAX_LOCAL_WEIGHT = 2
ATTACHMENT_BONUS = 2
SINGLE_CLASS_CONFIDENCE = 0.85
AUTO_REPLY_CONFIDENCE = 0.9
NEGATION_WINDOW = 5

#: Classes with a legal effect: one matching phrase is not enough to apply them unreviewed.
LEGAL_EFFECT_CLASSES = ("erasure_confirmed", "no_data", "refused", "extension", "data_provided")

#: Modules whose ``hook(ctx)`` runs at the end of ``step`` (WP18 creates ``learn``).
HOOK_MODULES = ["brokerrights.learn"]
POST_HOOKS: list = []

_SENTENCE_END = re.compile(r"[.!?;\n]")
_WORD = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)*")
_PLAIN_WORD = re.compile(r"\w+(?:'\w+)*")


class Result(NamedTuple):
    cls: str
    confidence: float
    scores: dict
    rule_ids: list
    needs_review: bool
    lang: str


# ---------------------------------------------------------------------------
# Rule loading
# ---------------------------------------------------------------------------


def _cue_regex(phrases) -> re.Pattern:
    body = "|".join(f"(?:{p})" for p in phrases) or "(?!)"
    return re.compile(rf"(?<!\w)(?:{body})(?!\w)", re.IGNORECASE)


def _compile_rule(raw: dict) -> dict:
    rx = re.compile(raw["re"], re.IGNORECASE)
    return {"id": raw["id"], "rx": rx, "w": int(raw["w"]),
            "neg": bool(raw["negation_sensitive"])}


def _compile_pack(data: dict) -> dict:
    return {
        "lang": data["lang"],
        "stopwords": {str(w).casefold() for w in data["stopwords"]},
        "negation": _cue_regex(data["negations"]),
        "future": _cue_regex(data["future_cues"]),
        "conditional": _cue_regex(data["conditional_cues"]),
        "classes": {cls: [_compile_rule(r) for r in rules]
                    for cls, rules in data["classes"].items()},
    }


def _warn(rules: dict, message: str) -> None:
    logger.warning(message)
    rules["warnings"].append(message)


def _local_entries(raw) -> list:
    if isinstance(raw, dict):
        raw = raw.get("rules", [])
    return raw if isinstance(raw, list) else []


def _add_local_rules(rules: dict) -> None:
    path = paths.home() / LOCAL_RULES_NAME
    if not path.is_file():
        return
    try:
        entries = _local_entries(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        _warn(rules, f"{LOCAL_RULES_NAME} ignored: {exc}")
        return
    known = {r["id"] for pack in rules["packs"].values()
             for group in pack["classes"].values() for r in group}
    for entry in entries:
        rid = entry.get("id") if isinstance(entry, dict) else None
        parts = rid.split(".") if isinstance(rid, str) else []
        if len(parts) < 4 or parts[0] != "local":
            _warn(rules, f"local rule ignored: bad id {rid!r}")
            continue
        lang, cls = parts[1], ".".join(parts[2:-1])
        pack = rules["packs"].get(lang)
        if pack is None:
            continue  # a language that is not loaded in this run
        if cls not in pack["classes"]:
            _warn(rules, f"local rule {rid} ignored: unknown class {cls!r}")
            continue
        weight = entry.get("w")
        sensitive = entry.get("negation_sensitive", True)
        if (rid in known or not isinstance(entry.get("re"), str) or not isinstance(sensitive, bool)
                or not isinstance(weight, int) or isinstance(weight, bool)
                or not 1 <= weight <= MAX_LOCAL_WEIGHT):
            _warn(rules, f"local rule {rid} ignored: invalid or duplicate")
            continue
        try:
            rule = _compile_rule({"id": rid, "re": entry["re"], "w": weight,
                                  "negation_sensitive": sensitive})
        except re.error as exc:
            _warn(rules, f"local rule {rid} ignored: {exc}")
            continue
        if rule["rx"].search(""):
            _warn(rules, f"local rule {rid} ignored: matches the empty text")
            continue
        known.add(rid)
        pack["classes"][cls].append(rule)


def load_rules(langs=DEFAULT_LANGS) -> dict:
    """Load and compile the packs for *langs* (``en`` always) plus accepted local rules.

    A local rule may only add a phrase to an existing class of a loaded pack;
    anything else is ignored and listed in ``rules["warnings"]``.
    """
    rules: dict = {"packs": {}, "warnings": []}
    for lang in dict.fromkeys(["en", *langs]):
        path = RULES_DIR / f"{lang}.json"
        try:
            rules["packs"][lang] = _compile_pack(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError) as exc:
            if lang == "en":
                raise
            _warn(rules, f"rule pack {lang} not loaded: {exc}")
    _add_local_rules(rules)
    return rules


def detect_lang(text: str, rules: dict | None = None) -> str:
    """The loaded language with the most stopword hits; ties or fewer than 3 hits give ``en``."""
    rules = rules or load_rules()
    words = _WORD.findall(text.replace("’", "'").casefold())
    counts = {lang: sum(1 for w in words if w in pack["stopwords"])
              for lang, pack in rules["packs"].items()}
    best = max(counts.values(), default=0)
    leaders = [lang for lang, n in counts.items() if n == best]
    if best < 3 or len(leaders) != 1:
        return "en"
    return leaders[0]


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def _sentence(text: str, start: int, end: int) -> tuple[int, int]:
    before = [m.end() for m in _SENTENCE_END.finditer(text, 0, start)]
    after = _SENTENCE_END.search(text, end)
    return (before[-1] if before else 0), (after.start() if after else len(text))


def _negated(pack: dict, text: str, sentence_start: int, match_start: int) -> bool:
    words = _PLAIN_WORD.findall(text[sentence_start:match_start])
    return bool(pack["negation"].search(" ".join(words[-NEGATION_WINDOW:])))


def _score_pack(pack: dict, text: str, scores: dict, ids: list, evidence: dict | None = None) -> None:
    for cls, rules in pack["classes"].items():
        for rule in rules:
            for m in rule["rx"].finditer(text):
                start, end = _sentence(text, m.start(), m.end())
                if rule["neg"] and _negated(pack, text, start, m.start()):
                    continue
                target = cls
                if cls in ("erasure_confirmed", "no_data"):
                    sentence = text[start:end]
                    if pack["future"].search(sentence) or pack["conditional"].search(sentence):
                        target = "acknowledged"
                scores[target] = scores.get(target, 0) + rule["w"]
                if evidence is not None:
                    evidence.setdefault(target, set()).add((rule["id"], start))
                if rule["id"] not in ids:
                    ids.append(rule["id"])
                break  # one hit per rule


def _pick(scores: dict) -> str:
    return max(scores, key=lambda c: (scores[c], -PRIORITY.index(c) if c in PRIORITY else -99))


def _confidence(scores: dict, top: str) -> float:
    if len(scores) == 1:
        return SINGLE_CLASS_CONFIDENCE
    second = max(v for c, v in scores.items() if c != top)
    return round(0.5 + 0.4 * (scores[top] - second) / scores[top], 3)


def _strong_evidence(hits: set, scores: dict) -> bool:
    """Two distinct rules in two distinct sentences, and no other class scored.

    An attachment adds nothing to the count (FIX20)."""
    if len(scores) != 1:
        return False
    return len({r for r, _ in hits}) >= 2 and len({s for _, s in hits}) >= 2


def classify(prepared, *, rules=None) -> Result:
    """Classify one prepared reply (see PLAN.md WP12 for the algorithm)."""
    rules = rules or load_rules()
    text = prepared.text.replace("’", "'")
    lang = detect_lang(text, rules)
    scores: dict = {}
    ids: list = []
    evidence: dict = {}
    for code in dict.fromkeys(["en", lang]):
        if code in rules["packs"]:
            _score_pack(rules["packs"][code], text, scores, ids, evidence)
    forced = bool(set(prepared.flags) & set(FORCED_REVIEW_FLAGS))

    if prepared.auto_submitted and not any(c != "auto_reply" for c in scores):
        scores.setdefault("auto_reply", 1)
        return Result("auto_reply", AUTO_REPLY_CONFIDENCE, scores, ids, forced, lang)

    attachment_only = False
    if prepared.attachments and not scores.get("no_data"):
        attachment_only = not scores.get("data_provided")
        scores["data_provided"] = scores.get("data_provided", 0) + ATTACHMENT_BONUS

    if not scores:
        return Result("unknown", 0.0, {}, ids, True, lang)

    top = _pick(scores)
    confidence = _confidence(scores, top)
    review = (
        forced
        or confidence < 0.6
        or (top in ("refused", "erasure_confirmed", "no_data") and confidence < 0.8)
        or (top == "data_provided" and attachment_only)
        or (top in LEGAL_EFFECT_CLASSES
            and not _strong_evidence(evidence.get(top, set()), scores))
    )
    return Result(top, confidence, scores, ids, review, lang)


# ---------------------------------------------------------------------------
# Message loading
# ---------------------------------------------------------------------------


def _receipt_bytes(conn, seq) -> bytes | None:
    if seq is None:
        return None
    row = conn.execute("SELECT content_path FROM receipts WHERE seq = ?", (seq,)).fetchone()
    if row is None or not row["content_path"]:
        return None
    try:
        return (paths.home() / row["content_path"]).read_bytes()
    except OSError:
        return None


def _own_bodies(conn, case_id) -> list[str]:
    import email
    import email.policy

    bodies = []
    if case_id is None:
        return bodies
    for row in conn.execute(
            "SELECT eml_receipt_seq FROM messages WHERE direction = 'out' AND case_id = ? "
            "AND eml_receipt_seq IS NOT NULL", (case_id,)):
        raw = _receipt_bytes(conn, row["eml_receipt_seq"])
        if raw:
            msg = email.message_from_bytes(raw, policy=email.policy.default)
            bodies.append(replysafety.extract_text(msg))
    return bodies


def _subject_values(conn, case_id) -> list[str]:
    if case_id is None:
        return []
    row = conn.execute(
        "SELECT s.id, s.full_name FROM cases c JOIN subjects s ON s.id = c.subject_id "
        "WHERE c.id = ?", (case_id,)).fetchone()
    if row is None:
        return []
    values = [row["full_name"]]
    values += [r["value"] for r in conn.execute(
        "SELECT value FROM subject_identifiers WHERE subject_id = ?", (row["id"],))]
    return values


def _broker_domains(conn, broker_id) -> list[str]:
    row = conn.execute("SELECT domains_json FROM brokers WHERE id = ?", (broker_id,)).fetchone()
    if row is None:
        return []
    try:
        return [str(d) for d in json.loads(row["domains_json"] or "[]") if d]
    except (TypeError, ValueError):
        return []


def _prepare_message(conn, row):
    raw = _receipt_bytes(conn, row["eml_receipt_seq"])
    if raw is None:
        return None
    return replysafety.prepare(
        raw,
        broker_domains=_broker_domains(conn, row["broker_id"]),
        own_bodies=_own_bodies(conn, row["case_id"]),
        subject_values=_subject_values(conn, row["case_id"]),
    )


# ---------------------------------------------------------------------------
# The routine step
# ---------------------------------------------------------------------------


def _load_hooks() -> list:
    """Import each module of ``HOOK_MODULES`` that exists and register its ``hook``."""
    for name in HOOK_MODULES:
        try:
            module = importlib.import_module(name)
        except ModuleNotFoundError as exc:
            if exc.name != name:
                raise
            continue
        hook = getattr(module, "hook", None)
        if callable(hook) and hook not in POST_HOOKS:
            POST_HOOKS.append(hook)
    return POST_HOOKS


def _store_result(conn, row, prepared, result) -> None:
    review = (result.needs_review or row["auth_result"] != "pass"
              or row["match_method"] == "domain_only")
    with db.transaction(conn):
        conn.execute(
            "UPDATE messages SET classification = ?, confidence = ?, rule_ids_json = ?, "
            "needs_review = ?, excerpt = ?, links_json = ?, attachments_json = ? WHERE id = ?",
            (result.cls, result.confidence, json.dumps(result.rule_ids),
             1 if review else 0, None if prepared is None else prepared.excerpt,
             json.dumps([] if prepared is None else prepared.links),
             json.dumps([] if prepared is None else prepared.attachments), row["id"]))


def step(ctx) -> dict:
    """The routine's ``classify`` step: classify every unclassified inbound message."""
    rules = load_rules()
    rows = ctx.conn.execute(
        "SELECT * FROM messages WHERE direction = 'in' AND classification IS NULL ORDER BY id"
    ).fetchall()
    by_class: dict = {}
    reviews = 0
    for row in rows:
        prepared = _prepare_message(ctx.conn, row)
        if prepared is None:  # the stored mail cannot be read: a human has to look
            result = Result("unknown", 0.0, {}, [], True, "en")
        else:
            result = classify(prepared, rules=rules)
        _store_result(ctx.conn, row, prepared, result)
        by_class[result.cls] = by_class.get(result.cls, 0) + 1
        reviews += 1 if (result.needs_review or row["auth_result"] != "pass"
                         or row["match_method"] == "domain_only") else 0
    for hook in _load_hooks():
        hook(ctx)
    data = {"classified": len(rows), "needs_review": reviews, "by_class": by_class}
    if rules["warnings"]:
        data["warnings"] = list(rules["warnings"])
    return data


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _connect():
    conn = db.connect()
    db.migrate(conn)
    return conn


def cmd_run(args) -> dict:
    from types import SimpleNamespace

    from . import cli, config, util

    conn = _connect()
    try:
        ctx = SimpleNamespace(conn=conn, cfg=config.load_config(), safety=None, send=False,
                              today=util.today_local(), run_id=None, results={}, warnings=[],
                              network=False)
        data = step(ctx)
    finally:
        conn.close()
    if not cli._wants_json(args):
        print(f"classified: {data['classified']}  needs review: {data['needs_review']}")
        for cls, count in sorted(data["by_class"].items()):
            print(f"  {cls}: {count}")
    return data


def _message_row(conn, message_id):
    row = conn.execute("SELECT * FROM messages WHERE id = ? AND direction = 'in'",
                       (message_id,)).fetchone()
    if row is None:
        raise UsageError(f"no inbound message {message_id}")
    return row


def cmd_explain(args) -> dict:
    """Show how a message scores now; the text shown is the safe excerpt only."""
    from . import cli

    conn = _connect()
    try:
        row = _message_row(conn, args.message_id)
        prepared = _prepare_message(conn, row)
        data = {
            "message_id": int(row["id"]),
            "stored_class": row["classification"],
            "stored_confidence": row["confidence"],
            "stored_needs_review": bool(row["needs_review"]),
            "stored_rule_ids": json.loads(row["rule_ids_json"] or "[]"),
            "excerpt": replysafety.text_for_person(row["excerpt"]),
        }
        if prepared is not None:
            result = classify(prepared)
            data.update({
                "class": result.cls, "confidence": result.confidence, "scores": result.scores,
                "rule_ids": result.rule_ids, "needs_review": result.needs_review,
                "lang": result.lang, "flags": sorted(prepared.flags),
                "excerpt": replysafety.text_for_person(prepared.excerpt),
            })
    finally:
        conn.close()
    if not cli._wants_json(args):
        for key, value in data.items():
            print(f"{key}: {value}")
    return data


def set_class(conn, message_id, cls) -> str | None:
    """Give an inbound message a human-chosen class; return the previous class.

    The caller owns the transaction and the human gate.  Shared by ``classify
    set`` and ``tasks done`` on a ``review_reply`` task (PLAN.md WP14).  A message
    not yet handled is handled by the next run under the class set.  A message
    already handled under another class is NOT handled again: effects are not safe
    to apply twice (R22), so ONE human task says what the earlier handling left
    standing and what the new class would have done (``followup.note_class_correction``).
    """
    if cls not in CLASSES:
        raise UsageError(f"unknown class {cls!r}; choose one of: {', '.join(CLASSES)}")
    row = _message_row(conn, message_id)
    conn.execute(
        "UPDATE messages SET classification = ?, needs_review = 0, rule_ids_json = ? WHERE id = ?",
        (cls, json.dumps(["human"]), row["id"]))
    receipts.store(
        conn, "human_decision", None,
        {"decision": "classify_set", "message_id": int(row["id"]),
         "class": cls, "previous": row["classification"]},
        ref_table="messages", ref_id=int(row["id"]))
    if row["handled_at"] is not None and row["classification"] != cls:
        from . import followup

        followup.note_class_correction(conn, row, cls)
    return row["classification"]


def cmd_set(args) -> dict:
    """Human-only: set a message's class.  WP13 applies the effect of the class on its next run for a message not yet
    handled.  A message already handled under another class keeps what that handling did: nothing is re-applied, and one
    human task names what stands and what the new class would have done (R22)."""
    safety.require_human("classify set", "SET CLASS")
    from . import cli, followup, util

    if args.cls not in CLASSES:
        raise UsageError(f"unknown class {args.cls!r}; choose one of: {', '.join(CLASSES)}")
    conn = _connect()
    try:
        with db.transaction(conn):
            previous = set_class(conn, args.message_id, args.cls)
            followup.settle_response_rows(conn, util.today_local())  # R20-B: the rows read the class just set
    finally:
        conn.close()
    data = {"message_id": int(args.message_id), "class": args.cls, "previous": previous}
    if not cli._wants_json(args):
        print(f"message {data['message_id']}: {previous} -> {args.cls}")
    return data


def register(subparsers) -> None:
    """Register the ``classify`` command group (PLAN.md WP12b)."""
    from . import cli

    common = cli.common_parser()
    parser = subparsers.add_parser("classify", help="classify inbound replies",
                                   parents=[common])
    sub = parser.add_subparsers(dest="classify_command", metavar="SUBCOMMAND")

    run_parser = sub.add_parser("run", help="classify every unclassified reply",
                                parents=[common])
    run_parser.set_defaults(func=cmd_run, command="classify run")

    explain_parser = sub.add_parser("explain", help="show rule ids, scores and flags",
                                    parents=[common])
    explain_parser.add_argument("message_id", type=int, metavar="MESSAGE_ID")
    explain_parser.set_defaults(func=cmd_explain, command="classify explain")

    set_parser = sub.add_parser("set", help="set a message's class (human only)",
                                parents=[common])
    set_parser.add_argument("message_id", type=int, metavar="MESSAGE_ID")
    set_parser.add_argument("cls", metavar="CLASS")
    set_parser.set_defaults(func=cmd_set, command="classify set")


__all__ = ["CLASSES", "POST_HOOKS", "Result", "classify", "detect_lang", "load_rules",
           "register", "step"]
