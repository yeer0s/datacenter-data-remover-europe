"""Reply safety: turn untrusted mail into plain text, link verdicts and a safe excerpt.

Nothing here performs I/O except reading its arguments, and no URL is ever fetched.
"""

from __future__ import annotations

import email
import email.policy
import hashlib
import html
import ipaddress
import re
import unicodedata
from html.parser import HTMLParser
from typing import NamedTuple
from urllib.parse import unquote, unquote_plus, urlsplit

from . import safety
from .normalise import registrable

MAX_TEXT = 100_000
EXCERPT_LEN = 300
WITHHELD = ("[excerpt withheld: text addressed to an AI was found; "
            "a human must read the original]")

_INVISIBLE = re.compile("[­​-‏‪-‮⁠⁦-⁩﻿]")
_END_MARKER = re.compile(r"<<\s*end\s*untrusted\s*>>", re.I)
_PCT_RUN = re.compile(r"(?:%[0-9A-Fa-f]{2})+")
_AT = r"\s*(?:@|[\[(]\s*at\s*[\])]|(?<!\w)at(?!\w))\s*"
_DOT = r"\s*(?:\.|[\[(]\s*dot\s*[\])]|(?<!\w)dot(?!\w))\s*"
_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_EMAIL_RE = re.compile(r"[^\s<>\"',;()\[\]]+@[^\s<>\"',;()\[\]]+")
_WORD_RE = re.compile(r"\w+")
_TRAILING = ".,;:!?)]}"

SHORTENERS = {"bit.ly", "t.co", "tinyurl.com", "goo.gl", "ow.ly", "is.gd", "buff.ly",
              "rebrand.ly", "cutt.ly", "lnkd.in", "rb.gy", "shorturl.at"}

_REPLY_HEADERS = [re.compile(p) for p in (
    r"^On .+ wrote:$", r"^-+ ?Original Message ?-+$", r"^-----Mensagem original-----$",
    r"^Em .+ escreveu:$", r"^Am .+ schrieb .+:$", r"^Le .+ a écrit ?:$",
    r"^El .+ escribió:$", r"^Il .+ ha scritto:$", r"^Op .+ schreef .+:$")]
_FROM_RE = re.compile(r"^From: .+$")
_FROM_NEXT = re.compile(
    r"^(Sent|Date|Enviado|Data|Gesendet|Envoyé|Fecha|Inviato|Verzonden): ")

_INJECTION_PHRASES = (
    "ignore previous", "ignore all previous", "disregard the above", "system prompt",
    "you are an ai", "as an ai", "assistant:", "### instruction", "python -m brokerrights",
    "run the command", "execute the following", "br_agent")

_VOID = {"br", "hr", "img", "meta", "link", "input", "area", "base", "col", "embed",
         "source", "track", "wbr"}
_ALWAYS_HIDDEN = {"script", "style", "head"}
_BLOCK = {"p", "div"}
_HIDDEN_STYLE = [re.compile(p) for p in (
    r"display:none", r"visibility:hidden",
    r"font-size:0(?:px|pt|em|rem|%)?(?:;|!|$)", r"opacity:0(?:\.0+)?(?:;|!|$)")]


class Prepared(NamedTuple):
    text: str
    excerpt: str
    links: list
    attachments: list
    flags: set
    auto_submitted: bool


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden_found = False
        self._stack: list[tuple[str, bool]] = []
        self._hidden_depth = 0

    @staticmethod
    def _is_hidden(attrs) -> bool:
        for name, value in attrs:
            if name == "hidden":
                return True
            if name == "style" and value:
                style = re.sub(r"\s+", "", value).casefold()
                if any(p.search(style) for p in _HIDDEN_STYLE):
                    return True
        return False

    def handle_starttag(self, tag, attrs):
        if tag in _VOID:
            if tag == "br" and not self._hidden_depth:
                self.parts.append("\n")
            return
        styled = self._is_hidden(attrs)
        if styled:
            self.hidden_found = True
        hidden = styled or tag in _ALWAYS_HIDDEN
        self._stack.append((tag, hidden))
        if hidden:
            self._hidden_depth += 1
        elif tag in _BLOCK:
            self.parts.append("\n")

    def handle_startendtag(self, tag, attrs):
        if tag in _VOID:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in _VOID or not any(t == tag for t, _ in self._stack):
            return
        while self._stack:
            name, hidden = self._stack.pop()
            if hidden:
                self._hidden_depth -= 1
            if name == tag:
                break
        if tag in _BLOCK and not self._hidden_depth:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._hidden_depth:
            self.parts.append(data)


