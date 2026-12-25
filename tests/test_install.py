"""Runs install.sh against a temporary home folder."""

import json
import os
import pty
import subprocess
import tempfile
import unittest
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent


class Install(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name) / "my home"
        self.home.mkdir()
        self.program = self.home / ".local/bin/claudusag"
        self.config = self.home / ".config/claudusag/config.json"
        self.env = {"HOME": str(self.home), "PATH": os.environ["PATH"], "SHELL": "/bin/zsh"}

    def run_it(self, *args, answer=None):
        command = ["sh", str(PROJECT / "install.sh"), *args]
        stdin = subprocess.DEVNULL
        if answer is not None:
            ours, stdin = pty.openpty()
            self.addCleanup(os.close, ours)
            self.addCleanup(os.close, stdin)
            os.write(ours, answer.encode())
        return subprocess.run(
            command, env=self.env, stdin=stdin, capture_output=True, text=True, timeout=30
        )

    def theme(self):
        return json.loads(self.config.read_text())["theme"]

    def left(self):
        return sorted(str(p.relative_to(self.home)) for p in self.home.rglob("*") if p.is_file())

    def test_asks_for_the_theme(self):
        for answer, want in (("light\n", "light"), ("\n", "light"), ("pink\nD\n", "dark")):
            result = self.run_it(answer=answer)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.theme(), want)
        self.assertTrue(os.access(self.program, os.X_OK))
        self.assertIn(".zshrc", result.stdout)

    def test_installed_program_runs(self):
        self.run_it("--theme", "light")
        result = subprocess.run(
            [str(self.program), "--once"], env=self.env, capture_output=True, text=True, timeout=30
        )
        self.assertIn("Claude usage", result.stdout, result.stderr)

    def test_uninstall_leaves_nothing(self):
        self.run_it("--theme", "dark")
        cache = self.home / ".cache/claudusag"
        cache.mkdir(parents=True)
        for name in ("usage.json", "usage.tmp", "lock"):
            (cache / name).write_text("{}")
        for _ in range(2):  # the second time there is nothing to do
            result = self.run_it("--uninstall")
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.left(), [])
        self.assertFalse(cache.exists() or self.config.parent.exists())

    def test_uninstall_keeps_files_of_others(self):
        self.run_it("--theme", "dark")
        (self.config.parent / "notes.txt").write_text("mine")
        self.assertIn("Kept", self.run_it("--uninstall").stdout)
        self.assertEqual(self.left(), [".config/claudusag/notes.txt"])

    def test_different_program_is_untouched(self):
        self.program.parent.mkdir(parents=True)
        self.program.write_text("something else")
        for args in (("--theme", "dark"), ("--uninstall",)):
            self.assertNotEqual(self.run_it(*args).returncode, 0)
        self.assertEqual(self.program.read_text(), "something else")
        self.assertEqual(self.left(), [".local/bin/claudusag"])

    def test_old_symlink_target_is_untouched(self):
        old = self.home / "old.py"
        old.write_text("# claudusag - a small live indicator, old copy")
        self.program.parent.mkdir(parents=True)
        self.program.symlink_to(old)
        self.assertEqual(self.run_it("--theme", "dark").returncode, 0)
        self.assertFalse(self.program.is_symlink())
        self.assertIn("old copy", old.read_text())

    def test_bad_use_changes_nothing(self):
        for args in ((), ("--theme",), ("--theme", "pink"), ("--what",)):
            self.assertNotEqual(self.run_it(*args).returncode, 0)
        self.assertEqual(self.left(), [])


if __name__ == "__main__":
    unittest.main()
