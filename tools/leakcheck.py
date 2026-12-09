#!/usr/bin/env python3
"""Scan text files for personal data and secrets.

Usage:
    python tools/leakcheck.py [--forbidden FILE] [paths...]

Default path: the repository root.  Flags, with file:line and a masked hit:
  * email addresses whose domain is not on the allowlist,
  * every string of the forbidden list (``--forbidden FILE``, one per line,
    kept outside the repo; and env ``BR_FORBIDDEN``, ``;``-separated),
  * API-key-like strings (32+ alphanumerics assigned to key/token/password).
Exit 1 on any hit.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SKIP_DIRS = {".git", "extract", "assess", "LICENSES", "__pycache__", ".plan"}
SKIP_FILES = {"data/brokers.seed.jsonl", "data/brokers.seed.meta.json"}

ALLOWED_DOMAINS = {
    "example.org", "example.net", "example.com", "example",
    "localhost", "invalid", "test", "domain.tld",
}
ALLOWED_SUFFIXES = (".example", ".invalid", ".test", ".example.org",
                    ".example.net", ".example.com")

EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+\-]+@([A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*)")
KEY_RE = re.compile(
    r"(?i)(?:key|token|password|passwd|secret)\w*[\"']?\s*[:=]\s*[\"']?"
    r"([A-Za-z0-9]{32,})(?![A-Za-z0-9])")


def mask(text: str) -> str:
    if len(text) <= 4:
        return "***"
    return text[:2] + "***" + text[-2:]


def broker_domains(root: Path) -> set[str]:
    """Domains of the broker contacts and authority emails (public data)."""
    found: set[str] = set()
    seed = root / "data" / "brokers.seed.jsonl"
    if seed.is_file():
        for line in seed.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            for dom in rec.get("domains") or []:
                found.add(str(dom).lower())
            for contact in rec.get("contacts") or []:
                value = str(contact.get("value", ""))
                if "@" in value:
                    found.add(value.rsplit("@", 1)[1].lower())
    auth = root / "data" / "authorities.json"
    if auth.is_file():
        try:
            records = json.loads(auth.read_text(encoding="utf-8"))
        except ValueError:
            records = []
        for rec in records if isinstance(records, list) else []:
            email = str(rec.get("email") or "")
            if "@" in email:
                found.add(email.rsplit("@", 1)[1].lower())
    return found


def _is_address(m: re.Match, line: str) -> bool:
    """A real address has a dotted domain and is not an f-string template."""
    domain = m.group(1)
    if "." not in domain or domain.endswith("-"):
        return False
    return line[m.end():m.end() + 1] not in ("{", "}")


def domain_allowed(domain: str, extra: set[str]) -> bool:
    domain = domain.lower().rstrip(".")
    if domain in ALLOWED_DOMAINS or domain in extra:
        return True
    return domain.endswith(ALLOWED_SUFFIXES)


def load_forbidden(path: str | None) -> list[str]:
    items: list[str] = []
    if path:
        text = Path(path).read_text(encoding="utf-8")
        items += [ln.strip() for ln in text.splitlines() if ln.strip()]
    items += [s.strip() for s in os.environ.get("BR_FORBIDDEN", "").split(";")
              if s.strip()]
    return items


def iter_files(paths: list[Path], root: Path):
    for base in paths:
        if base.is_file():
            yield base
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for name in sorted(filenames):
                full = Path(dirpath) / name
                try:
                    rel = full.resolve().relative_to(root).as_posix()
                except ValueError:
                    rel = ""
                if rel in SKIP_FILES:
                    continue
                yield full


def read_text(path: Path) -> str | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:8192]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def scan(paths: list[Path], forbidden: list[str], root: Path = ROOT) -> list[str]:
    extra = broker_domains(root)
    hits: list[str] = []
    lowered = [(f, f.lower()) for f in forbidden]
    for path in iter_files(paths, root):
        text = read_text(path)
        if text is None:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            where = f"{path}:{lineno}"
            for m in EMAIL_RE.finditer(line):
                if not _is_address(m, line):
                    continue
                if not domain_allowed(m.group(1), extra):
                    hits.append(f"{where}: email {mask(m.group(0))}")
            low = line.lower()
            for original, needle in lowered:
                if needle in low:
                    hits.append(f"{where}: forbidden {mask(original)}")
            for m in KEY_RE.finditer(line):
                hits.append(f"{where}: key-like {mask(m.group(1))}")
    return hits


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Scan for personal data and secrets.")
    ap.add_argument("--forbidden", help="file of forbidden strings, one per line")
    ap.add_argument("paths", nargs="*", help="files or folders (default: repo root)")
    args = ap.parse_args(argv)
    try:
        forbidden = load_forbidden(args.forbidden)
    except OSError as exc:
        print(f"leakcheck: cannot read forbidden list: {exc}", file=sys.stderr)
        return 2
    paths = [Path(p) for p in args.paths] or [ROOT]
    hits = scan(paths, forbidden)
    for hit in hits:
        print(hit)
    if hits:
        print(f"leakcheck: {len(hits)} hit(s)", file=sys.stderr)
        return 1
    print("leakcheck: clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