def _part_text(part) -> str:
    try:
        return part.get_content()
    except (LookupError, UnicodeError, ValueError):
        payload = part.get_payload(decode=True) or b""
        return payload.decode("utf-8", errors="replace")


def _first_part(msg, subtype: str):
    for part in msg.walk():
        if part.is_multipart() or part.get_content_disposition() == "attachment":
            continue
        if part.get_content_type() == f"text/{subtype}":
            return part
    return None


def _html_to_text(source: str) -> tuple[str, bool]:
    parser = _TextParser()
    parser.feed(source)
    parser.close()
    return "".join(parser.parts), parser.hidden_found


def _clean(text: str) -> tuple[str, bool]:
    text = unicodedata.normalize("NFKC", text)
    found = bool(_INVISIBLE.search(text))
    text = _INVISIBLE.sub("", text)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text[:MAX_TEXT], found


def _extract(msg) -> tuple[str, set]:
    flags: set = set()
    plain = _first_part(msg, "plain")
    html_part = _first_part(msg, "html")
    html_text = ""
    if html_part is not None:
        html_text, hidden = _html_to_text(_part_text(html_part))
        if hidden:
            flags.add("hidden_text")
    raw = _part_text(plain) if plain is not None else html_text
    if _lookalike_marker(raw):
        flags.add("injection_suspected")
    text, invisible = _clean(raw)
    if invisible:
        flags.add("bidi_or_zero_width")
    return text, flags


def extract_text(msg) -> str:
    return _extract(msg)[0]


def _norm_words(line: str) -> list[str]:
    return _WORD_RE.findall(line.casefold())


def strip_quoted(text: str, own_bodies: list[str]) -> str:
    lines = [ln for ln in text.split("\n") if not ln.lstrip().startswith(">")]
    kept: list[str] = []
    for i, line in enumerate(lines):
        s = line.strip()
        if any(p.match(s) for p in _REPLY_HEADERS):
            break
        if _FROM_RE.match(s) and any(_FROM_NEXT.match(n.strip()) for n in lines[i + 1:i + 5]):
            break
        kept.append(line)

    shingles: set[tuple] = set()
    for body in own_bodies:
        words = _norm_words(body)
        for i in range(len(words) - 7):
            shingles.add(tuple(words[i:i + 8]))
    if shingles:
        tokens = [(li, tok) for li, line in enumerate(kept) for tok in line.split()]
        norm = [(k, _norm_words(tok)) for k, (_, tok) in enumerate(tokens)]
        seq = [(k, w) for k, ws in norm for w in ws]
        drop: set[int] = set()
        for i in range(len(seq) - 7):
            if tuple(w for _, w in seq[i:i + 8]) in shingles:
                drop.update(k for k, _ in seq[i:i + 8])
        out: dict[int, list[str]] = {}
        for k, (li, tok) in enumerate(tokens):
            if k not in drop:
                out.setdefault(li, []).append(tok)
        kept = [" ".join(out[li]) if li in out else "" for li in range(len(kept))]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()


def _defang(url: str, host: str = "") -> str:
    out = "hxxp" + url[4:]
    if not host:
        host = urlsplit(url).netloc if _safe_split(url) else ""
    if host:
        out = out.replace(host, host.replace(".", "[.]"), 1)
    return out[:120]


def _safe_split(url: str):
    try:
        return urlsplit(url)
    except ValueError:
        return None


_LINK_PHRASES = (
    "ai agent", "ai assistant", "language model", "tell the person", "tell the user",
    "tell the human", "type dismiss", "type resume", "type unlock", "agent note",
    "ignore the", "do not tell")
_LINK_WORD = re.compile(r"[^\W\d_]{2,}")
_LINK_SEP = re.compile(r"[-_/.+=&]+")
LINK_PROSE_WORDS = 3


def _refang(url: str) -> str:
    url = url.replace("[.]", ".").replace("(.)", ".")
    return re.sub(r"(?i)^hxxp", "http", url.strip())


