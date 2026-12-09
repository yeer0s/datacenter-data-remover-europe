"""The ``adchoices`` command: the advertising-cookie opt-out at the EDAA hub.

The European Digital Advertising Alliance runs one page where a person can
switch off interest-based adverts for 54 advertising companies.  The result is
a preference cookie in the browser used for it.  It is not a GDPR erasure, and
it is not a data broker step: no broker is contacted, no ``requests`` row is
written, and nothing here counts towards caps, reports or broker statistics.

* Guided (the default): open the page, print the steps, ask the person to type
  a phrase when they are done, then store one receipt ("done by the person, not
  checked").
* ``--automated`` (opt-in): drive the person's own browser profile through an
  optional library that is imported lazily and never installed here.  Anything
  missing, locked or suspicious (a bot check) falls back to guided.

The command is started by a person only.  No other module imports it, ``auto``
and the scheduler never call it, and it refuses under ``BR_AGENT``.  The page
parsing and the classification are pure functions over plain data, so they are
tested without a browser; the browser-driving function is a thin layer on top.
"""

from __future__ import annotations

import datetime as _dt
import importlib
import json
import logging
import os
import sys
import time
import webbrowser
from html.parser import HTMLParser
from pathlib import Path

from . import db, receipts, replysafety, safety, util
from .errors import HumanGateRefused

logger = logging.getLogger(__name__)

PAGE_URL = "https://www.youronlinechoices.com/pt/your-ad-choices"
IFRAME_SELECTOR = "iframe#myiframeid"
REJECT_SELECTOR = "a#cookie_action_close_header_reject"
OPT_OUT_ALL_SELECTOR = "input#allOptOutButton"
RETRY_SELECTOR = "input#retryAllButton"

#: The receipt kind (migration 0004) and the health reminder both use this.
KIND = "adchoices_optout"
REMINDER_MONTHS = 6

PHRASE_GUIDED = "OPT-OUT DONE"
PHRASE_AUTOMATED = "OPT-OUT AUTO"
GUIDED_NOTE = "done by the person, not checked"

#: ``--browser`` value -> the Playwright ``channel`` of the installed browser.
BROWSER_CHANNELS = {"chrome": "chrome", "edge": "msedge"}

#: Printed on every run.
LIMITS = (
    "This covers interest-based adverts only.",
    "It works in this browser, on this device, only.",
    "Clearing cookies undoes it.",
    "Blocking third-party cookies can make it fail.",
    "It is not an erasure request: the GDPR letters are a separate step.",
)

GUIDED_STEPS = (
    "If the page shows a cookie banner, press the reject button (\"Rejeitar\").",
    "Press \"Desactivar todas as empresas\".",
    "Wait until the companies have turned off (up to 30 seconds).",
    "Check that no company shows an error.",
)

# Words in the status text of one company (Portuguese page, English fallback).
_FAILED = ("impossível ligar", "impossivel ligar", "tente ligar", "unable to connect",
           "falha", "failed")
_PENDING = ("a ligar", "loading", "aguarde", "collecting your status")
_OFF = ("desactivado", "opt-out cookie found")
_ON = ("nenhum cookie", "no cookie found", "activado", "active cookie found")

# Signs of a bot check: we stop and hand over to the person.
_CAPTCHA_FRAME = ("recaptcha", "hcaptcha", "captcha", "challenges.cloudflare.com", "turnstile")
_CAPTCHA_TEXT = ("captcha", "verify you are human", "verify you're human", "not a robot",
                 "are you a robot", "checking your browser", "unusual traffic",
                 "não sou um robô", "confirme que é humano", "verifique que é humano")


class Fallback(Exception):
    """Automated mode cannot continue; the message says exactly why."""


# ---------------------------------------------------------------------------
# Pure parsing and classification (no browser)
# ---------------------------------------------------------------------------


