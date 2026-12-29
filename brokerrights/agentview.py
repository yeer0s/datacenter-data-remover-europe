"""What a non-person may see: the one choke point between a command and stdout/stderr (D2).

``cli.main`` asks :func:`is_person` once.  For a person at a terminal nothing changes.  For
everyone else (``BR_AGENT`` set, or stdin or stdout not a terminal) a command's own prints are
discarded and its returned data is rebuilt by :func:`scrub`, which keeps ONLY the fields listed
in :data:`ALLOWED_FIELDS`.  An unknown command, an unknown key or a value of the wrong shape is
dropped, never passed through.  A path under ``BR_HOME``, a broker's text, a URL, a host name,
an attachment name, a company name and the person's name or addresses are never listed.

Field kinds
-----------
``ref``    a short token such as a case ref, broker id, stage, class or kind (no dot, slash,
           ``@`` or space, so a host name or a path cannot pass)
``ts``     a date or a UTC time stamp           ``hex``  a hash       ``ver``  a version
``num``    a number, a boolean or ``None``      ``text`` one of OUR fixed messages
``count``  a list or mapping shown as its length, under ``<key>_count``
``listed`` a value from the public broker lists (a contact, a domain); only home paths are masked
``redacted`` the literal ``<redacted>`` marker that stands in for a person's name or address
``untrusted`` broker text already wrapped between the ``<<UNTRUSTED`` markers (PLAN.md WP18)
``stats``  a code-built report: numbers, tokens and (for warnings, errors, notes) fixed text
a dict     ``{key: kind}``; ``"*"`` stands for any key that is a ``ref``;   ``[kind]``  a list
"""

from __future__ import annotations

import os
import re

from . import paths, safety, util

_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_:+\-]{0,95}$")
_TS = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?Z?)?$")
_HEX = re.compile(r"^[0-9a-fA-F]{8,128}$")
_VER = re.compile(r"^\d+(?:\.\d+){0,3}$")
_TOKENS = (_REF, _TS, _HEX, _VER)

#: ``stats`` keys whose values are our own fixed sentences.
_STATS_TEXT_KEYS = frozenset({
    "warnings", "errors", "note", "skipped", "stop_reason", "scheduler_setup", "reason"})

_CASE = {
    "ref": "ref", "broker_id": "ref", "subject_id": "num", "round": "num", "stage": "ref",
    "stage_label": "ref", "stage_reason": "text", "opened_at": "ts", "closed_at": "ts",
    "paused_at": "ts", "paused_reason": "text", "resume_hint": "text",
}
_BROKER = {
    "id": "ref", "name": "text", "country": "ref", "scope": "ref", "scope_reason": "text",
    "language": "ref", "lookup_policy": "ref", "enabled": "num", "quarantine_until": "ts",
    "first_seen": "ts", "updated_at": "ts", "categories": ["ref"], "domains": ["text"],
}
_SUBJECT = {
    "id": "num", "label": "ref", "country": "ref", "language": "ref", "mandate": "ref",
    "active": "num", "email_count": "num", "full_name": "redacted", "emails": ["redacted"],
}
_TASK_PAYLOAD = {
    "message_id": "num", "own_domain": "ref", "links_count": "num", "unsafe_links_count": "num",
    "attachments_count": "num", "read_reply": "text", "known_broker_id": "ref",
    "request_id": "num", "kind": "ref", "origin": "ref", "language": "ref",
    "letter_ref": "ref", "request_ref": "ref", "complaint_ref": "ref", "reason": "text",
    "release_command": "text", "draft": "text", "body_sha256": "hex", "subject_sha256": "hex",
    "authority": "text", "broker": "text",
    # R44: a confirm_date task (our own dates and text, no broker text)
    "shown_date": "ts", "start_date": "ts", "paused_days": "num", "form_days": ["ts"], "extension_from": "ts",
    "missed_rows": "num", "fingerprint": "hex", "date_note": "text", "commands": "text",
    # R44d (5): the extended date itself and the days paused before a web form (our own dates and counts)
    "extended_date": "ts", "paused_before_form": "num",
    # R45 (rule 1): a new_address task the person works by hand, and the kind of the letter (our own words; the new
    # address itself is broker text and never passes)
    "by_hand": "num", "letter_kind": "ref",
}
_TASK = {
    "id": "num", "kind": "ref", "case": "ref", "broker_id": "ref", "key": "ref",
    "status": "ref", "created_at": "ts", "age_days": "num", "payload": _TASK_PAYLOAD,
    "done_command": "text",
}
_COMPLAINT = {
    "ref": "ref", "case": "ref", "authority": "ref", "reason": "ref", "status": "ref",
    "pack_sha256": "hex", "authority_ref": "ref", "filed_at": "ts", "created_at": "ts",
    "authority_name": "text",
}
_FINDINGS = {
    "findings": [{"code": "ref", "level": "ref", "message": "text", "fix": "text"}],
    "counts": "stats",
}
_REFRESH_ONE = {
    "status": "ref", "records": "num", "upstream": "ref", "would_abort": "text",
    "new_brokers": [{"id": "ref", "scope": "ref"}],
    "changed_contacts": [{"broker_id": "ref", "kind": "ref", "value": "listed", "note": "ref"}],
    "dead_contacts": [{"broker_id": "ref", "value": "listed"}],
    "removed": ["ref"],
}

