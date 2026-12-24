"""Normalisation helpers copied from the offline merge tool (WP04a).

The functions and constants here come from ``extract/tools/build_merged.py``
(D-reuse row 2, own code).  ``norm_name`` and ``domain_of_email`` are the two
new helpers this work package adds; the merge tool's space-dropping
``norm_name`` is deliberately not copied (PLAN.md WP04).

Standard library only.  This module does not touch the network or the database.
"""

from __future__ import annotations

import html
import json
import re
import unicodedata

# "European relevance" set used by the merged list, not the EU/EEA set of
# WP05/WP07.  No code uses it for either purpose (N29).
EU_CC = set(
    "AT BE BG HR CY CZ DK EE FI FR DE GR HU IE IT LV LT LU MT NL PL PT RO SK SI "
    "ES SE IS LI NO GB UK CH".split()
)

DPO_RE = re.compile(
    r"^(dpo|dpd|dsb|dataprotection|data-protection|data\.protection|"
    r"dataprotectionofficer|datenschutz|gdpr|rgpd|dsgvo|privacyofficer|iod|"
    r"tietosuoja|avg|dpo_)",
    re.I,
)

ROLE_RE = re.compile(
    r"(privacy|priv|dpo|dpd|gdpr|rgpd|dsgvo|datenschutz|dataprotection|data|"
    r"protection|legal|compliance|optout|opt-out|opt_out|unsubscribe|remove|"
    r"removal|delete|support|help|info|contact|service|care|customer|consumer|"
    r"request|rights|ccpa|team|office|admin|hello|enquir|inquir|feedback|"
    r"suppression|abuse|security|webmaster|mail|sales|marketing|list|"
    r"tietosuoja|iod|avg|kontakt|kunden|servicio|atencion|contacto|bonjour|"
    r"accueil|dsr|dsar|"
    # multilingual data-protection words (LT, SK, PT/BR, ES, IT, FR, NL, PL, NO, SE)
    r"apsauga|udajov|ochrana|encarregad|dados|lgpd|privacidad|privacidade|"
    r"protezione|donnees|datos|gegevens|ochrona|personvern|integritet|opt\.out|"
    r"publicaccess|licensing)",
    re.I,
)

PLATFORM_HOSTS = (
    "onetrust.com",
    "trustarc.com",
    "saymine.com",
    "docs.google.com",
    "forms.gle",
    "google.com",
    "jotform.com",
    "typeform.com",
    "zendesk.com",
    "transcend.io",
    "ketch.com",
    "osano.com",
    "securiti.ai",
    "datagrail.io",
    "truyo.com",
    "privacy-center.org",
    "hsforms.com",
    "formstack.com",
    "mydatarequest.com",
    "wirewheel.io",
    "cookiebot.com",
    "privado.ai",
    "didomi.io",
)

SECOND_LEVEL = {"co", "com", "org", "net", "ac", "gov", "ltd", "plc", "me", "or", "ne", "gv", "edu"}


def host_of(u):
    """Return the lower-cased host of a URL or domain, or ``None``."""
    if not u:
        return None
    u = u.strip().strip(";,. ")
    if not re.match(r"^[a-z]+://", u, re.I):
        if " " in u or "." not in u:
            return None
        u = "https://" + u
    m = re.match(r"^[a-z]+://([^/:?#\s]+)", u, re.I)
    if not m:
        return None
    h = m.group(1).lower().rstrip(".")
    return h[4:] if h.startswith("www.") else h


def registrable(h):
    """Approximate registrable domain (no public-suffix list available offline)."""
    if not h:
        return None
    parts = h.split(".")
    if len(parts) >= 3 and parts[-2] in SECOND_LEVEL and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else h


def is_platform(h):
    """True when *h* is a form/privacy platform host (or a subdomain of one)."""
    return bool(h) and any(h == p or h.endswith("." + p) for p in PLATFORM_HOSTS)