class _CompanyParser(HTMLParser):
    """Collect ``{id, name, status_text, out_checked}`` per ``div#partner_<id>``."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.companies: list[dict] = []
        self._current: dict | None = None
        self._capture: str | None = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        element_id = attributes.get("id") or ""
        classes = (attributes.get("class") or "").split()
        if tag == "div" and element_id.startswith("partner_") and element_id[8:].isdigit():
            self._current = {"id": element_id[8:], "name": "", "status_text": "",
                             "out_checked": None}
            self.companies.append(self._current)
        elif self._current is None:
            return
        elif tag == "h3" and element_id == "name":
            self._capture = "name"
        elif tag == "span" and "status" in classes:
            self._capture = "status_text"
        elif tag == "input" and element_id == "rdio_out_" + self._current["id"]:
            self._current["out_checked"] = "checked" in attributes

    def handle_endtag(self, tag):
        if tag in ("h3", "span"):
            self._capture = None

    def handle_data(self, data):
        if self._capture and self._current is not None:
            self._current[self._capture] += data


def facts_from_html(html: str) -> list[dict]:
    """The per-company facts of the hub's controls frame, from its HTML."""
    parser = _CompanyParser()
    parser.feed(html)
    parser.close()
    return [{"id": c["id"], "name": " ".join(c["name"].split()),
             "status_text": " ".join(c["status_text"].split()),
             "out_checked": c["out_checked"]} for c in parser.companies]


def _text(fact: dict) -> str:
    return str(fact.get("status_text") or "").strip().lower()


def is_pending(fact: dict) -> bool:
    """True while the company's status is empty or still being fetched."""
    text = _text(fact)
    return not text or any(word in text for word in _PENDING)


def classify(fact: dict) -> str:
    """``off``, ``still_on`` or ``problem`` for one company's final facts."""
    text = _text(fact)
    if is_pending(fact) or any(word in text for word in _FAILED):
        return "problem"
    if any(word in text for word in _OFF):
        return "off"
    if any(word in text for word in _ON):
        return "still_on"
    return "off" if fact.get("out_checked") is True else "problem"


def summarise(facts: list[dict]) -> dict:
    """Counts per class plus the names that need attention, sorted."""
    classes = [classify(fact) for fact in facts]
    return {
        "total": len(facts),
        "off": classes.count("off"),
        "still_on": classes.count("still_on"),
        "problem": classes.count("problem"),
        "attention": sorted(str(fact.get("name") or fact.get("id"))
                            for fact, cls in zip(facts, classes) if cls != "off"),
    }


def captcha_detected(frame_urls, page_text: str) -> bool:
    """True when a frame address or the page text looks like a bot check."""
    for url in frame_urls or ():
        if any(word in str(url).lower() for word in _CAPTCHA_FRAME):
            return True
    lowered = str(page_text or "").lower()
    return any(word in lowered for word in _CAPTCHA_TEXT)


def wait_for_results(read_html, *, timeout_s: float = 60.0, interval_s: float = 2.0,
                     sleep=time.sleep, clock=time.monotonic) -> list[dict]:
    """Read the frame until every company is final, or time is up.

    Final means ``off``, or a ``problem`` that is not just still loading.  Only
    the already loaded page is read; nothing is requested and no button is
    pressed.  A status that is still ``still_on`` or loading may be stale right
    after the click, so it is waited for until the (bounded) deadline.
    """
    deadline = clock() + timeout_s
    while True:
        facts = facts_from_html(read_html())
        if facts and all(classify(fact) == "off" or (classify(fact) == "problem"
                                                    and not is_pending(fact))
                         for fact in facts):
            return facts
        if clock() >= deadline:
            return facts
        sleep(interval_s)


# ---------------------------------------------------------------------------
# The browser layer (automated mode)
# ---------------------------------------------------------------------------


def _stop_on_captcha(page) -> None:
    urls = [frame.url for frame in page.frames]
    try:
        text = page.inner_text("body")
    except Exception:
        text = ""
    if captcha_detected(urls, text):
        raise Fallback("the page shows a bot check (CAPTCHA); this tool never tries to solve one")


def _drive(context, timeout_s: float) -> dict:
    """One page load, one click on the all-off button, then read the result."""
    page = context.new_page()
    wait_ms = int(timeout_s * 1000)
    page.goto(PAGE_URL, wait_until="domcontentloaded")
    banner = page.locator(REJECT_SELECTOR)
    if banner.count() and banner.first.is_visible():
        banner.first.click()
    _stop_on_captcha(page)
    frame = page.wait_for_selector(IFRAME_SELECTOR, timeout=wait_ms).content_frame()
    if frame is None:
        raise Fallback("the controls frame did not load")
    frame.wait_for_selector(OPT_OUT_ALL_SELECTOR, timeout=wait_ms)
    _stop_on_captcha(page)
    frame.click(OPT_OUT_ALL_SELECTOR)
    facts = wait_for_results(frame.content, timeout_s=timeout_s)
    _stop_on_captcha(page)
    if not facts:
        raise Fallback("the page listed no companies")
    # The page's own "Retry all failed" state is only reported, never pressed.
    return {"facts": facts, "retry_offered": bool(frame.is_visible(RETRY_SELECTOR))}