#: command (as the parser names it) -> the fields its returned data may carry for a non-person.
ALLOWED_FIELDS: dict = {
    "init": {"created": "stats"},
    "version": {"version": "ver"},
    "stop": {"stopped_at": "ts"},
    "resume": {"resumed_at": "ts"},
    "unlock": {"unlocked": "num"},
    "status": {
        "home_exists": "num", "kill": {"active": "num", "reason_code": "ref"},
        "lock": {"present": "num", "pid": "num", "alive": "num"},
        "safety": {"valid": "num", "sha256": "hex", "error_code": "ref"}, "version": "ver", "agent_mode": "num",
        "send_proof": "ref", "scheduler_setup": "text", "subjects": "num",
        "consents": {"*": {"valid": "num", "reason": "text"}},
        "cases_by_stage": "stats", "deadlines_due_7d": ["stats"], "paused_cases": "num", "provider_errors": ["text"],
    },
    "db check": {"integrity_ok": "num", "user_version": "num"},
    "db repair-dangling": {},
    "receipts verify": {"ok": "num", "rows": "num", "head": "hex", "errors": ["text"]},
    "receipts export": {"case": "ref", "head": "hex"},
    "receipts purge": {},
    "brokers import": {},
    "brokers list": {"brokers": [_BROKER], "count": "num"},
    "brokers show": {
        "broker": _BROKER,
        "contacts": [{"id": "num", "broker_id": "ref", "kind": "ref", "status": "ref",
                      "licence": "ref", "hard_bounces": "num", "dns_fail_count": "num",
                      "offdomain": "num", "checked_on": "ts"}],
    },
    "brokers include": {}, "brokers add": {}, "brokers disable": {}, "brokers set-contact": {},
    "subject add": {},
    "subject list": {"subjects": [_SUBJECT], "count": "num"},
    "subject show": {"subject": _SUBJECT},
    "consent": {}, "consent revoke": {"revoked": "num", "subject": "ref"},
    "legal show": {"id": "ref", "cite": "text", "quote": "text", "source": "ref", "page": "text",
                   "url": "text"},
    "legal list": {"pack": "ref", "version": "ts", "review_by": "ts", "count": "num",
                   "unverified_count": "num",
                   "provisions": [{"id": "ref", "cite": "text", "source": "ref"}]},
    "samples": {"languages": ["ref"],
                "samples": [{"ref": "ref", "lang": "ref", "kind": "ref", "sha256": "hex"}],
                "warnings": ["text"]},
    "samples approve": {},
    "report last": "stats",
    "auto": "stats",
    "classify run": "stats",
    "classify explain": {
        "message_id": "num", "stored_class": "ref", "stored_confidence": "num",
        "stored_needs_review": "num", "stored_rule_ids": ["ref"], "class": "ref",
        "confidence": "num", "scores": "stats", "rule_ids": ["ref"], "needs_review": "num",
        "lang": "ref", "flags": ["ref"],
    },
    "classify set": {},
    "cases list": {"cases": [_CASE]},
    "cases show": {
        **_CASE,
        "requests": [{"ref": "ref", "kind": "ref", "state": "ref", "parent_ref": "ref",
                      "sent_at": "ts", "receipt_date": "ts"}],
        "messages": [{"id": "num", "direction": "ref", "received_at": "ts",
                      "classification": "ref", "confidence": "num", "needs_review": "num",
                      "handled_at": "ts", "rule_ids": ["ref"], "own_domain": "ref",
                      "links": "num", "attachments": "num", "read_reply": "text"}],
        "deadlines": [{"kind": "ref", "start_date": "ts", "due_date": "ts", "status": "ref",
                       "paused_from": "ts", "paused_days": "num", "basis": "text"}],
        "incidents": [{"kind": "ref", "source": "ref", "message_id": "num",
                       "opened_at": "ts"}],
        # R44: the state of each date a pause or a web form changed
        "confirmations": [{"request_ref": "ref", "state": "text", "shown_date": "ts", "confirmed_date": "ts",
                           "task_id": "num"}],
    },
    "cases close": {}, "cases cancel-pending": {}, "cases resume": {},
    "cases release-erasure": {},
    "incidents list": {"incidents": [{
        "id": "num", "kind": "ref", "source": "ref", "case": "ref", "broker_id": "ref",
        "message_id": "num", "opened_at": "ts", "closed_at": "ts",
        # the detail is broker text (excerpt, attachments, a named controller's domain);
        # only our own reference fields pass
        "detail": {"reason": "ref", "reminder_ref": "ref", "request_ref": "ref",
                   "known_broker_id": "ref", "message_id": "num"},
    }]},
    "tasks list": {"tasks": [_TASK], "open": "num"},
    "tasks show": _TASK,
    "tasks done": {}, "tasks dismiss": {}, "tasks letter": {},
    "complaint list": {"complaints": [_COMPLAINT]},
    "complaint show": _COMPLAINT,
    "complaint mark-filed": {},
    "health": _FINDINGS,
    "doctor": _FINDINGS,
    "refresh": {"upstreams": {"*": _REFRESH_ONE}, "warnings": ["text"]},
    "refresh diff": _REFRESH_ONE,
    # the phrases are taken from broker replies: ids and counts only
    "learn list": {"proposals": [{"id": "num", "lang": "ref", "class": "ref", "status": "ref"}],
                   "open": "num"},
    "learn accept": {}, "learn reject": {"id": "num", "status": "ref"},
    "exposure": {"subjects": [{
        "subject": "ref", "scope": "stats", "cases_by_stage": "stats",
        "incidents_by_kind": "stats",
        "data_held": [{"broker_id": "ref", "incident_id": "num", "opened_at": "ts"}],
        "named_controllers": [{"named_by": "ref", "known_broker_id": "ref",
                               "incident_id": "num"}],
        "silent": [{"broker_id": "ref", "reason": "ref", "opened_at": "ts",
                    "incident_id": "num"}],
        "claimed_erased": [{"broker_id": "ref", "incident_id": "num", "opened_at": "ts"}],
        "breaches": "count",
    }]},
    "adchoices": {},
    # the outcome keeps its counts; the names of the companies stay with the person
    "adchoices status": {"last": {"seq": "num", "date": "ts", "mode": "ref", "browser": "ref",
                                  "outcome": {"*": "num", "attention": []}, "next_due": "ts"},
                         "next_due": "ts", "due": "num"},
    "scheduler-setup": {},
}