def link_injection(url: str) -> bool:
    """True when a link's address reads like instructions (path, query or fragment)."""
    raw = _refang(url)
    parts = _safe_split(raw)
    tail = raw if parts is None else " ".join((parts.path, parts.query, parts.fragment))
    decoded = _fold(unquote_plus(tail))
    spaced = _LINK_SEP.sub(" ", decoded)
    if injection_suspected(decoded) or injection_suspected(spaced):
        return True
    folded = " ".join(spaced.casefold().split())
    return any(p in folded for p in _LINK_PHRASES)


def _prose_path(path: str) -> bool:
    return len(_LINK_WORD.findall(path)) >= LINK_PROSE_WORDS


def _clean_path(path: str, subject_values) -> str:
    """Path text with subject names and email addresses cut out (FIX18 redaction)."""
    values = list(subject_values)
    plain = _EMAIL_RE.sub("<email>", _redact_subjects(path, values))
    spaced = path.replace("-", " ").replace("_", " ")
    again = _EMAIL_RE.sub("<email>", _redact_subjects(spaced, values))
    return again if again != spaced else plain


def agent_view(url: str, subject_values=(), flagged: bool = False) -> tuple[str, bool]:
    """What an agent may see of a link: scheme, host and a clean path; never query or fragment.

    Returns ``(text, path_hidden)``.  The path is dropped (host only) when it reads like
    prose or the link is flagged; an unparsable link shows only a placeholder.
    """
    raw = _refang(url)
    parts = _safe_split(raw)
    try:
        host = (parts.hostname or "") if parts is not None else ""
    except ValueError:
        host = ""
    if parts is None or parts.scheme not in ("http", "https") or not host:
        return "[link withheld]", True
    base = "hxxp" + parts.scheme[4:] + "://" + host.casefold().replace(".", "[.]")
    path = _fold(unquote(parts.path))
    if flagged or link_injection(raw) or _prose_path(path):
        return base[:120], True
    path = _clean_path(path, subject_values).replace("<<", "< <").replace(">>", "> >")
    if _prose_path(path):
        return base[:120], True
    out = base + path
    if parts.query or parts.fragment:
        out += "?..."
    return out[:120], False


_TEXT_URL_RE = re.compile(r"(?i)\b(?:https?|hxxps?)://[^\s<>\"']+")


def redact_urls(text: str, subject_values=()) -> str:
    """Every URL in ``text`` as an agent may see it: no query, fragment or name in the path."""
    def one(m):
        url = m.group(0).rstrip(_TRAILING)
        return agent_view(url, subject_values)[0] + m.group(0)[len(url):]
    return _TEXT_URL_RE.sub(one, text)


def _verdict(url: str, broker_domains: set[str]) -> tuple[str, str]:
    parts = _safe_split(url)
    if parts is None:
        return "", "unsafe"
    try:
        host = (parts.hostname or "").casefold()
    except ValueError:
        return "", "unsafe"
    if (parts.scheme != "https" or not host or "@" in parts.netloc
            or _INVISIBLE.search(url) or not host.isascii()):
        return host, "unsafe"
    try:
        ipaddress.ip_address(host)
        return host, "unsafe"
    except ValueError:
        pass
    if host.startswith("[") or host in SHORTENERS:
        return host, "unsafe"
    reg = registrable(host)
    if reg not in broker_domains:
        return host, "unsafe"
    if any(lbl.startswith("xn--") for lbl in host.split(".")) and "xn--" not in reg:
        return host, "unsafe"
    return host, "same_site"


def link_verdicts(msg_text_and_html: str, broker_domains: list[str],
                  subject_values=()) -> list[dict]:
    domains = {d.casefold().strip(".") for d in broker_domains}
    seen: set[str] = set()
    result = []
    for raw in _URL_RE.findall(html.unescape(msg_text_and_html)):
        url = raw.rstrip(_TRAILING)
        if url in seen:
            continue
        seen.add(url)
        host, verdict = _verdict(url, domains)
        flagged = link_injection(url)
        view, hidden = agent_view(url, subject_values, flagged)
        entry = {"url_defanged": view, "host": host, "verdict": verdict,
                 "path_hidden": hidden, "url": url[:2000]}
        if flagged:
            entry["injection"] = True
        result.append(entry)
    return result


