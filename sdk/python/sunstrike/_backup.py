"""Local database snapshots. Publish only complete files, never replace a path."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import time


def _checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check(path: Path, copy: Path) -> None:
    expected = Path(f"{path}.sha256").read_text(encoding="ascii").strip()
    if not copy.stat().st_size or _checksum(copy) != expected:
        raise ValueError("Empty backup or SHA-256 checksum mismatch")


def _sqlite_backup(source: Path, target: Path) -> None:
    deadline = time.monotonic() + 300

    def progress(status, remaining, total):
        # backup() retries BUSY and LOCKED indefinitely, even with connect(timeout=...).
        if status in (5, 6) or time.monotonic() > deadline:
            raise TimeoutError("SQLite backup locked or timed out")

    try:
        uri = source.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db, closing(sqlite3.connect(target)) as out:
            db.backup(out, pages=256, progress=progress)
    except sqlite3.Error as exc:
        raise RuntimeError(f"SQLite backup failed: {exc}") from exc


def _pg_env(url: str) -> dict[str, str]:
    try:
        from sqlalchemy.engine import make_url
        from sqlalchemy.exc import ArgumentError
    except ImportError:
        raise RuntimeError("PostgreSQL URL parsing requires SQLAlchemy") from None
    try:
        db = make_url(url)
    except (ArgumentError, ValueError):
        raise ValueError("Invalid PostgreSQL URL") from None
    if not db.database or db.query.keys() - {"sslmode"}:
        raise ValueError("Provide a PostgreSQL database name; only sslmode is supported")
    settings = {"PGDATABASE": db.database, "PGHOST": db.host, "PGPORT": db.port,
                "PGUSER": db.username, "PGPASSWORD": db.password, "PGSSLMODE": db.query.get("sslmode")}
    return {**os.environ, **{k: str(v) for k, v in settings.items() if v is not None}}


def _pg(*args: str, stdout=subprocess.DEVNULL, env=None) -> None:
    try:
        subprocess.run(args, env=env, stdin=subprocess.DEVNULL, stdout=stdout,
                       stderr=subprocess.DEVNULL, check=True, timeout=300)
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"{args[0]} timed out") from None
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"{args[0]} failed (exit {exc.returncode})") from None


def create(url: str, directory: Path) -> Path:
    if url.startswith("sqlite:///"):
        name = url.removeprefix("sqlite:///")
        if not name or name == ":memory:" or "?" in name:
            raise ValueError("Expected a file-backed SQLite URL without query options")
        source = Path(name)
        if not source.is_file():
            raise FileNotFoundError(source)
        suffix = ".sqlite3"
    elif url.startswith("postgresql+psycopg://"):
        env = _pg_env(url)
        suffix = ".dump"
    else:
        raise ValueError("Expected a sqlite:/// or postgresql+psycopg:// URL")

    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = directory / f"sunstrike-{stamp}{suffix}"
    with TemporaryDirectory(dir=directory) as tmp:
        data = Path(tmp) / "backup"
        data.touch(mode=0o600)
        if suffix == ".sqlite3":
            _sqlite_backup(source, data)
        else:
            with data.open("wb") as stream:
                _pg("pg_dump", "--format=custom", "--no-password", stdout=stream, env=env)
        checksum = Path(tmp) / "checksum"
        checksum.write_text(_checksum(data) + "\n", encoding="ascii")
        os.link(data, path)
        try:
            os.link(checksum, f"{path}.sha256")
        except OSError:
            path.unlink()
            raise
    return path


def verify(path: Path) -> str:
    if path.suffix == ".dump":
        _check(path, path)
        # Read the archive into a discarded SQL script, without connecting to a server.
        _pg("pg_restore", "--file=-", str(path.absolute()))
        return "PostgreSQL checksum verified; archive readable (restore not tested)"
    with TemporaryDirectory() as tmp:
        restore(path, Path(tmp) / "check.sqlite3")
    return "SQLite checksum verified; restored copy passed integrity_check"


def restore(path: Path, destination: Path) -> None:
    if path.suffix != ".sqlite3":
        raise ValueError("Only SQLite .sqlite3 backups can be restored")
    for suffix in ("", "-wal", "-shm", "-journal"):
        if os.path.lexists(f"{destination}{suffix}"):
            raise FileExistsError(f"Refusing to overwrite {destination}{suffix}")
    with TemporaryDirectory(dir=destination.parent) as tmp:
        copy = Path(tmp) / "restored"
        copy.touch(mode=0o600)
        shutil.copyfile(path, copy)
        _check(path, copy)
        try:
            with closing(sqlite3.connect(copy)) as db:
                if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("SQLite integrity check failed")
        except sqlite3.Error as exc:
            raise ValueError(f"SQLite integrity check failed: {exc}") from exc
        os.link(copy, destination)