#: Commands that refuse without a person at a terminal, before they print or change anything.
#: When one of them returns normally its gate was passed, so a person confirmed it and its
#: own output is shown unchanged; ``tests/test_wp25_agent_leaks.py`` proves each one refuses.
HUMAN_ONLY = frozenset({
    "resume", "unlock", "db repair-dangling", "receipts purge", "receipts export",
    "brokers import",
    "brokers include", "brokers add", "brokers set-contact", "subject add",
    "samples approve", "classify set", "cases close", "cases cancel-pending", "cases resume",
    "cases release-erasure", "tasks done", "tasks dismiss", "tasks letter",
    "complaint mark-filed", "learn accept", "scheduler-setup", "adchoices", "consent",
})


def is_person() -> bool:
    """The single predicate: ``BR_AGENT`` unset and a person can be at the keyboard."""
    return not os.environ.get("BR_AGENT") and safety.person_possible()


def _home_forms() -> list[str]:
    forms: set[str] = set()
    try:
        root = paths.home()
        for item in (root, root.resolve()):
            text = str(item)
            forms.update({text, text.replace("\\", "/"), text.replace("/", "\\")})
    except Exception:
        pass
    forms.discard("")
    return sorted(forms, key=len, reverse=True)


def _mask_home(text: str) -> str:
    out = str(text)
    for form in _home_forms():
        out = re.sub(re.escape(form) + r"[^\s\"'<>]*", "<home>", out, flags=re.IGNORECASE)
    return out


