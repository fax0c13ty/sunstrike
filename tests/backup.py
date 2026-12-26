"""Run with python tests/backup.py. PostgreSQL tools are never executed."""

from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk" / "python"))
from sunstrike import _backup as backup


class BackupTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "my #1.db"
        self.url = f"sqlite:///{self.source}"
        self.directory = self.root / "backups"
        self.target = self.root / "restored.db"

    def snapshot(self):
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE items (id INTEGER)")
            db.execute("INSERT INTO items VALUES (1)")
            db.commit()
            db.execute("INSERT INTO items VALUES (2)")
            return backup.create(self.url, self.directory)

    def test_live_snapshot(self):
        path = self.snapshot()
        self.assertIn("integrity_check", backup.verify(path))
        backup.restore(path, self.target)
        with closing(sqlite3.connect(self.target)) as db:
            self.assertEqual(db.execute("SELECT * FROM items").fetchall(), [(1,)])
        with self.assertRaises(FileExistsError):
            backup.restore(path, self.source)
        with self.assertRaises(FileExistsError):
            backup.restore(path, self.target)
        stale = self.root / "new.db-wal"
        stale.write_bytes(b"unrelated")
        with self.assertRaises(FileExistsError):
            backup.restore(path, self.root / "new.db")
        self.assertEqual(stale.read_bytes(), b"unrelated")

    def test_missing_source(self):
        with self.assertRaises(FileNotFoundError):
            backup.create(self.url, self.directory)
        self.assertFalse(self.source.exists())
        with self.assertRaises(ValueError):
            backup.create("sqlite:///:memory:", self.directory)

    def test_timeout_leaves_no_output(self):
        with patch.object(backup, "time") as clock:
            clock.monotonic.side_effect = [0, 301]
            with self.assertRaises(TimeoutError):
                self.snapshot()
        self.assertFalse(list(self.directory.iterdir()))

    def test_bad_checksum_and_bad_database(self):
        path = self.snapshot()
        sidecar = Path(f"{path}.sha256")
        path.write_bytes(b"not a database")
        with self.assertRaisesRegex(ValueError, "checksum"):
            backup.restore(path, self.target)
        self.assertFalse(self.target.exists())
        sidecar.write_text(hashlib.sha256(path.read_bytes()).hexdigest())
        with self.assertRaisesRegex(ValueError, "integrity"):
            backup.verify(path)
        with self.assertRaises(ValueError):
            backup.restore(path, self.target)
        self.assertFalse(self.target.exists())
        sidecar.unlink()
        with self.assertRaises(FileNotFoundError):
            backup.verify(path)

    def test_exclusive_publication(self):
        with patch.object(backup, "datetime") as clock:
            clock.now.return_value.strftime.return_value = "fixed"
            path = self.snapshot()
            with self.assertRaises(FileExistsError):
                backup.create(self.url, self.directory)
            backup.verify(path)
            path.unlink()
            with self.assertRaises(FileExistsError):
                backup.create(self.url, self.directory)
            self.assertFalse(path.exists())
            self.assertTrue(Path(f"{path}.sha256").is_file())

    @patch("sunstrike._backup.subprocess.run")
    def test_postgresql(self, run):
        url = "postgresql+psycopg://user:private%40pw@host:5433/app?sslmode=require"

        def dump(args, **kwargs):
            self.assertIn("--format=custom", args)
            self.assertIn("--no-password", args)
            self.assertNotIn("private", str(args))
            env = kwargs["env"]
            self.assertEqual(env["PGPASSWORD"], "private@pw")
            self.assertEqual(env["PGDATABASE"], "app")
            self.assertEqual(env["PGSSLMODE"], "require")
            kwargs["stdout"].write(b"archive")

        run.side_effect = dump
        path = backup.create(url, self.directory)
        run.side_effect = None
        self.assertIn("restore not tested", backup.verify(path))
        self.assertEqual(run.call_args.args[0][0], "pg_restore")
        with self.assertRaises(ValueError):
            backup.restore(path, self.target)
        self.assertFalse(self.target.exists())
        run.side_effect = subprocess.CalledProcessError(1, "pg_dump", stderr=b"private")
        with self.assertRaises(RuntimeError) as error:
            backup.create(url, self.directory)
        self.assertNotIn("private", str(error.exception))
        self.assertEqual(len(list(self.directory.iterdir())), 2)


if __name__ == "__main__":
    unittest.main()
