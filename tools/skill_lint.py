#!/usr/bin/env python3
"""Whole-repo lint for the skill package.

Usage:
    python tools/skill_lint.py [--skill PATH] [--write-legal]

``--write-legal`` regenerates ``reference/LEGAL.md`` from
``data/laws/eu-gdpr.json`` (nobody writes that file by hand).  Without it the
tool runs every check below and exits 1 if any fails:

  * SKILL.md front matter, size, links, and the "Contents" heading of long
    reference files (WP21 tests 1-3);
  * every registered CLI command is in exactly one SKILL.md list (E2);
  * only standard-library imports; sockets only in netfetch, mailer, inbound;
  * no ``get_content(`` / ``get_payload(`` in CLI modules (WP11 rule);
  * ``SmtpTransport(`` only in mailer.py, and no command named ``send`` (B1);
  * ``migrations/CHECKSUMS`` matches the migration files;
  * ``reference/LEGAL.md`` matches the generator output (N26);
  * every L/E/C id the templates cite exists in the legal register;
  * no write-mode file access under ``brokerrights/`` outside util.py and
    safety.py (section 6.0 rule 13, D28).

``--skill PATH`` lints another SKILL.md (used by the tests).
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "brokerrights"

LOCAL_TOP_LEVEL = {"brokerrights", "tests", "tools"}
NETWORK_MODULES = ("socket", "urllib.request", "http.client", "smtplib", "imaplib")
MAY_OPEN_SOCKETS = {"netfetch.py", "mailer.py", "inbound.py"}
# CLI modules may not read broker mail bodies; these two are the readers.
MAY_READ_MAIL = {"inbound.py", "replysafety.py"}
# drafting.py re-reads the program's own outbound .eml (N21), never broker mail.
MAY_READ_OWN_EML = {"drafting.py"}
MAY_WRITE_FILES = {"util.py", "safety.py"}

LEGAL_PATH = ROOT / "reference" / "LEGAL.md"
LAWS_PATH = ROOT / "data" / "laws" / "eu-gdpr.json"
REFERENCE_FILES = ["DECISIONS.md", "LEGAL.md", "OPERATIONS.md", "REPLIES.md", "SAFETY.md", "TROUBLESHOOTING.md"]
ID_RE = re.compile(r"\b[LEC][0-9]{2}\b")


# --------------------------------------------------------------------------
# LEGAL.md generator
# --------------------------------------------------------------------------


def render_legal(pack: dict) -> str:
    sources = pack.get("sources", {})
    provisions = pack.get("provisions", {})
    unverified = pack.get("unverified", {})
    out = [
        "# Legal register",
        "",
        "Generated from `data/laws/eu-gdpr.json` by `python tools/skill_lint.py --write-legal` (WP22).",
        "Do not edit by hand: the lint fails when this file differs from the generator output.",
        "",
        "## Contents",
        "",
        "- Pack",
        "- Sources",
        "- Provisions",
        "- UNVERIFIED - needs primary source",
        "",
        "## Pack",
        "",
        f"- Pack: `{pack.get('pack', '')}`",
        f"- Version: {pack.get('version', '')}",
        f"- Review by: {pack.get('review_by', '')}",
        "",
        "## Sources",
        "",
    ]
    for key in sorted(sources):
        out.append(f"- `{key}`: {sources[key]}")
    out += ["", "## Provisions", ""]
    for pid in sorted(provisions):
        item = provisions[pid]
        source = item.get("source", "")
        url = sources.get(source, "")
        out.append(f"### {pid}: {item.get('cite', '')}")
        out.append("")
        out.append(f"Quote: {item.get('quote', '')}")
        out.append("")
        out.append(f"Source: `{source}` {url}".rstrip())
        if item.get("page"):
            out.append(f"Page: {item['page']}")
        out.append("")
    out += ["## UNVERIFIED - needs primary source", ""]
    for uid in sorted(unverified):
        out.append(f"- {uid}: {unverified[uid]}")
    out.append("")
    return "\n".join(out)


def load_pack() -> dict:
    return json.loads(LAWS_PATH.read_text(encoding="utf-8"))


def normalise_newlines(text: str) -> str:
    return text.replace("\r\n", "\n")


# --------------------------------------------------------------------------
# SKILL.md checks (WP21 tests 1-3 and E2)
# --------------------------------------------------------------------------


def parse_frontmatter(text: str) -> tuple[dict, str, list[str]]:
    problems: list[str] = []
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, text, ["SKILL.md must start with ---"]
    try:
        end = lines.index("---", 1)
    except ValueError:
        return {}, text, ["SKILL.md front matter is not closed"]
    fields: dict = {}
    for line in lines[1:end]:
        key, sep, value = line.partition(":")
        if not sep:
            problems.append(f"bad front matter line: {line!r}")
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        fields[key.strip()] = value
    return fields, "\n".join(lines[end + 1:]), problems


def section_lines(body: str, heading: str) -> list[str]:
    out: list[str] = []
    inside = False
    for line in body.split("\n"):
        if line.startswith("## "):
            inside = line[3:].strip().lower().startswith(heading.lower())
            continue
        if inside:
            out.append(line)
    return out


def bullet_items(lines: list[str]) -> list[str]:
    items = []
    for line in lines:
        match = re.match(r"^- `([^`]+)`", line)
        if match:
            items.append(match.group(1))
    return items


def command_words(item: str) -> str:
    """The words of a list item before its first ``--`` option."""
    words = []
    for word in item.split():
        if word.startswith("--"):
            break
        words.append(word)
    return " ".join(words)


def check_skill(skill_path: Path) -> list[str]:
    problems: list[str] = []
    text = skill_path.read_text(encoding="utf-8")
    fields, body, fm_problems = parse_frontmatter(text)
    problems += fm_problems
    if not {"name", "description"} <= set(fields) or not set(fields) <= {
            "name", "description", "license", "homepage"}:
        problems.append(
            "front matter keys must be name and description, plus optional license and "
            f"homepage, got {sorted(fields)}")
    for key in ("license", "homepage"):
        if key in fields and not fields[key].strip():
            problems.append(f"front matter {key} must be a non-empty single-line string")
    if fields.get("homepage") and not fields["homepage"].startswith("https://"):
        problems.append("front matter homepage must start with https://")
    name = fields.get("name", "")
    if name != "eu-broker-rights":
        problems.append(f"skill name is {name!r}, expected 'eu-broker-rights'")
    if not re.fullmatch(r"[a-z0-9-]{1,64}", name) or "anthropic" in name or "claude" in name:
        problems.append(f"skill name {name!r} is not valid")
    description = fields.get("description", "")
    if not description:
        problems.append("description is empty")
    if len(description) > 1024:
        problems.append("description is longer than 1024 characters")
    if re.search(r"<[a-zA-Z/]", description):
        problems.append("description contains an XML-like tag")
    if len(body.split("\n")) >= 500:
        problems.append("SKILL.md body has 500 lines or more")

    links = re.findall(r"\]\(([^)]+)\)", text)
    if len(links) != 6:
        problems.append(f"SKILL.md has {len(links)} links, expected 6")
    for link in links:
        if not link.startswith("reference/") or "\\" in link:
            problems.append(f"bad link {link!r}")
        elif not (ROOT / link).is_file():
            problems.append(f"link target missing: {link}")

    files = sorted(p.name for p in (ROOT / "reference").glob("*.md"))
    if files != REFERENCE_FILES:
        problems.append(f"reference/ holds {files}, expected {REFERENCE_FILES}")
    checked = 0
    for path in sorted((ROOT / "reference").glob("*.md")):
        content = path.read_text(encoding="utf-8")
        for target in re.findall(r"\]\(([^)]+)\)", content):
            if target.split("#")[0].endswith(".md"):
                problems.append(f"{path.name} links to {target} (references stay one level deep)")
        file_lines = normalise_newlines(content).split("\n")
        if len(file_lines) > 30:
            checked += 1
            if not any(re.match(r"^#+\s+Contents\b", h) for h in file_lines[:15]):
                problems.append(f"{path.name} has no Contents heading in its first 15 lines")
    if checked < 3:
        problems.append(f"only {checked} reference files are long enough to need a Contents heading")

    problems += check_command_lists(body)
    return problems


def registered_commands() -> set[str]:
    """Every runnable command path of ``cli.build_parser()``."""
    sys.path.insert(0, str(ROOT))
    import argparse as _argparse
    from brokerrights import cli

    paths: set[str] = set()

    def walk(parser, prefix: list[str]) -> None:
        for action in parser._actions:
            if not isinstance(action, _argparse._SubParsersAction):
                continue
            for name, sub in action.choices.items():
                path = prefix + [name]
                if sub.get_default("func") is not None:
                    paths.add(" ".join(path))
                walk(sub, path)

    walk(cli.build_parser(), [])
    return paths


def check_command_lists(body: str) -> list[str]:
    problems: list[str] = []
    registered = registered_commands()
    allowed = [command_words(i) for i in bullet_items(section_lines(body, "Allowed agent commands"))]
    human = [command_words(i) for i in bullet_items(section_lines(body, "Human-only commands"))]
    sched_raw: list[str] = []
    for line in body.split("\n"):
        match = re.match(r"^Scheduler-only: `([^`]+)`", line)
        if match:
            sched_raw.append(match.group(1))
    if sched_raw != ["auto --send"]:
        problems.append(f"the scheduler-only list must be exactly `auto --send`, got {sched_raw}")

    listed: dict[str, list[str]] = {}
    for label, items in (("allowed", allowed), ("human-only", human)):
        for item in items:
            listed.setdefault(item, []).append(label)
    for command in sorted(registered):
        where = listed.get(command, [])
        if len(where) != 1:
            problems.append(f"command `{command}` is in {len(where)} SKILL.md lists {where}, expected 1")
    for item, where in sorted(listed.items()):
        if item not in registered:
            problems.append(f"SKILL.md lists `{item}`, which is not a registered command")
        if len(where) > 1 and item in registered:
            pass  # already reported above
    if "auto" not in allowed:
        problems.append("`auto` (the dry run) must be in the allowed list")
    return problems


# --------------------------------------------------------------------------
# Source checks
# --------------------------------------------------------------------------


def py_files(directory: Path) -> list[Path]:
    return sorted(p for p in directory.rglob("*.py") if "__pycache__" not in p.parts)


def parse(path: Path):
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def imported_names(tree) -> list[str]:
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.append(node.module)
            names += [f"{node.module}.{a.name}" for a in node.names]
    return names


def rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def check_imports() -> list[str]:
    problems = []
    stdlib = set(sys.stdlib_module_names)
    for directory in (PKG, ROOT / "tools", ROOT / "tests"):
        for path in py_files(directory):
            for node in ast.walk(parse(path)):
                if isinstance(node, ast.Import):
                    tops = [a.name.split(".")[0] for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                    tops = [node.module.split(".")[0]]
                else:
                    continue
                for top in tops:
                    if top not in stdlib and top not in LOCAL_TOP_LEVEL:
                        problems.append(f"{rel(path)}:{node.lineno} imports non-stdlib module {top!r}")
    return problems


def check_network_imports() -> list[str]:
    problems = []
    for path in py_files(PKG):
        if path.name in MAY_OPEN_SOCKETS:
            continue
        for name in imported_names(parse(path)):
            for banned in NETWORK_MODULES:
                if name == banned or name.startswith(banned + "."):
                    problems.append(f"{rel(path)} imports {name} (only netfetch, mailer, inbound may)")
    return problems


def cli_modules() -> set[str]:
    sys.path.insert(0, str(ROOT))
    from brokerrights import cli

    return {m.split(".")[-1] + ".py" for m in cli.COMMAND_MODULES.values()}


def call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def check_mail_reads() -> list[str]:
    problems = []
    names = cli_modules() - MAY_READ_MAIL - MAY_READ_OWN_EML
    for path in py_files(PKG):
        if path.name not in names:
            continue
        for node in ast.walk(parse(path)):
            if isinstance(node, ast.Call) and call_name(node) in ("get_content", "get_payload"):
                problems.append(f"{rel(path)}:{node.lineno} CLI module calls {call_name(node)}(")
    return problems


def check_smtp_and_send() -> list[str]:
    problems = []
    for path in py_files(PKG):
        if path.name == "mailer.py":
            continue
        for node in ast.walk(parse(path)):
            if isinstance(node, ast.Call) and call_name(node) == "SmtpTransport":
                problems.append(f"{rel(path)}:{node.lineno} calls SmtpTransport( outside mailer.py")
    for command in sorted(registered_commands()):
        if "send" in command.split():
            problems.append(f"a command named `send` is registered: `{command}` (B1)")
    return problems


def check_checksums() -> list[str]:
    problems = []
    directory = PKG / "migrations"
    recorded: dict[str, str] = {}
    for line in (directory / "CHECKSUMS").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        parts = line.split()
        if len(parts) != 2:
            problems.append(f"bad CHECKSUMS line: {line!r}")
            continue
        recorded[parts[0]] = parts[1]
    files = sorted(directory.glob("*.sql"))
    for path in files:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if recorded.get(path.name[:4]) != digest:
            problems.append(f"migrations/{path.name} does not match CHECKSUMS")
    if set(recorded) != {p.name[:4] for p in files}:
        problems.append("CHECKSUMS and the migration files list different numbers")
    return problems


def check_legal_file() -> list[str]:
    expected = render_legal(load_pack())
    if not LEGAL_PATH.is_file():
        return ["reference/LEGAL.md is missing (run --write-legal)"]
    actual = normalise_newlines(LEGAL_PATH.read_text(encoding="utf-8"))
    if actual != expected:
        return ["reference/LEGAL.md differs from the generator output (run --write-legal)"]
    return []


def check_template_ids() -> list[str]:
    problems = []
    known = set(load_pack().get("provisions", {}))
    for path in sorted((PKG / "templates").rglob("*")):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.split("\n"), 1):
            for found in ID_RE.findall(line):
                if found not in known:
                    problems.append(f"{rel(path)}:{number} cites unknown legal id {found}")
    return problems


def _write_mode(node: ast.Call) -> bool | None:
    """True for a write mode, None when the mode is not a literal, False if read-only."""
    func = node.func
    # open(path, mode) and io.open(path, mode) take the mode second; Path.open(mode) first.
    module_call = isinstance(func, ast.Name) or (
        isinstance(func.value, ast.Name) and func.value.id in ("io", "codecs", "gzip"))
    index = 1 if module_call else 0
    mode = node.args[index] if len(node.args) > index else None
    if not module_call and not (isinstance(mode, ast.Constant) and isinstance(mode.value, str)):
        mode = None  # e.g. opener.open(request): not a file mode
    for keyword in node.keywords:
        if keyword.arg == "mode":
            mode = keyword.value
    if mode is None:
        return False
    if isinstance(mode, ast.Constant) and isinstance(mode.value, str):
        return any(ch in mode.value for ch in "wax+")
    return None


def check_file_writes() -> list[str]:
    problems = []
    for path in py_files(PKG):
        if path.name in MAY_WRITE_FILES:
            continue
        for node in ast.walk(parse(path)):
            if not isinstance(node, ast.Call):
                continue
            name = call_name(node)
            where = f"{rel(path)}:{node.lineno}"
            if name in ("write_text", "write_bytes"):
                problems.append(f"{where} calls .{name}( (use util.atomic_write)")
            elif name in ("copy", "copyfile") and isinstance(node.func, ast.Attribute) \
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "shutil":
                problems.append(f"{where} calls shutil.{name}( (use util.atomic_write)")
            elif name == "open":
                if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) \
                        and node.func.value.id in ("os", "webbrowser"):
                    continue  # os.open is the 0600 creator, not a text writer
                mode = _write_mode(node)
                if mode is True:
                    problems.append(f"{where} opens a file for writing (use util.atomic_write)")
                elif mode is None:
                    problems.append(f"{where} opens a file with a mode that is not a literal")
    return problems


# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Lint the skill package.")
    parser.add_argument("--skill", metavar="PATH", default=None, help="lint another SKILL.md")
    parser.add_argument("--legal", metavar="PATH", default=None,
                        help="use another LEGAL.md (for tests)")
    parser.add_argument("--write-legal", action="store_true",
                        help="regenerate reference/LEGAL.md and exit")
    args = parser.parse_args(argv)

    global LEGAL_PATH
    if args.legal:
        LEGAL_PATH = Path(args.legal)

    if args.write_legal:
        LEGAL_PATH.write_bytes(render_legal(load_pack()).encode("utf-8"))
        print(f"wrote {LEGAL_PATH}")
        return 0

    skill = Path(args.skill) if args.skill else ROOT / "SKILL.md"
    checks = [
        ("skill", lambda: check_skill(skill)),
        ("imports", check_imports),
        ("network-imports", check_network_imports),
        ("mail-reads", check_mail_reads),
        ("smtp-and-send", check_smtp_and_send),
        ("checksums", check_checksums),
        ("legal", check_legal_file),
        ("template-ids", check_template_ids),
        ("file-writes", check_file_writes),
    ]
    failed = 0
    for label, run in checks:
        problems = run()
        if problems:
            failed += 1
            print(f"FAIL {label}")
            for problem in problems:
                print(f"  {problem}")
        else:
            print(f"PASS {label}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