def looks_personal(email, strict):
    """True when the mailbox looks like a named person's rather than a role."""
    local = email.split("@")[0].lower()
    if ROLE_RE.search(local):
        return False
    if strict:  # source harvested by spider/Clearbit: only role mailboxes are trusted
        return True
    return bool(re.fullmatch(r"[a-z]{2,}[._-][a-z]{2,}", local))  # first.last pattern


def norm_name(s):
    """Case-fold, strip accents, drop non-alphanumerics and collapse spaces."""
    text = unicodedata.normalize("NFKD", (s or "").casefold())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def domain_of_email(addr):
    """Return the lower-cased registrable domain of the part after ``@``."""
    if not addr:
        return ""
    text = addr.strip()
    if "@" not in text:
        return ""
    host = text.rsplit("@", 1)[1].strip().lower().rstrip(".")
    return registrable(host) or ""


class ParseError(ValueError):
    """R42: an upstream list that cannot be parsed.  The message is our own words, the list's label and a line number;
    never the upstream text itself (``refresh`` puts it into a warning that an agent reads)."""


class MiniYaml:
    """Strict line parser for the flat YAML shape of delistd data files (PyYAML not installed)."""

    @staticmethod
    def scalar(v):
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] == "'":
            return v[1:-1].replace("''", "'")
        if len(v) >= 2 and v[0] == v[-1] == '"':
            return json.loads(v)
        if v.startswith("[") and v.endswith("]"):
            return [MiniYaml.scalar(x) for x in v[1:-1].split(",") if x.strip()]
        return v

    @staticmethod
    def load(path):
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        try:
            return MiniYaml.loads(text, path)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None

    @staticmethod
    def loads(text, label="<text>"):
        """Parse YAML *text*; raise ``ParseError`` (a ``ValueError``) naming *label* and the line NUMBER on bad input.

        R42: the line itself is never in the message (before R42 it was, and ``refresh`` handed it to an agent); a bad
        quoted scalar (``json.loads`` in ``scalar``) is reported the same way, by its line number."""
        lines = text.splitlines()
        state = {"n": 0}
        try:
            return MiniYaml._loads(lines, label, state)
        except ParseError:
            raise
        except ValueError:
            raise ParseError(f"{label}: unparsed line {state['n']}") from None

    @staticmethod
    def _loads(lines, label, state):
        out, top, cur, lastkey, item_indent, fold = {}, None, None, None, None, None
        for n, line in enumerate(lines, 1):
            state["n"] = n
            s = line.rstrip("\r\n")
            if not s.strip() or s.lstrip().startswith("#"):
                continue
            ind = len(s) - len(s.lstrip(" "))
            body = s.strip()
            if fold is not None and ind > fold:
                cur[lastkey] = (cur[lastkey] + " " + body).strip()
                continue
            fold = None
            if ind == 0:
                top = body.rstrip(":")
                out[top] = []
                continue
            if (
                body.startswith("- ")
                and (item_indent is None or ind == item_indent)
                and re.match(r"- [a-z_]+:", body)
            ):
                item_indent = ind
                cur = {"_line": n}
                out[top].append(cur)
                body = body[2:]
                ind += 2
            elif body.startswith("- ") and cur is not None and ind > item_indent:
                if not isinstance(cur.get(lastkey), list):
                    cur[lastkey] = []
                cur[lastkey].append(MiniYaml.scalar(body[2:]))
                continue
            m = re.match(r"([a-z_]+):(.*)$", body)
            if not m or cur is None:
                raise ParseError(f"{label}: unparsed line {n}")  # R42: the line number, never the line
            k, v = m.group(1), m.group(2)
            lastkey = k
            if v.strip() in (">-", ">", "|", "|-"):
                fold = ind
                cur[k] = ""
                continue
            cur[k] = MiniYaml.scalar(v) if v.strip() else None
        return out


# ---------------------------------------------------------------------------
# Upstream list parsers (WP17a)
#
# ``records_from_delistd`` and ``records_from_fck`` follow ``load_delistd`` and
# ``load_fck`` of ``extract/tools/build_merged.py`` but take text, not a path,
# and return the seed record shape of WP04 (``tools/build_seed.py``).  Contacts
# come back ``quarantined`` with ``source = "upstream:<id>"``: the refresh
# (WP17b) decides what a contact becomes, and a parser never makes one active.
# ---------------------------------------------------------------------------