def run_automated(profile_dir, browser: str, *, import_module=importlib.import_module,
                  timeout_s: float = 60.0) -> dict:
    """Drive the person's own browser profile; raise :class:`Fallback` on any problem.

    The browser-control library (Playwright's sync API) is imported lazily, by
    name, so it stays optional.  The installed browser is used through its
    ``channel``; nothing is ever downloaded or installed.
    """
    missing = []
    channel = BROWSER_CHANNELS.get(browser)
    if channel is None:
        missing.append(f"--browser must be one of {', '.join(sorted(BROWSER_CHANNELS))}")
    if not profile_dir:
        missing.append("--profile-dir is missing (the browser profile folder you use every day)")
    elif not Path(profile_dir).expanduser().is_dir():
        missing.append(f"the profile folder does not exist: {profile_dir}")
    try:
        sync_api = import_module("playwright.sync_api")
    except ImportError:
        sync_api = None
        missing.append("the optional library 'playwright' is not installed "
                       "(this tool never installs anything)")
    if missing:
        raise Fallback("; ".join(missing))

    try:
        with sync_api.sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(Path(profile_dir).expanduser()), channel=channel, headless=False)
            try:
                return _drive(context, timeout_s)
            finally:
                context.close()
    except Fallback:
        raise
    except Exception as exc:  # the profile is locked, the browser is missing, the page changed
        raise Fallback(
            f"the {browser} browser could not be driven (a locked profile or a missing "
            f"browser is the usual cause): {util.redact(str(exc))[:200]}") from None


# ---------------------------------------------------------------------------
# Receipts, reminder and status
# ---------------------------------------------------------------------------


def last_run(conn) -> dict | None:
    """The newest ``adchoices_optout`` receipt as a small dict, or ``None``."""
    row = conn.execute(
        "SELECT seq, created_at, meta_json FROM receipts WHERE kind = ? "
        "ORDER BY seq DESC LIMIT 1", (KIND,)).fetchone()
    if row is None:
        return None
    try:
        meta = json.loads(row[2])
    except ValueError:
        meta = {}
    day = _dt.date.fromisoformat(str(row[1])[:10])
    return {"seq": int(row[0]), "date": day.isoformat(), "mode": meta.get("mode", "?"),
            "browser": meta.get("browser", "?"), "outcome": meta.get("outcome"),
            "note": meta.get("note", ""),
            "next_due": util.add_months(day, REMINDER_MONTHS).isoformat()}


def _marked_names(conn, names) -> list[str]:
    """Company names come from the page: mark each as untrusted and redact subject values."""
    values = [r[0] for r in conn.execute("SELECT full_name FROM subjects")]
    values += [r[0] for r in conn.execute("SELECT value FROM subject_identifiers")]
    return [replysafety.excerpt(str(name), values, set()) for name in names]


def _outcome_line(last: dict) -> str:
    outcome = last.get("outcome")
    if not outcome:
        return last.get("note") or "not checked"
    line = f"{outcome['off']} of {outcome['total']} companies off"
    if outcome["attention"]:
        line += "; still on or with a problem: " + ", ".join(outcome["attention"])
    return line


def _say(args):
    """``print`` to stdout, or to stderr when ``--json`` keeps stdout for the envelope."""
    if getattr(args, "json", False):
        return lambda *text: print(*text, file=sys.stderr)
    return print


def _refuse_agent() -> None:
    """Refuse before any browser is opened; the typed phrase comes later."""
    if os.environ.get("BR_AGENT"):
        raise HumanGateRefused(safety.PERSON_ONLY_MESSAGE)


