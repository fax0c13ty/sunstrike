"""Exercise the public CLI with real SQLite data; never connect to a configured DB."""

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from filelock import FileLock

from releases import health_server


EXAMPLE = Path(__file__).resolve().parents[1] / "examples/safe-update"


class SafeUpdate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "shop data.db"
        self.models = self.root / "models.py"
        self.versions = self.root / "migrations/versions"
        self.state = self.root / ".sunstrike"
        shutil.copy(EXAMPLE / "models.py", self.models)
        self.cli("db", "init")
        self.cli("db", "makemigrations", "initial")
        self.initial = self.plan()
        self.assertFalse(self.db.exists())

    def cli(self, *args, fail=False):
        env = dict(os.environ, DATABASE_URL=f"sqlite:///{self.db}", PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run([sys.executable, "-m", "sunstrike.dev", *args], cwd=self.root,
                                env=env, capture_output=True, text=True, timeout=25)
        self.assertEqual(result.returncode, int(fail), (args, result.stdout, result.stderr))
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout + (result.stderr if fail else "")

    def plan(self):
        return json.loads(self.cli("db", "plan", "--json"))

    def seed(self):
        self.cli("db", "migrate", "--create", "--revision", self.initial["target"])
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO users(username) VALUES ('ada')")
        with self.models.open("a") as out:
            out.write("\n    display_name: Mapped[str | None] = mapped_column(String(100), nullable=True)\n")
        self.cli("db", "makemigrations", "expand")
        return self.plan()

    def test_approval_backup_and_restore(self):
        revision = self.initial["target"]
        self.cli("db", "migrate", "--revision", revision, fail=True)
        self.assertFalse(self.db.exists())
        report = self.seed()
        self.assertEqual(report["current"], revision)
        self.assertEqual(report["pending"][0]["operations"], ["add column users.display_name"])
        args = ("db", "migrate", "--revision", report["target"])
        self.cli(*args, "--digest", "stale", fail=True)
        self.cli("db", "migrate", "--revision", revision, fail=True)
        with FileLock(str(self.state / "operation.lock")):
            self.assertIn("lock", self.cli(*args, fail=True))
        self.assertEqual(self.plan(), report)
        self.assertIn("rehearsal passed", self.cli(*args, "--digest", report["digest"]))
        self.assertIn("Already", self.cli(*args))
        backups = self.cli("backup", "list").splitlines()
        self.assertEqual(len(backups), 2)
        self.cli("backup", "verify", backups[-1])
        self.cli("backup", "restore", backups[-1], "--to", str(self.db), fail=True)
        restored = self.root / "copy.db"
        self.cli("backup", "restore", backups[-1], "--to", str(restored))
        with closing(sqlite3.connect(restored)) as db:
            self.assertEqual(db.execute("SELECT * FROM users").fetchall(), [(1, "ada")])
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT * FROM users").fetchall(), [(1, "ada", None)])

    def test_failed_backup_and_failed_rehearsal(self):
        report = self.seed()
        args = ("db", "migrate", "--revision", report["target"])
        backups = self.state / "backups"
        saved = backups.rename(self.state / "saved")
        backups.touch()
        self.cli(*args, fail=True)
        backups.unlink()
        saved.rename(backups)
        file, = self.versions.glob("*_expand.py")
        source = file.read_text()
        source = source.replace("def upgrade():", "def upgrade():\n    op.create_table("
                                "'unexpected', sa.Column('x', sa.Integer()))")
        file.write_text(source.replace("op.add_column('users'", "op.add_column('missing'"))
        self.assertIn("Backup:", self.cli(*args, fail=True))
        with closing(sqlite3.connect(self.db)) as db:
            self.assertFalse(db.execute("SELECT 1 FROM sqlite_master WHERE name='unexpected'").fetchall())
            self.assertEqual(db.execute("SELECT * FROM users").fetchall(), [(1, "ada")])
        self.assertEqual(self.plan()["current"], self.initial["target"])

    def test_unversioned_and_unsafe_changes(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE legacy (id INTEGER)")
        self.assertIn("unversioned", self.cli("db", "plan", fail=True))
        file, = self.versions.glob("*.py")
        with file.open("a") as out:
            out.write("\nopen('marker', 'w').close()\n")
        self.assertIn("unsupported module", self.cli("db", "plan", fail=True))
        self.cli("db", "migrate", "--revision", self.initial["target"], fail=True)
        self.assertFalse((self.root / "marker").exists())

    @unittest.skipIf(os.name == "nt", "local executable uses a shebang")
    def test_switch_and_rollback_preserve_new_writes(self):
        report = self.seed()
        with (self.root / "sunstrike.toml").open("a") as out:
            out.write('\n[deploy]\nhook = "switch"\nhealth_path = "/ready"\n')
        hook = self.root / "switch"
        hook.write_text('#!/bin/sh\nprintf "%s" "$1" > active\n')
        hook.chmod(0o700)
        active = self.root / "active"
        blue, green = (str(health_server(self).server_port) for _ in range(2))
        for name in ("blue", "green"):
            folder = self.state / "releases" / name
            folder.mkdir(parents=True)
            (folder / "release.json").write_text(json.dumps({"accepted_revisions": [report["target"]]}))
        self.cli("deploy", "blue", "--port", blue, fail=True)
        self.cli("db", "migrate", "--revision", report["target"])
        self.cli("deploy", "blue", "--port", blue, "--dry-run")
        self.assertFalse(active.exists())
        self.cli("deploy", "blue", "--port", blue)
        self.cli("deploy", "green", "--port", green)
        self.assertEqual(active.read_text(), "green")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO users(username, display_name) VALUES ('grace','Grace')")
        self.cli("rollback")
        self.assertEqual(active.read_text(), "blue")
        self.assertEqual(len(json.loads(self.cli("releases"))), 3)
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT * FROM users ORDER BY id").fetchall(),
                             [(1, "ada", None), (2, "grace", "Grace")])


if __name__ == "__main__":
    unittest.main()
