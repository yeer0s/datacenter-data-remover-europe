"""Tests for WP01: skeleton, paths, configuration, safety, CLI."""

from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest import mock

from brokerrights import __version__, cli, config
from brokerrights import paths
from brokerrights import safety
from brokerrights import util
from brokerrights.errors import HumanGateRefused, NotReady, SafetyRefusal

from .helpers import clean_env, enable_test_mode


class TestPaths(unittest.TestCase):
    """WP01a: home folder creation and layout."""

    def test_ensure_home_creates_eight_private_subfolders(self):
        # PLAN.md WP01 test 12.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            with clean_env(BR_HOME=str(home)):
                result = paths.ensure_home()

                self.assertEqual(result, home)
                self.assertTrue(home.is_dir())

                names = {
                    "receipts",
                    "outbox",
                    "pages",
                    "reports",
                    "complaints",
                    "backups",
                    "upstream",
                    "inbox-drop",
                }
                self.assertEqual(
                    {p.name for p in home.iterdir() if p.is_dir()}, names
                )
                for name in names:
                    folder = home / name
                    self.assertTrue(folder.is_dir(), f"{name} was not created")
                    if os.name == "posix":
                        self.assertEqual(
                            folder.stat().st_mode & 0o077,
                            0,
                            f"{name} is accessible to group/other",
                        )


class TestUtil(unittest.TestCase):
    """WP01b: time helpers, redaction, references, file mode and the run lock."""

    def test_new_ref_format_and_uniqueness(self):
        # PLAN.md WP01 test 7.
        with tempfile.TemporaryDirectory() as tmp:
            with clean_env(BR_HOME=str(Path(tmp) / "home")):
                refs = {util.new_ref() for _ in range(1000)}

        self.assertEqual(len(refs), 1000)
        for ref in refs:
            self.assertRegex(ref, r"^BR-[A-Z2-7]{8}$")

    def test_redact_masks_secrets_and_addresses(self):
        # PLAN.md WP01 test 8.
        password = "test-pw-5f2c9a71e3"
        with tempfile.TemporaryDirectory() as tmp:
            with clean_env(
                BR_HOME=str(Path(tmp) / "home"),
                BR_SMTP_PASSWORD=password,
            ):
                text = (
                    f"password={password} contact person@example.org "
                    "and privacy@pt-people.example"
                )
                redacted = util.redact(text)
                self.assertNotIn(password, redacted)
                self.assertIn("***", redacted)
                self.assertNotIn("person@example.org", redacted)
                self.assertIn("<email>", redacted)

                secrets_only = util.redact_secrets(text)
                self.assertNotIn(password, secrets_only)
                self.assertIn("privacy@pt-people.example", secrets_only)

    def test_test_clock_requires_test_home(self):
        # PLAN.md WP01 test 9 (E3).
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            fake_date = date(2099, 12, 31)

            with clean_env(BR_HOME=str(home), BR_TODAY=fake_date.isoformat()):
                self.assertFalse(util.test_mode())
                self.assertNotEqual(util.today_local(), fake_date)

            home.mkdir(parents=True, exist_ok=True)
            with clean_env(
                BR_HOME=str(home),
                BR_TEST_MODE="1",
                BR_TODAY=fake_date.isoformat(),
            ):
                self.assertFalse(util.test_mode())
                self.assertNotEqual(util.today_local(), fake_date)

                enable_test_mode(home)
                self.assertTrue(util.test_mode())
                self.assertEqual(util.today_local(), fake_date)
                self.assertEqual(util.now_local().date(), fake_date)
                self.assertEqual(util.now_local().hour, 12)

                started = time.monotonic()
                util.pace(20)
                self.assertLess(time.monotonic() - started, 1.0)

    def test_run_lock(self):
        # PLAN.md WP01 test 10 (B6).
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            with clean_env(BR_HOME=str(home)):
                lock = home / paths.LOCK_NAME
                util.acquire_run_lock()
                self.assertTrue(util.lock_held_by_me())
                with self.assertRaises(NotReady):
                    util.acquire_run_lock()
                util.release_run_lock()
                self.assertFalse(lock.exists())

                child = subprocess.Popen([sys.executable, "-c", "pass"])
                child.communicate()
                dead_pid = child.pid
                self.assertFalse(util.pid_alive(dead_pid))

                lock.write_bytes(f"{dead_pid}\n{util.utcnow_iso()}\n".encode())
                util.acquire_run_lock()
                self.assertTrue(util.lock_held_by_me())
                util.release_run_lock()

                lock.write_bytes(f"{dead_pid}\n{util.utcnow_iso()}\n".encode())
                util.release_run_lock()
                self.assertTrue(lock.exists(), "a lock holding another pid was removed")

    @unittest.skipUnless(os.name == "posix", "POSIX file modes only")
    def test_atomic_write_sets_private_mode(self):
        # PLAN.md WP01 test 11 (D28).
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "out" / "file.bin"
            util.atomic_write(target, b"hello")
            self.assertEqual(target.read_bytes(), b"hello")
            self.assertEqual(target.stat().st_mode & 0o077, 0)