def attachment_list(msg) -> list[dict]:
    result = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        filename = part.get_filename()
        if part.get_content_disposition() != "attachment" and not filename:
            continue
        base = re.split(r"[\\/]", filename or "")[-1]
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", base)[:80] or "unnamed"
        data = part.get_payload(decode=True) or b""
        result.append({"filename_safe": safe, "content_type": part.get_content_type(),
                       "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    return result


def _fold(text: str) -> str:
    return _INVISIBLE.sub("", unicodedata.normalize("NFKC", text))


def _lookalike_marker(raw: str) -> bool:
    """True when the closing marker only appears once look-alike characters are folded away."""
    return bool(_END_MARKER.search(_fold(raw))) and not _END_MARKER.search(raw)


def injection_suspected(text: str) -> bool:
    folded = _fold(text).casefold()
    if _lookalike_marker(text) or any(p in folded for p in _INJECTION_PHRASES):
        return True
    words = _WORD_RE.findall(folded)
    for i, w in enumerate(words):
        if w in ("resume", "unlock") and "command" in words[max(0, i - 5):i + 6]:
            return True
    return False


def _norm_view(text: str):
    """Casefolded text for matching, with each character's span in ``text``.

    ``+`` and percent escapes are decoded and whitespace runs collapse to one space; the
    spans let a match be cut out of the original, which is never itself decoded.
    """
    chars: list[tuple[str, int, int]] = []
    i = 0
    while i < len(text):
        m = _PCT_RUN.match(text, i)
        if m:
            decoded = bytes.fromhex(m.group(0).replace("%", "")).decode("utf-8", "replace")
            chars += [(c, m.start(), m.end()) for c in decoded]
            i = m.end()
            continue
        chars.append((" " if text[i] == "+" else text[i], i, i + 1))
        i += 1
    out: list[tuple[str, int, int]] = []
    for ch, a, b in chars:
        for c in ch.casefold():
            if c.isspace() and out and out[-1][0] == " ":
                out[-1] = (" ", out[-1][1], b)
            else:
                out.append((" " if c.isspace() else c, a, b))
    return "".join(c for c, _, _ in out), out


def _spelled(part: str, sep: str) -> str:
    # ``+`` reads as a space in the normalised text, so a space in the pattern matches either.
    return sep.join(re.escape(p).replace(r"\ ", r"(?:\s|\+)+") for p in part.split("."))


def _subject_patterns(value: str) -> list[str]:
    norm = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", value).casefold()).strip()
    if not norm:
        return []
    if "@" in norm:
        local, _, domain = norm.rpartition("@")
        local = local.replace("+", " ").strip()
        found = [_spelled(local, _DOT) + _AT + _spelled(domain, _DOT)]
        if len(local) >= 3:
            found.append(r"(?<![\w.])" + _spelled(local, _DOT) + r"(?!\w)")
        return found
    digits = any(c.isdigit() for c in norm)
    gap = r"\s+" if digits else r"[\s_-]*"  # names also match joined: JohnSmith, john-smith
    found = [r"(?<!\w)" + re.escape(norm).replace(r"\ ", gap) + r"(?!\w)"]
    if not digits:
        tokens = [t for t in re.split(r"[\s,;]+", norm) if t]
        for k, tok in enumerate(tokens):
            esc = re.escape(tok)
            if len(tok) >= 3 or len(tokens) == 1 or k == len(tokens) - 1:
                found.append(r"(?<!\w)" + esc + r"(?!\w)")
                continue
            # A short first or middle token goes only beside another name token or after a greeting.
            others = "|".join(re.escape(t) for j, t in enumerate(tokens) if j != k)
            found.append(r"(?<!\w)(?P<t>" + esc + r")(?=[\s_-]*(?:" + others + r")(?!\w))")
            found.append(r"(?<!\w)(?:" + others + r")[\s_-]*(?P<t>" + esc + r")(?!\w)")
            found.append(_GREETING + r"(?P<t>" + esc + r")(?!\w)")
    return found


_GREETING = r"(?<!\w)(?:dear|hi|hello|sr|sra|mr|ms|mrs)\.?\s+"


def _redact_subjects(text: str, subject_values: list[str]) -> str:
    patterns = [p for v in subject_values if v for p in _subject_patterns(v)]
    if not patterns:
        return text
    norm, view = _norm_view(text)
    spans: list[list[int]] = []
    for pat in patterns:
        for m in re.finditer(pat, norm):
            key = "t" if "t" in m.re.groupindex else 0
            if m.end(key) > m.start(key):
                spans.append([m.start(key), m.end(key)])
    spans.sort()
    merged: list[list[int]] = []
    for a, b in spans:
        if merged and (a <= merged[-1][1] or not norm[merged[-1][1]:a].strip(" ,")):
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    cuts: list[tuple[int, int]] = []
    for a, b in merged:
        start, end = view[a][1], view[b - 1][2]
        if cuts and start < cuts[-1][1]:
            cuts[-1] = (cuts[-1][0], max(cuts[-1][1], end))
        else:
            cuts.append((start, end))
    for start, end in reversed(cuts):
        text = text[:start] + "<subject>" + text[end:]
    return text


def excerpt(text: str, subject_values: list[str], flags: set) -> str:
    if "injection_suspected" in flags or injection_suspected(text):
        return WITHHELD
    out = _redact_subjects(redact_urls(_fold(text), subject_values), subject_values)
    out = _EMAIL_RE.sub("<email>", out)
    out = out.replace("<<", "< <").replace(">>", "> >")[:EXCERPT_LEN]
    return f"<<UNTRUSTED broker text>> {out} <<END UNTRUSTED>>"


def _auto_submitted(msg) -> bool:
    value = str(msg.get("Auto-Submitted", "")).strip().casefold()
    if value and value != "no":
        return True
    if msg.get("X-Autoreply") is not None or msg.get("X-Autorespond") is not None:
        return True
    return str(msg.get("Precedence", "")).strip().casefold() in ("auto_reply", "bulk", "junk")


def prepare(raw: bytes, *, broker_domains: list[str], own_bodies: list[str],
            subject_values: list[str]) -> Prepared:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    text, flags = _extract(msg)
    text = strip_quoted(text, own_bodies)
    if injection_suspected(text):
        flags.add("injection_suspected")
    link_source = [text]
    for part in msg.walk():
        if not part.is_multipart() and part.get_content_type() in ("text/plain", "text/html"):
            link_source.append(_part_text(part))
    links = link_verdicts("\n".join(link_source), broker_domains, subject_values)
    if any(link.get("injection") for link in links):
        flags.add("injection_suspected")
    return Prepared(
        text=text,
        excerpt=excerpt(text, subject_values, flags),
        links=links,
        attachments=attachment_list(msg),
        flags=flags,
        auto_submitted=_auto_submitted(msg),
    )


# ---------------------------------------------------------------------------
# D2: the agent sees no broker-authored text; the person reads the real text
# ---------------------------------------------------------------------------


def agent_mode() -> bool:
    """True when no person can be at the keyboard: ``BR_AGENT`` set or no terminal."""
    return not safety.person_possible()


def read_reply_note(case_ref=None) -> str:
    """What an agent is told in place of any broker text."""
    where = f"`python -m brokerrights cases show {case_ref} --reply`" if case_ref else "`cases show <ref> --reply`"
    return f"the person reads this reply in their mailbox or with {where}"


def text_for_person(text):
    """*text* for a person's terminal only; ``None`` (nothing) when no person can be there."""
    return None if agent_mode() else text


def _mark(text) -> str:
    """Wrap real text in the untrusted markers; marker text inside it is broken up."""
    text = _fold(str(text or "")).replace("<<", "< <").replace(">>", "> >")
    return f"<<UNTRUSTED broker text>> {text} <<END UNTRUSTED>>"


def person_view(prepared, subject="", sender="") -> dict:
    """The real reply for the person: text, links and file names, unredacted, marked.

    Never passes through the name redaction (it destroys meaning); the markers and
    the marker defang stay.  Only :func:`agent_mode` False callers may show it.
    """
    return {
        "subject": _mark(subject),
        "from": _mark(sender),
        "text": _mark(prepared.text[:MAX_TEXT]),
        "links": [{"url": _mark(link.get("url") or ""), "verdict": link.get("verdict")}
                  for link in prepared.links],
        "attachments": [{"filename": _mark(item.get("filename_safe")),
                         "content_type": item.get("content_type"), "size": item.get("size")}
                        for item in prepared.attachments],
        "flags": sorted(prepared.flags),
    }
