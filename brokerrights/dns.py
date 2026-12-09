"""MX liveness check over DNS-over-HTTPS (WP16b).

Only broker domain names are sent, through ``netfetch`` (the one HTTP client).
It never contacts a broker's own mail server.
"""

from __future__ import annotations

import urllib.parse

from . import netfetch

DEFAULT_RESOLVERS = ("https://cloudflare-dns.com/dns-query", "https://dns.google/resolve")

_TYPE_NUMBER = {"MX": 15, "A": 1, "AAAA": 28}
_HEADERS = {"accept": "application/dns-json"}


def _query(resolver: str, domain: str, rtype: str) -> tuple[int, bool]:
    """Return ``(Status, has an answer of rtype)``; raise ``FetchError`` on a network error."""
    sep = "&" if "?" in resolver else "?"
    url = resolver + sep + urllib.parse.urlencode({"name": domain, "type": rtype})
    data = netfetch.get_json(url, headers=_HEADERS)
    status = data.get("Status")
    if not isinstance(status, int):
        raise netfetch.FetchError("resolver answer has no Status")
    answers = data.get("Answer")
    found = isinstance(answers, list) and any(
        isinstance(a, dict) and a.get("type") == _TYPE_NUMBER[rtype] for a in answers)
    return status, found


def _one_resolver(resolver: str, domain: str) -> str:
    """``ok``, ``fail`` (NXDOMAIN, or no MX and no address) or ``error`` for one resolver."""
    try:
        status, found = _query(resolver, domain, "MX")
        if status == 3:
            return "fail"
        if status != 0:
            return "error"
        if found:
            return "ok"
        for rtype in ("A", "AAAA"):  # RFC 5321 implicit MX
            status, found = _query(resolver, domain, rtype)
            if status == 0 and found:
                return "ok"
            if status not in (0, 3):
                return "error"
        return "fail"
    except netfetch.FetchError:
        return "error"


def mx_status(domain: str, *, resolvers: tuple = DEFAULT_RESOLVERS) -> str:
    """Return ``ok``, ``fail`` or ``error`` for *domain*.

    ``ok`` if any resolver finds an MX (or an A/AAAA record); ``fail`` only if
    every resolver says NXDOMAIN or no MX/A; otherwise ``error``, which never
    counts as ``fail``.
    """
    results = [_one_resolver(r, domain) for r in resolvers]
    if "ok" in results:
        return "ok"
    if results and all(r == "fail" for r in results):
        return "fail"
    return "error"
