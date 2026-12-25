"""Run with python tests/ai_init.py."""

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk" / "python"))
from sunstrike import ai_init


RULE = ".cursor/rules/sunstrike.mdc"
SKILL = ".agents/skills/sunstrike/SKILL.md"
SHARED = ("AGENTS.md", "CLAUDE.md", ".github/copilot-instructions.md")


class InitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "project"
        self.root.mkdir()
        self.skill = Path(tmp.name) / "SKILL.md"
        self.skill.write_bytes(b"---\nname: sunstrike\ndescription: Test\n---\n# Skill\n")
        source = patch.object(ai_init, "_SKILL", self.skill)
        source.start()
        self.addCleanup(source.stop)

    def init(self, **kwargs):
        with redirect_stdout(io.StringIO()) as output:
            ai_init.init_ai(self.root, **kwargs)
        return output.getvalue()

    def test_plan_and_install(self):
        plan = self.init(dry_run=True)
        self.assertEqual(list(self.root.iterdir()), [])
        self.init()
        for name in (*SHARED, RULE, SKILL):
            self.assertIn(name, plan)
            path = self.root / name
            if name == SKILL:
                self.assertEqual(path.read_bytes(), self.skill.read_bytes())
                continue
            text = path.read_text(encoding="utf-8")
            if name == RULE:
                self.assertIn("alwaysApply: true", text)
            for command in ("sunstrike docs", "sunstrike docs --json", "sunstrike docs --all",
                            "sunstrike docs cache"):
                self.assertIn(f"`{command}`", text)
        self.assertEqual(self.init().count("unchanged"), 5)

    def test_refresh_only_managed_lines(self):
        path = self.root / "AGENTS.md"
        original = b"# Project\r\nCustom notes"
        path.write_bytes(original)
        self.init()
        installed = path.read_bytes()
        self.assertTrue(installed.startswith(original + b"\r\n\r\n"))
        self.assertNotIn(b"\n", installed.replace(b"\r\n", b""))
        extra = b"\r\nKeep this too"
        path.write_bytes(installed.replace(b"sunstrike docs", b"old docs") + extra)
        self.init(dry_run=True)
        self.assertIn(b"old docs", path.read_bytes())
        self.init()
        self.assertEqual(path.read_bytes(), installed + extra)

    def test_existing_rule_and_skill_are_owned_by_user(self):
        for name in (RULE, SKILL):
            path = self.root / name
            path.parent.mkdir(parents=True)
            path.write_bytes(b"custom\r\n")
        self.init()
        for name in (RULE, SKILL):
            self.assertEqual((self.root / name).read_bytes(), b"custom\r\n")

    def test_malformed_blocks_stop_before_writing(self):
        path = self.root / SHARED[-1]
        path.parent.mkdir()
        start = b"<!-- sunstrike:start -->\n"
        end = b"<!-- sunstrike:end -->\n"
        for data in (start, end, end + start, start + end + start + end, b"text " + start + end):
            with self.subTest(data=data):
                path.write_bytes(data)
                with self.assertRaises(RuntimeError):
                    self.init()
                self.assertEqual(path.read_bytes(), data)
                self.assertFalse((self.root / "AGENTS.md").exists())

    def test_file_and_directory_symlinks(self):
        for name, target in (("CLAUDE.md", self.skill), (".agents", self.root.parent)):
            link = self.root / name
            try:
                link.symlink_to(target, target_is_directory=target.is_dir())
            except OSError:
                self.skipTest("symlinks unavailable")
            with self.assertRaisesRegex(RuntimeError, "symlink"):
                self.init()
            self.assertTrue(link.is_symlink())
            link.unlink()
        self.assertFalse((self.root / "AGENTS.md").exists())

    def test_unknown_text_encoding_is_not_corrupted(self):
        path = self.root / "CLAUDE.md"
        original = "Existing instructions".encode("utf-16")
        path.write_bytes(original)
        with self.assertRaises(RuntimeError):
            self.init()
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse((self.root / "AGENTS.md").exists())


if __name__ == "__main__":
    unittest.main()