class TestConfig(unittest.TestCase):
    """WP01c: config.toml defaults, merging and the consent hash."""

    def test_consent_sha256_covers_mail_and_scope(self):
        # PLAN.md WP01 test 13 (D21, B4).
        base = (
            Path(config.__file__).resolve().parent / "defaults" / "config.toml"
        ).read_text(encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            target = home / paths.CONFIG_NAME
            target.write_text(base, encoding="utf-8")

            with clean_env(BR_HOME=str(home)):
                cfg = config.load_config()
                self.assertEqual(cfg["mail"]["smtp_port"], 587)
                self.assertEqual(cfg["routine"]["inbound"], "maildrop")
                self.assertIs(cfg["scope"]["include_unknown"], False)
                baseline = config.consent_sha256(cfg)
                self.assertRegex(baseline, r"^[0-9a-f]{64}$")

                # A comment changes nothing.
                target.write_text(
                    base + "\n# a comment changes nothing\n", encoding="utf-8"
                )
                self.assertEqual(
                    config.consent_sha256(config.load_config()), baseline
                )

                # A [routine] change changes nothing.
                target.write_text(
                    base.replace(
                        "dns_check_every_days = 7", "dns_check_every_days = 21"
                    ),
                    encoding="utf-8",
                )
                self.assertEqual(
                    config.consent_sha256(config.load_config()), baseline
                )

                # [scope] and [mail] changes are pinned.
                target.write_text(
                    base.replace(
                        "include_unknown = false", "include_unknown = true"
                    ),
                    encoding="utf-8",
                )
                self.assertNotEqual(
                    config.consent_sha256(config.load_config()), baseline
                )

                target.write_text(
                    base.replace(
                        'smtp_host = "smtp.example.org"',
                        'smtp_host = "mail.example.net"',
                    ),
                    encoding="utf-8",
                )
                self.assertNotEqual(
                    config.consent_sha256(config.load_config()), baseline
                )


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    """Map every node to its parent."""
    mapping: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            mapping[child] = parent
    return mapping


def _enclosing_function(node: ast.AST, parents: dict[ast.AST, ast.AST]):
    """Return the name of the closest enclosing function, or None."""
    current = parents.get(node)
    while current is not None:
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return current.name
        current = parents.get(current)
    return None


def _safety_call_references(tree: ast.AST) -> set[tuple[str | None, int]]:
    """Calls whose string arguments mention safety.toml or SAFETY_NAME."""
    parents = _parents(tree)
    found: set[tuple[str | None, int]] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        arguments = list(node.args) + [keyword.value for keyword in node.keywords]
        refers = False
        for argument in arguments:
            for sub in ast.walk(argument):
                if (
                    isinstance(sub, ast.Constant)
                    and isinstance(sub.value, str)
                    and "safety.toml" in sub.value
                ):
                    refers = True
                elif isinstance(sub, ast.Name) and sub.id == "SAFETY_NAME":
                    refers = True
                elif isinstance(sub, ast.Attribute) and sub.attr == "SAFETY_NAME":
                    refers = True
        if refers:
            found.add((_enclosing_function(node, parents), node.lineno))
    return found


def _write_mode_open_calls(tree: ast.AST) -> list[ast.Call]:
    """Every ``open(..., "w"/"a"/"x"/"+")`` call in *tree*."""
    calls: list[ast.Call] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        is_open = (isinstance(function, ast.Name) and function.id == "open") or (
            isinstance(function, ast.Attribute) and function.attr == "open"
        )
        if not is_open:
            continue
        mode = None
        if (
            len(node.args) > 1
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
        ):
            mode = node.args[1].value
        for keyword in node.keywords:
            if (
                keyword.arg == "mode"
                and isinstance(keyword.value, ast.Constant)
                and isinstance(keyword.value.value, str)
            ):
                mode = keyword.value.value
        if mode and any(flag in mode for flag in ("w", "a", "x", "+")):
            calls.append(node)
    return calls


class TestSafety(unittest.TestCase):
    """WP01d: ceilings, the single writer of safety.toml and the human gate."""

    def test_load_safety_rejects_above_ceiling_and_bad_keys(self):
        # PLAN.md WP01 test 2.
        base = safety.DEFAULTS_PATH.read_text(encoding="utf-8")

        replacements = (
            ("max_new_requests_per_day = 20", "max_new_requests_per_day = 51"),
            (
                "min_seconds_between_messages = 20",
                "min_seconds_between_messages = 4",
            ),
            ("allow_attachments = false", "allow_attachments = true"),
        )

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            target = home / paths.SAFETY_NAME
            with clean_env(BR_HOME=str(home)):
                for old, new in replacements:
                    with self.subTest(value=new):
                        text = base.replace(old, new)
                        self.assertNotEqual(text, base)
                        target.write_text(text, encoding="utf-8")
                        with self.assertRaises(SafetyRefusal) as caught:
                            safety.load_safety()
                        self.assertIn(
                            new.split(" = ")[0], str(caught.exception)
                        )

                # A missing key names the key.
                target.write_text(
                    base.replace("max_messages_per_day = 40\n", ""),
                    encoding="utf-8",
                )
                with self.assertRaises(SafetyRefusal) as caught:
                    safety.load_safety(target)
                self.assertIn("max_messages_per_day", str(caught.exception))

                # An unknown key is refused by name.
                target.write_text(base + "foo = 1\n", encoding="utf-8")
                with self.assertRaises(SafetyRefusal) as caught:
                    safety.load_safety(target)
                self.assertIn("foo", str(caught.exception))

                # The shipped defaults load, via the default $BR_HOME path.
                target.write_text(base, encoding="utf-8")
                loaded = safety.load_safety()
                self.assertEqual(loaded["max_new_requests_per_day"], 20)
                self.assertEqual(loaded["min_seconds_between_messages"], 20)
                self.assertIs(loaded["allow_attachments"], False)
                self.assertEqual(
                    safety.safety_sha256(),
                    util.sha256_hex(target.read_bytes()),
                )

    def test_only_the_safety_module_opens_safety_for_writing(self):
        # PLAN.md WP01 test 3 (D21).
        package = Path(safety.__file__).resolve().parent
        allowed_functions = {"load_safety", "safety_sha256", "write_default_safety"}

        references: set[tuple[str, str | None]] = set()
        write_opens: dict[str, list[ast.Call]] = {}
        parents_by_module: dict[str, dict[ast.AST, ast.AST]] = {}
        for module_path in sorted(package.rglob("*.py")):
            tree = ast.parse(
                module_path.read_text(encoding="utf-8"), filename=str(module_path)
            )
            for function, _line in _safety_call_references(tree):
                references.add((module_path.name, function))
            write_opens[module_path.name] = _write_mode_open_calls(tree)
            parents_by_module[module_path.name] = _parents(tree)

        self.assertEqual(
            {module for module, _function in references},
            {"safety.py"},
            "only safety.py may resolve the safety file path",
        )
        self.assertEqual(
            {function for _module, function in references},
            allowed_functions,
            "only write_default_safety, load_safety and safety_sha256 may "
            "reference safety.toml",
        )

        self.assertEqual(
            len(write_opens["safety.py"]),
            1,
            'open(..., "w"/"wb"/"a") must appear in safety.py exactly once',
        )
        self.assertEqual(
            _enclosing_function(
                write_opens["safety.py"][0], parents_by_module["safety.py"]
            ),
            "write_default_safety",
        )

    def test_require_human_needs_agent_free_tty_and_exact_phrase(self):
        # PLAN.md WP01 test 4.
        class FakeTTY:
            def __init__(self, answer: str, tty: bool = True) -> None:
                self.answer = answer
                self._tty = tty

            def isatty(self) -> bool:
                return self._tty

            def readline(self) -> str:
                return self.answer

        with tempfile.TemporaryDirectory() as tmp:
            with clean_env(BR_HOME=str(Path(tmp) / "home")):
                # The right phrase from a TTY with no BR_AGENT passes.
                prompt = io.StringIO()
                safety.require_human(
                    "resume", "RESUME", stdin=FakeTTY("RESUME\n"), stdout=prompt
                )
                self.assertEqual(
                    prompt.getvalue(), 'Type "RESUME" to confirm resume: '
                )

                # An agent is always refused, even with a TTY and the phrase.
                with clean_env(
                    BR_HOME=str(Path(tmp) / "home"), BR_AGENT="1"
                ):
                    with self.assertRaises(HumanGateRefused):
                        safety.require_human(
                            "resume",
                            "RESUME",
                            stdin=FakeTTY("RESUME\n"),
                            stdout=io.StringIO(),
                        )

                # A non-TTY is refused.
                with self.assertRaises(HumanGateRefused):
                    safety.require_human(
                        "resume",
                        "RESUME",
                        stdin=FakeTTY("RESUME\n", tty=False),
                        stdout=io.StringIO(),
                    )

                # The phrase is case-sensitive and must be typed exactly.
                for wrong in ("resume\n", " RESUME\n", "RESUMEX\n", ""):
                    with self.subTest(answer=wrong):
                        with self.assertRaises(HumanGateRefused):
                            safety.require_human(
                                "resume",
                                "RESUME",
                                stdin=FakeTTY(wrong),
                                stdout=io.StringIO(),
                            )


class TestCli(unittest.TestCase):
    """WP01e: init, the kill switch, the human gate through the CLI, envelope."""

    def test_init_twice_keeps_safety_and_creates_no_test_marker(self):
        # PLAN.md WP01 test 1 (E3).
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            with clean_env():
                output = io.StringIO()
                with redirect_stdout(output):
                    first = cli.main(
                        ["--json", "init", "--home", str(home)]
                    )
                    second = cli.main(
                        ["--json", "init", "--home", str(home)]
                    )

                self.assertEqual(first, 0)
                self.assertEqual(second, 0)
                self.assertEqual(
                    (home / paths.SAFETY_NAME).read_bytes(),
                    safety.DEFAULTS_PATH.read_bytes(),
                )
                self.assertFalse((home / "TEST_HOME").exists())

                lines = [line for line in output.getvalue().splitlines() if line]
                self.assertEqual(len(lines), 2)
                for line in lines:
                    payload = json.loads(line)
                    self.assertTrue(payload["ok"])
                    self.assertEqual(payload["command"], "init")
                    self.assertEqual(payload["exit_code"], 0)

    def test_stop_then_resume_under_agent_exits_30(self):
        # PLAN.md WP01 test 5.
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            with clean_env(BR_HOME=str(home)):
                with redirect_stdout(io.StringIO()):
                    code = cli.main(
                        ["--json", "stop", "--reason", "planned test stop"]
                    )
                self.assertEqual(code, 0)
                self.assertTrue((home / paths.KILL_NAME).exists())
                self.assertTrue(safety.kill_active())

            with clean_env(BR_HOME=str(home), BR_AGENT="1"):
                with redirect_stdout(io.StringIO()):
                    code = cli.main(["--json", "resume"])
                self.assertEqual(code, 30)
                self.assertTrue((home / paths.KILL_NAME).exists())
                self.assertTrue(safety.kill_active())

    def test_kill_check_failure_counts_as_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            with clean_env(BR_HOME=str(Path(tmp) / "home")):
                self.assertFalse(safety.kill_active())
                with mock.patch("os.stat", side_effect=PermissionError("denied")):
                    self.assertTrue(safety.kill_active())

    def test_version_prints_one_json_envelope(self):
        # PLAN.md WP01 test 6.
        with tempfile.TemporaryDirectory() as tmp:
            with clean_env(BR_HOME=str(Path(tmp) / "home")):
                output = io.StringIO()
                with redirect_stdout(output):
                    code = cli.main(["--json", "version"])

        self.assertEqual(code, 0)
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        payload = json.loads(lines[0])
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(payload["command"], "version")
        self.assertEqual(payload["data"]["version"], __version__)