EU_TLD = {c.lower() for c in EU_CC} | {"eu"}
TLD_TO_CC = {c.lower(): c for c in EU_CC}
TLD_TO_CC.update({"uk": "GB", "eu": None})
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
FREE_MAIL = ("gmail.com", "outlook.com", "yahoo.com", "hotmail.com")
EXCLUDED_CATEGORIES = {"device-id-only"}


def _language_for(country):
    """Seed language for a country code (PLAN.md WP04)."""
    if country in ("PT", "BR"):
        return "pt"
    if country == "ES":
        return "es"
    if country in ("FR", "LU", "BE"):
        return "fr"
    if country in ("DE", "AT", "LI", "CH"):
        return "de"
    if country == "IT":
        return "it"
    if country == "NL":
        return "nl"
    return "en"


def _eu_from(countries, hosts, emails):
    """Same signals as ``eu_from`` in the merge tool, without its free-text step."""
    cs = [c.upper() for c in countries if c]
    hit = [c for c in cs if c in EU_CC]
    if hit:
        return "true", f"country code(s) {','.join(sorted(set(hit)))}"
    for h in hosts:
        t = (h or "").rsplit(".", 1)[-1]
        if t in EU_TLD:
            return "true", f"domain {h} has EU/EEA/UK/CH TLD .{t}"
    for e in emails:
        t = e.rsplit(".", 1)[-1].lower()
        if t in EU_TLD:
            return "true", f"email domain of {e} has .{t}"
    if cs:
        return "false", f"country code(s) {','.join(sorted(set(cs)))} only"
    return "unknown", "no country, EU domain or EU email"


def _scope_of(eu, categories):
    value, reason = eu
    if value == "true":
        if categories and all(c in EXCLUDED_CATEGORIES for c in categories):
            return "excluded", reason
        return "in_scope", reason
    if value == "unknown":
        return "unknown_scope", reason
    return "out_of_scope", reason


def _upstream_record(upstream, name, website, emails, form, countries, categories, eu, source, dead=()):
    """Build one seed-shaped record; ``dead`` addresses become ``dead_candidate`` contacts."""
    name = html.unescape((name or "").strip())
    good, dead_found = [], []
    for e in emails:
        e = (e or "").strip().strip(".").lower()
        if not EMAIL_RE.fullmatch(e) or looks_personal(e, False):
            continue
        (dead_found if e in dead else good).append(e)
    good = list(dict.fromkeys(good))
    dpo = [e for e in good if DPO_RE.match(e.split("@")[0])]
    priv = [e for e in good if e not in dpo]

    form = (form or "").strip()
    form_url = form if re.match(r"^https?://", form) else None
    form_host = host_of(form_url) if form_url else None
    domains = [h for h in [host_of(website)] if h]
    if form_host and not is_platform(form_host):
        domains.append(form_host)
    domains += [e.split("@")[1] for e in good + dead_found if not e.endswith(FREE_MAIL)]
    domains = list(dict.fromkeys(registrable(h) for h in domains if h))

    real_cc = [c.upper() for c in countries if c]
    country = real_cc[0].replace("UK", "GB") if len(set(real_cc)) == 1 else None
    categories = [c for c in categories if c]
    if eu is None:
        eu = _eu_from(countries, domains, good + dead_found)
    scope, scope_reason = _scope_of(eu, categories)

    def contact(kind, value, status="quarantined"):
        offdomain = False
        if "@" in value:
            dom = domain_of_email(value)
            offdomain = bool(is_platform(dom) or dom not in domains)
        return {
            "kind": kind,
            "value": value,
            "status": status,
            "source": f"upstream:{upstream}",
            "licence": "MIT",
            "offdomain": offdomain,
            "shared_with": [],
        }

    contacts = []
    if priv:
        contacts.append(contact("privacy_email", priv[0]))
    if dpo:
        contacts.append(contact("dpo_email", dpo[0]))
    contacts += [contact("privacy_email", e, "dead_candidate") for e in dead_found]
    if form_url:
        contacts.append(contact("form_url", form_url))
    return {
        "id": None,
        "name": name,
        "domains": domains,
        "country": country,
        "scope": scope,
        "scope_reason": scope_reason,
        "categories": categories,
        "language": _language_for(country),
        "contacts": contacts,
        "sources": [source],
        "dropped_touched": False,
    }


