"""Loading, validating and pinning ``config.toml`` (PLAN.md WP01, D21).

The defaults live in ``brokerrights/defaults/config.toml``; the human's file lives
at ``$BR_HOME/config.toml`` and is merged over them.  Only ``init`` ever writes
the file.  ``consent_sha256`` hashes just the ``[mail]`` and ``[scope]`` tables,
so a comment, a ``[routine]`` change or reformatting does not invalidate a
consent (D21, B4).
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

from . import paths, util
from .errors import UsageError

DEFAULTS_PATH = Path(__file__).resolve().parent / "defaults" / "config.toml"

# Section -> key -> (kind, limits/enumeration).  ``kind`` is one of "string",
# "integer", "boolean", "string_list" or "enum".
_SCHEMA: dict[str, dict[str, tuple[str, Any]]] = {
    "mail": {
        "from_address": ("string", None),
        "smtp_host": ("string", None),
        "smtp_port": ("integer", (1, 65535)),
        "smtp_security": ("enum", ("starttls", "ssl", "plain-localhost")),
        "smtp_user": ("string", None),
        "imap_host": ("string", None),
        "imap_port": ("integer", (1, 65535)),
        "imap_user": ("string", None),
        "imap_folder": ("string", None),
        "imap_sent_folder": ("string", None),
        "trusted_authserv_id": ("string", None),
    },
    "routine": {
        "inbound": ("enum", ("maildrop", "imap")),
        "rescan_after_months": ("integer", (0, None)),
        "dns_check_every_days": ("integer", (0, None)),
        "refresh_every_days": ("integer", (0, None)),
        "breach_source": ("enum", ("none", "hibp")),
        "draft_erasure_on_silence": ("boolean", None),
    },
    "scope": {
        "include_unknown": ("boolean", None),
        "include_non_eu": ("boolean", None),
        "international": ("boolean", None),
        "only": ("string_list", None),
    },
}


def _read_toml(path: Path, label: str) -> dict:
    try:
        with open(path, "rb") as handle:
            return tomllib.load(handle)
    except FileNotFoundError:
        raise UsageError(f"{label} does not exist: {path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise UsageError(f"{label} is not valid TOML: {exc}") from None
    except OSError as exc:
        raise UsageError(f"cannot read {label}: {exc}") from None


def _merge(defaults: dict, overrides: dict) -> dict:
    """Merge *overrides* over *defaults*, rejecting unknown tables and keys."""
    merged: dict[str, dict] = {}
    for section, table in defaults.items():
        merged[section] = dict(table)

    for section, table in overrides.items():
        if section not in merged:
            raise UsageError(f'config.toml: unknown table "{section}"')
        if not isinstance(table, dict):
            raise UsageError(f'config.toml: "{section}" must be a table')
        for key, value in table.items():
            if section == "scope" and key == "eu":
                raise UsageError(
                    "config.toml: scope.eu: the eu group cannot be switched off"
                )
            if key not in merged[section]:
                raise UsageError(f"config.toml: unknown key {section}.{key}")
            merged[section][key] = value
    return merged


def _validate(cfg: dict) -> None:
    """Check every key is present and typed, naming the offending key."""
    for section, keys in _SCHEMA.items():
        table = cfg.get(section)
        if not isinstance(table, dict):
            raise UsageError(f'config.toml: missing table "{section}"')
        for key, (kind, rule) in keys.items():
            name = f"{section}.{key}"
            if key not in table:
                raise UsageError(f"config.toml: missing key {name}")
            value = table[key]

            if kind == "string":
                if not isinstance(value, str):
                    raise UsageError(f'config.toml: key {name} must be a string')
            elif kind == "integer":
                if not isinstance(value, int) or isinstance(value, bool):
                    raise UsageError(f"config.toml: key {name} must be an integer")
                low, high = rule
                if low is not None and value < low:
                    raise UsageError(
                        f"config.toml: key {name} must be at least {low}"
                    )
                if high is not None and value > high:
                    raise UsageError(
                        f"config.toml: key {name} must be at most {high}"
                    )
            elif kind == "boolean":
                if not isinstance(value, bool):
                    raise UsageError(f"config.toml: key {name} must be true or false")
            elif kind == "string_list":
                if not isinstance(value, list) or not all(
                    isinstance(item, str) for item in value
                ):
                    raise UsageError(
                        f"config.toml: key {name} must be a list of strings"
                    )
            elif kind == "enum":
                if not isinstance(value, str) or value not in rule:
                    choices = ", ".join(repr(item) for item in rule)
                    raise UsageError(
                        f"config.toml: key {name} must be one of {choices}"
                    )
            else:  # pragma: no cover - the schema is a constant
                raise AssertionError(f"bad schema kind {kind!r}")


def load_config() -> dict:
    """Return the merged, validated configuration.

    The shipped defaults are read from ``defaults/config.toml``; a
    ``$BR_HOME/config.toml`` overrides them key by key.  A malformed file, a
    wrong type, a bad enumeration or an unknown key raises ``UsageError``
    naming the key.
    """
    defaults = _read_toml(DEFAULTS_PATH, "defaults/config.toml")
    file_path = paths.home() / paths.CONFIG_NAME
    overrides = (
        _read_toml(file_path, "config.toml") if file_path.is_file() else {}
    )
    cfg = _merge(_validate_defaults(defaults), overrides)
    _validate(cfg)
    return cfg


def _validate_defaults(defaults: dict) -> dict:
    """Merge is trivial here, but validate the shipped defaults themselves."""
    merged = {section: dict(table) for section, table in defaults.items()}
    _validate(merged)
    return merged


def consent_sha256(cfg: dict) -> str:
    """Hash the ``[mail]`` and ``[scope]`` tables of the validated *cfg* (D21).

    Any change of where mail goes or which brokers are eligible changes the
    hash, and so does ``[routine] draft_erasure_on_silence`` (whether unseen
    erasure letters go out automatically or wait for the person); comments,
    formatting and the other ``[routine]`` keys do not.
    """
    payload = {"mail": cfg["mail"], "scope": cfg["scope"],
               "draft_erasure_on_silence": bool(
                   (cfg.get("routine") or {}).get("draft_erasure_on_silence", False))}
    return util.sha256_hex(util.canonical_json(payload).encode("utf-8"))