def cmd_adchoices(args) -> dict:
    """Guided by default; ``--automated`` drives the person's own browser profile."""
    _refuse_agent()
    safety.refuse_unless_person_possible("adchoices")
    say = _say(args)
    mode = "automated" if args.automated else "guided"
    meta: dict = {"date": util.today_local().isoformat(), "browser": "default"}
    fallback = ""
    result = None

    if mode == "automated":
        safety.require_human("advertising opt-out, automated", PHRASE_AUTOMATED)
        try:
            result = run_automated(args.profile_dir, args.browser)
        except Fallback as exc:
            fallback = str(exc)
            mode = "guided"
            say(f"Automated mode is not possible: {fallback}")
            say("Nothing was installed. Falling back to guided mode.")
        else:
            meta["browser"] = args.browser

    if result is not None:
        outcome = summarise(result["facts"])
        outcome["retry_offered"] = result["retry_offered"]
        meta["outcome"] = outcome
        say(f"Result: {outcome['off']} of {outcome['total']} companies are off.")
        for label in ("still_on", "problem"):
            if outcome[label]:
                say(f"  {outcome[label]} {label.replace('_', ' ')}: see the list below.")
        if outcome["attention"]:
            say("  Needs a look: " + ", ".join(
                replysafety.excerpt(name, [], set()) for name in outcome["attention"]))
        if outcome["retry_offered"]:
            say("  The page offers \"Retry all failed\"; this tool did not press it.")
    else:
        webbrowser.open(PAGE_URL)
        say(f"Opened {PAGE_URL} in your browser. Do these steps there:")
        for number, step in enumerate(GUIDED_STEPS, 1):
            say(f"  {number}. {step}")
        safety.require_human("advertising opt-out, guided", PHRASE_GUIDED)
        meta["note"] = GUIDED_NOTE
    meta["mode"] = mode
    if fallback:
        meta["fallback_reason"] = fallback

    conn = db.connect()
    try:
        db.migrate(conn)
        seq = receipts.store(conn, KIND, None, meta)
        last = last_run(conn)
    finally:
        conn.close()

    for line in LIMITS:
        say(line)
    say(f"Receipt {seq} stored. Run this again by {last['next_due']}.")
    data = {"mode": mode, "browser": meta["browser"], "receipt_seq": seq,
            "next_due": last["next_due"], "limits": list(LIMITS)}
    if "outcome" in meta:
        data["outcome"] = meta["outcome"]
    if fallback:
        data["fallback_reason"] = fallback
    return data


def cmd_status(args) -> dict:
    """Print the last run and the date six months later (read-only)."""
    conn = db.connect()
    try:
        db.migrate(conn)
        last = last_run(conn)
        if last is not None and last.get("outcome"):
            outcome = dict(last["outcome"])
            outcome["attention"] = _marked_names(conn, outcome.get("attention") or [])
            last["outcome"] = outcome
    finally:
        conn.close()
    say = _say(args)
    if last is None:
        say("The advertising opt-out was never run. Run `adchoices` in a terminal when you want it.")
        return {"last": None, "next_due": None, "due": False}
    due = util.today_local() > _dt.date.fromisoformat(last["next_due"])
    say(f"Last run: {last['date']}, mode {last['mode']}, {_outcome_line(last)}")
    say(f"Run it again by {last['next_due']}" + (" (overdue)." if due else "."))
    for line in LIMITS:
        say(line)
    return {"last": last, "next_due": last["next_due"], "due": due}


def register(subparsers) -> None:
    """Register ``adchoices`` and ``adchoices status``."""
    from . import cli

    common = cli.common_parser()
    parser = subparsers.add_parser(
        "adchoices", help="advertising-cookie opt-out at the EDAA hub (human only)",
        parents=[common])
    parser.add_argument("--automated", action="store_true",
                        help="drive your own browser profile instead of guiding you")
    parser.add_argument("--profile-dir", metavar="DIR", default=None,
                        help="your browser profile folder (automated mode)")
    parser.add_argument("--browser", choices=sorted(BROWSER_CHANNELS), default="chrome",
                        help="the installed browser to drive (automated mode)")
    parser.set_defaults(func=cmd_adchoices, command="adchoices")
    sub = parser.add_subparsers(dest="adchoices_command", metavar="SUBCOMMAND")
    status = sub.add_parser("status", help="show the last run and when to repeat it",
                            parents=[common])
    status.set_defaults(func=cmd_status, command="adchoices status")


__all__ = ["KIND", "classify", "facts_from_html", "last_run", "register", "run_automated",
           "summarise"]