def _assign_ids(records, preferred):
    """Set ``id``: the upstream id, else ``d-<domain>``, else ``n-<name>``; ``-2``, ``-3`` on collision."""
    seen = set()
    for record, wanted in zip(records, preferred):
        base = wanted
        if not base and record["domains"]:
            base = "d-" + record["domains"][0].replace(".", "-")
        if not base:
            base = "n-" + norm_name(record["name"]).replace(" ", "-")
        new, n = base, 1
        while new in seen:
            n += 1
            new = f"{base}-{n}"
        seen.add(new)
        record["id"] = new
    return records


def records_from_delistd(text):
    """Parse delistd ``brokers.yaml`` text into seed-shaped records."""
    data = MiniYaml.loads(text, "delistd brokers.yaml").get("brokers") or []
    out, ids = [], []
    for r in data:
        if not (r.get("name") or "").strip():
            continue
        cs = r.get("countries") or []
        if not isinstance(cs, list):
            cs = [cs]
        region = r.get("region")
        if region == "eu" or {c.upper() for c in cs} & EU_CC:
            eu = ("true", "delistd region=eu" if region == "eu" else f"delistd countries {cs}")
        elif region == "global":
            eu = ("unknown", "delistd region=global (serves everyone; EU establishment not stated)")
        else:
            eu = ("false", f"delistd region={region}")
        source = {
            "repo": "delistd",
            "path": f"data/brokers.yaml:{r['_line']}",
            "licence": "MIT",
            "verified": False,
            "researched": r.get("researched"),
        }
        out.append(
            _upstream_record(
                "delistd", r.get("name"), r.get("website"), [r.get("email") or ""],
                r.get("opt_out_url"), cs, [r.get("category")], eu, source,
            )
        )
        ids.append(r.get("id"))
    return _assign_ids(out, ids)


def records_from_fck(text):
    """Parse f-ck ``more_brokers.json`` text into seed-shaped records."""
    try:
        data = json.loads(text)
    except ValueError as exc:  # R42: where, never what (json.JSONDecodeError carries the position)
        raise ParseError(f"f-ck more_brokers.json: not valid JSON at line {getattr(exc, 'lineno', '?')}, "
                         f"column {getattr(exc, 'colno', '?')}") from None
    if not isinstance(data, dict) or not isinstance(data.get("brokers"), list):
        raise ParseError("f-ck more_brokers.json: no 'brokers' list")
    dead = {k.lower() for k in (data.get("dead") or {}) if "@" in k}
    out = []
    for i, r in enumerate(data["brokers"]):
        if not isinstance(r, dict) or not (r.get("name") or "").strip():
            continue
        only = [str(o).lower() for o in r.get("only") or []]
        cs = [{"uk": "GB", "switzerland": "CH"}.get(o, "") for o in only]
        tld = (host_of(r.get("website")) or "").rsplit(".", 1)[-1]
        if TLD_TO_CC.get(tld):
            cs.append(TLD_TO_CC[tld])
        eu = ("true", f"f-ck 'only' = {only}") if set(only) & {"eu", "uk", "switzerland"} else None
        source = {
            "repo": "f-ck_data_brokers",
            "path": f"src/fuck_data_brokers/data/more_brokers.json#brokers[{i}]",
            "licence": "MIT",
            "verified": None,
            "researched": None,
        }
        out.append(
            _upstream_record(
                "f-ck", r.get("name"), r.get("website"), [r.get("email") or ""],
                r.get("rights_url"), [c for c in cs if c],
                ["business" if r.get("business") else "broker"], eu, source, dead,
            )
        )
    return _assign_ids(out, [None] * len(out))
