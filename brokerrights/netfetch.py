"""The only HTTP client in the code base: HTTPS GET with a size cap (WP16a).

No cookies, no proxies, a fixed ``User-Agent`` without contact details, and no
redirect to another host.  ``http://127.0.0.1`` is allowed only in test mode.
"""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.parse
import urllib.request

from . import __version__, util
from .errors import BrError

USER_AGENT = f"brokerrights/{__version__}"
_LOCAL_HOST = "127.0.0.1"


class FetchError(BrError):
    """The request was refused or failed (bad scheme, redirect, size, network)."""


def _check_url(url: str) -> urllib.parse.SplitResult:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https" and parts.hostname:
        return parts
    if parts.scheme == "http" and parts.hostname == _LOCAL_HOST and util.test_mode():
        return parts
    raise FetchError("only https URLs are fetched")


class _SameHostRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old = urllib.parse.urlsplit(req.full_url)
        new = _check_url(urllib.parse.urljoin(req.full_url, newurl))
        if (new.hostname, new.port) != (old.hostname, old.port):
            raise FetchError("redirect to another host refused")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def get_bytes(url: str, *, timeout: float = 10, max_bytes: int = 2_000_000,
              headers: dict | None = None) -> bytes:
    """GET *url* and return the body; refuse anything over *max_bytes*."""
    _check_url(url)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        _SameHostRedirect(),
    )
    sent = dict(headers or {})
    sent["User-Agent"] = USER_AGENT
    req = urllib.request.Request(url, headers=sent, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read(max_bytes + 1)
    except FetchError:
        raise
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise FetchError(util.redact(f"fetch failed: {exc}")) from exc
    if len(body) > max_bytes:
        raise FetchError("response larger than the size cap")
    return body


def get_json(url: str, *, timeout: float = 10, max_bytes: int = 2_000_000,
             headers: dict | None = None) -> dict:
    """GET *url* and parse the body as a JSON object."""
    body = get_bytes(url, timeout=timeout, max_bytes=max_bytes, headers=headers)
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FetchError("response is not JSON") from exc
    if not isinstance(data, dict):
        raise FetchError("response is not a JSON object")
    return data
