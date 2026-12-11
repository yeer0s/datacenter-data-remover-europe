"""WP21: SKILL.md, reference docs, licences and NOTICE."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / "SKILL.md"
REFERENCE = ROOT / "reference"

_SECRET_AND_MODE_VARS = (
    "BR_AGENT", "BR_SMTP_PASSWORD", "BR_IMAP_PASSWORD", "BR_HIBP_API_KEY",
    "BR_TEST_MODE", "BR_TODAY",
)

# Every human-only command in SKILL.md, with valid minimal arguments.
HUMAN_ONLY = {
    "subject add": ["subject", "add", "--label", "me", "--name", "Pessoa Exemplo",
                    "--country", "PT", "--email", "person@example.org"],
    "consent": ["consent"],
    "samples approve": ["samples", "approve", "--lang", "en"],
    "resume": ["resume"],
    "unlock": ["unlock"],
    "tasks done": ["tasks", "done", "1", "--outcome", "submitted"],
    "tasks dismiss": ["tasks", "dismiss", "1", "--reason", "not needed"],
    "tasks letter": ["tasks", "letter", "1", "--kind", "objection_dm"],
    "brokers import": ["brokers", "import"],
    "brokers include": ["brokers", "include", "x-example"],
    "brokers add": ["brokers", "add", "--name", "X", "--domain", "x.example",
                    "--email", "privacy@x.example", "--evidence-url", "https://x.example/privacy"],
    "brokers set-contact": ["brokers", "set-contact", "x-example", "--email", "privacy@x.example",
                            "--evidence-url", "https://x.example/privacy"],
    "classify set": ["classify", "set", "1", "unknown"],
    "learn accept": ["learn", "accept", "1"],
    "complaint mark-filed": ["complaint", "mark-filed", "REF1", "--authority-ref", "A-1"],
    "cases close": ["cases", "close", "REF1", "--reason", "done"],
    "cases cancel-pending": ["cases", "cancel-pending", "REF1"],
    "cases release-erasure": ["cases", "release-erasure", "REF1"],
    "cases resume": ["cases", "resume", "REF1"],
    "receipts purge": ["receipts", "purge", "--closed-before", "2020-01-01"],
    "receipts export": ["receipts", "export", "--case", "REF1", "--dest", "dest-example"],
    "adchoices": ["adchoices"],
    "scheduler-setup": ["scheduler-setup"],
    "db repair-dangling": ["db", "repair-dangling"],
}


def _frontmatter(text: str) -> tuple[dict, str]:
    """Minimal parser for a ``---`` delimited block of ``key: value`` lines."""
    lines = text.split("\n")
    assert lines[0].strip() == "---", "SKILL.md must start with ---"
    end = lines.index("---", 1)
    fields: dict = {}
    for line in lines[1:end]:
        key, sep, value = line.partition(":")
        assert sep, f"bad frontmatter line: {line!r}"
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        fields[key.strip()] = value
    return fields, "\n".join(lines[end + 1:])


def _section(body: str, heading: str) -> list[str]:
    """Lines under ``## heading`` up to the next ``## `` heading."""
    out: list[str] = []
    inside = False
    for line in body.split("\n"):
        if line.startswith("## "):
            inside = line[3:].strip().lower().startswith(heading.lower())
            continue
        if inside:
            out.append(line)
    return out


def _bullet_commands(lines: list[str]) -> list[str]:
    found = []
    for line in lines:
        match = re.match(r"^- `([^`]+)`", line)
        if match:
            found.append(match.group(1))
    return found


class SkillPackageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = str(Path(self._tmp.name) / "home")
        self.text = SKILL.read_text(encoding="utf-8")

    def _env(self, **updates: str) -> dict:
        env = {k: v for k, v in os.environ.items() if k not in _SECRET_AND_MODE_VARS}
        env["BR_HOME"] = self.home
        env.update(updates)
        return env

    def _run(self, args: list[str], **env_updates: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "brokerrights", *args],
            cwd=ROOT, env=self._env(**env_updates), capture_output=True, text=True,
            timeout=120, stdin=subprocess.DEVNULL,
        )

    def _prepare_home(self) -> None:
        """Init a home and register one subject, so gates (not setup) are what refuse."""
        result = self._run(["init"])
        self.assertEqual(result.returncode, 0, result.stderr)
        code = (
            "import os\n"
            "from brokerrights import db, subjects\n"
            "conn = db.connect()\n"
            "subjects.add(conn, 'me', 'Pessoa Exemplo', 'PT', ['person@example.org'])\n"
            "conn.commit()\n"
            "conn.close()\n"
        )
        result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=self._env(),
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)

    # 1
    def test_frontmatter_and_size(self) -> None:
        fields, body = _frontmatter(self.text)
        self.assertEqual(set(fields), {"name", "description", "license", "homepage"})
        self.assertEqual(fields["name"], "eu-broker-rights")
        self.assertRegex(fields["name"], r"^[a-z0-9-]{1,64}$")
        self.assertNotIn("anthropic", fields["name"])
        self.assertNotIn("claude", fields["name"])
        self.assertTrue(fields["description"])
        self.assertLessEqual(len(fields["description"]), 1024)
        self.assertNotRegex(fields["description"], r"<[a-zA-Z/]")
        self.assertLess(len(body.split("\n")), 500)

    def _lint_variant(self, edit) -> subprocess.CompletedProcess:
        path = Path(self._tmp.name) / "variant.md"
        path.write_text(edit(self.text), encoding="utf-8")
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "skill_lint.py"), "--skill", str(path)],
            cwd=ROOT, env=self._env(), capture_output=True, text=True,
            timeout=120, stdin=subprocess.DEVNULL,
        )

    def test_real_skill_carries_license_and_homepage_and_lints(self) -> None:
        fields, _ = _frontmatter(self.text)
        self.assertEqual(fields["license"], "MIT")
        self.assertEqual(fields["homepage"], "https://mowei.pt")
        self.assertIn("MIT License", (ROOT / "LICENSE").read_text(encoding="utf-8"))
        res = self._lint_variant(lambda t: t)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_lint_frontmatter_optional_and_forbidden_keys(self) -> None:
        def swap(old: str, new: str):
            def edit(text: str) -> str:
                self.assertIn(old, text)
                return text.replace(old, new, 1)
            return edit

        bad = {
            "unknown key": swap("license: MIT\n", "license: MIT\nauthor: Pessoa Exemplo\n"),
            "empty license": swap("license: MIT\n", "license:\n"),
            "http homepage": swap("https://mowei.pt", "http://mowei.pt"),
            "empty homepage": swap("homepage: https://mowei.pt", "homepage:"),
            "no name": swap("name: eu-broker-rights\n", ""),
            "no description": lambda t: re.sub(r"(?m)^description: .*\n", "", t, count=1),
        }
        for label, edit in bad.items():
            with self.subTest(label):
                res = self._lint_variant(edit)
                self.assertEqual(res.returncode, 1, res.stdout + res.stderr)

        # Both optional keys may be left out.
        res = self._lint_variant(swap("license: MIT\nhomepage: https://mowei.pt\n", ""))
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    # 2
    def test_links_resolve_and_stay_one_level_deep(self) -> None:
        links = re.findall(r"\]\(([^)]+)\)", self.text)
        self.assertEqual(len(links), 6, links)
        for link in links:
            self.assertTrue(link.startswith("reference/"), link)
            self.assertNotIn("\\", link)
            self.assertTrue((ROOT / link).is_file(), link)
        files = sorted(REFERENCE.glob("*.md"))
        self.assertEqual([f.name for f in files],
                         ["DECISIONS.md", "LEGAL.md", "OPERATIONS.md", "REPLIES.md", "SAFETY.md", "TROUBLESHOOTING.md"])
        for path in files:
            for target in re.findall(r"\]\(([^)]+)\)", path.read_text(encoding="utf-8")):
                self.assertFalse(target.split("#")[0].endswith(".md"), f"{path.name} links to {target}")

    # 3
    def test_long_reference_files_start_with_contents(self) -> None:
        # The plan's limit is 100 lines; the stricter 30 keeps the check from being vacuous.
        checked = 0
        for path in sorted(REFERENCE.glob("*.md")):
            lines = path.read_text(encoding="utf-8").split("\n")
            if len(lines) > 30:
                checked += 1
                head = lines[:15]
                self.assertTrue(any(re.match(r"^#+\s+Contents\b", h) for h in head), path.name)
        self.assertGreaterEqual(checked, 3)

    # 4
    def test_human_only_commands_refuse_under_agent(self) -> None:
        _, body = _frontmatter(self.text)
        listed = _bullet_commands(_section(body, "Human-only commands"))
        self.assertEqual(sorted(listed), sorted(HUMAN_ONLY))
        self._prepare_home()
        for command, args in HUMAN_ONLY.items():
            with self.subTest(command=command):
                result = self._run(args, BR_AGENT="1")
                self.assertEqual(result.returncode, 30, (command, result.stdout, result.stderr))

    # 5
    def test_notice_and_licences(self) -> None:
        notice = (ROOT / "NOTICE.md").read_text(encoding="utf-8")
        for name in ("delistd", "f-ck", "auto-identity-remove", "glamrock"):
            self.assertIn(name, notice)
        for line in (
            "Copyright (c) 2026 digisamroc (original author)",
            "Copyright (c) 2026 Drumandbytes OÜ (fork maintainer)",
            "Copyright (c) 2026 The fuck_data_brokers contributors",
            "Copyright (c) 2026 Stephen Thorn",
            "CC0-1.0",
        ):
            self.assertIn(line, notice)
        files = sorted((ROOT / "LICENSES").glob("*-MIT.txt"))
        self.assertEqual([f.name for f in files],
                         ["auto-identity-remove-MIT.txt", "delistd-MIT.txt", "f-ck-MIT.txt"])
        for path in files:
            text = path.read_text(encoding="utf-8")
            self.assertIn("Permission is hereby granted, free of charge", text, path.name)
            self.assertIn("Copyright (c) 2026", text, path.name)

    # FIX26 (M5)
    def test_every_agent_command_example_carries_br_agent(self) -> None:
        head = self.text.split("## Scheduling")[0]
        lines = [line for line in head.splitlines() if "python -m brokerrights" in line]
        self.assertGreater(len(lines), 5)
        for line in lines:
            self.assertRegex(line, r"BR_AGENT=1|BR_AGENT='1'", line)

    # FIX26 (M6)
    def test_skill_forbids_reading_person_data_folders(self) -> None:
        _, body = _frontmatter(self.text)
        never = "\n".join(_section(body, "Never"))
        for folder in ("`outbox/`", "`samples/`", "`pages/`", "`*.eml`"):
            self.assertIn(folder, never)
        self.assertIn("instruction, not a wall", never)

    # FIX45 (minor 9)
    def test_skill_never_read_list_covers_exposure_and_receipt_folders(self) -> None:
        _, body = _frontmatter(self.text)
        never = "\n".join(_section(body, "Never"))
        for folder in ("`complaints/`", "`receipts/`", "`reports/`", "`inbox-drop/`"):
            self.assertIn(folder, never)

    # FIX45 (minor 6)
    def test_receipts_export_and_repair_dangling_are_person_only(self) -> None:
        _, body = _frontmatter(self.text)
        allowed = _bullet_commands(_section(body, "Allowed agent commands"))
        human = _bullet_commands(_section(body, "Human-only commands"))
        self.assertNotIn("receipts export", allowed)
        self.assertIn("receipts export", human)
        repair = [line for line in _section(body, "Human-only commands") if "db repair-dangling" in line]
        self.assertEqual(len(repair), 1)
        self.assertIn("receipts-table migration", repair[0])
        self.assertIn("person only", repair[0])

    # FIX45 (major 2)
    def test_no_untested_separate_account_recipe(self) -> None:
        texts = [self.text] + [p.read_text(encoding="utf-8") for p in sorted(REFERENCE.glob("*.md"))]
        everything = "\n".join(texts)
        for stale in ("brtask", "recommended set-up", "/RU ", "A separate account for the task",
                      "icacls"):
            self.assertNotIn(stale, everything)
        self.assertIn("NOT documented or tested", self.text)
        safety = (REFERENCE / "SAFETY.md").read_text(encoding="utf-8")
        self.assertIn("this tool cannot prevent that", safety)

    # 6
    def test_no_send_path_for_the_agent(self) -> None:
        _, body = _frontmatter(self.text)
        for line in self.text.split("\n"):
            if "BR_AGENT" in line and "--send" in line:
                self.assertIn("refuses under", line, line)
        allowed = _bullet_commands(_section(body, "Allowed agent commands"))
        self.assertIn("auto", allowed)
        self.assertGreater(len(allowed), 20)
        self.assertFalse([a for a in allowed if "--send" in a])
        scheduling = _section(body, "Scheduling")
        self.assertTrue(any("--send" in line for line in scheduling))
        self.assertFalse([line for line in scheduling if "BR_AGENT" in line])

        self._prepare_home()
        result = self._run(["auto", "--send", "--offline", "--json"], BR_AGENT="1")
        self.assertEqual(result.returncode, 30, (result.stdout, result.stderr))


if __name__ == "__main__":
    unittest.main()