def scrub_text(text) -> str:
    """Mask every path under ``BR_HOME`` and every email address in one of our own messages."""
    return util.redact(_mask_home(text))


def _token(value) -> bool:
    return isinstance(value, str) and any(p.match(value) for p in _TOKENS)


def _leaf(kind: str, value):
    """Return ``(keep, value)`` for one scalar of kind *kind*."""
    if value is None:
        return True, None
    if kind == "num":
        return isinstance(value, (bool, int, float)), value
    if kind == "text":
        return isinstance(value, str), scrub_text(value) if isinstance(value, str) else None
    if kind == "listed":
        return isinstance(value, str), _mask_home(value) if isinstance(value, str) else None
    if kind == "redacted":
        return value == "<redacted>", value
    if kind == "untrusted":
        ok = (isinstance(value, str) and value.startswith("<<UNTRUSTED")
              and value.endswith("<<END UNTRUSTED>>") and len(value) <= 400)
        return ok, _mask_home(value) if ok else None
    if isinstance(value, (bool, int, float)) and kind in ("ref", "ts"):
        return False, None
    if not isinstance(value, str):
        return False, None
    pattern = {"ref": _REF, "ts": _TS, "hex": _HEX, "ver": _VER}.get(kind)
    return (pattern is not None and bool(pattern.match(value))), value


def _stats(value, key=""):
    """A code-built report: numbers, tokens, and fixed text under the warnings-type keys."""
    if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
        return True, value
    if isinstance(value, str):
        if key in _STATS_TEXT_KEYS:
            return True, scrub_text(value)
        return (True, value) if _token(value) else (False, None)
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if not isinstance(k, str) or not _REF.match(k):
                continue
            keep, shown = _stats(v, k)
            if keep:
                out[k] = shown
        return True, out
    if isinstance(value, (list, tuple)):
        out = []
        for item in value:
            keep, shown = _stats(item, key)
            if keep:
                out.append(shown)
        return True, out
    return False, None


def _apply(spec, value):
    """Rebuild *value* from *spec*; ``(False, None)`` when it does not fit."""
    if spec == "stats":
        return _stats(value)
    if isinstance(spec, str):
        return _leaf(spec, value)
    if isinstance(spec, list):
        if not isinstance(value, (list, tuple)):
            return False, None
        if not spec:
            return True, []  # an empty spec: the list is shown empty
        out = []
        for item in value:
            keep, shown = _apply(spec[0], item)
            if keep:
                out.append(shown)
        return True, out
    if isinstance(spec, dict):
        if not isinstance(value, dict):
            return False, None
        out = {}
        for key, item in value.items():
            if not isinstance(key, str):
                continue
            sub = spec.get(key)
            if sub is None and "*" in spec and _REF.match(key):
                sub = spec["*"]
            if sub is None:
                continue  # an unknown key is dropped
            if sub == "count":
                if isinstance(item, (list, tuple, dict)):
                    out[f"{key}_count"] = len(item)
                continue
            keep, shown = _apply(sub, item)
            if keep:
                out[key] = shown
        return True, out
    return False, None


def scrub(command: str, data):
    """The data a non-person may see for *command*: allowlisted fields only (else ``{}``)."""
    shown: dict = {}
    if isinstance(data, dict) and isinstance(data.get("error"), str):
        shown["error"] = scrub_text(data["error"])  # our own failure message, masked
    spec = ALLOWED_FIELDS.get(command)
    if spec is None:
        return shown
    keep, body = _apply(spec, data)
    if keep and isinstance(body, dict):
        shown.update(body)
        return shown
    return body if keep and body is not None else shown


def render_text(data, indent: int = 0) -> str:
    """Plain ``key: value`` lines for the text mode of a non-person."""
    pad = "  " * indent
    lines: list[str] = []
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(value, (dict, list)):
                lines.append(f"{pad}{key}:")
                lines.append(render_text(value, indent + 1))
            else:
                lines.append(f"{pad}{key}: {value}")
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, (dict, list)):
                lines.append(f"{pad}-")
                lines.append(render_text(item, indent + 1))
            else:
                lines.append(f"{pad}- {item}")
    else:
        lines.append(f"{pad}{data}")
    return "\n".join(line for line in lines if line != "")
