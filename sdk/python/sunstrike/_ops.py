"""CLI for reviewed database changes and local release switches."""

import json
import os
from contextlib import nullcontext
from pathlib import Path
import re
import sys
import tempfile

from . import _backup, _releases
from .discovery import tomllib


def add_parser(modes):
    db = modes.add_parser("db", help="plan and apply reviewed Alembic revisions")
    sub = db.add_subparsers(dest="action", required=True)
    init = sub.add_parser("init", help="create sunstrike.toml and migrations/versions")
    init.add_argument("--metadata", default="models:Base.metadata")
    make = sub.add_parser("makemigrations", help="generate a revision from development models")
    make.add_argument("message")
    for name in ("plan", "current"):
        sub.add_parser(name).add_argument("--json", action="store_true")
    migrate = sub.add_parser("migrate", help="back up and upgrade to the reviewed head")
    migrate.add_argument("--revision", required=True)
    migrate.add_argument("--digest", help="require the exact pending file set from db plan")
    migrate.add_argument("--create", action="store_true", help="allow creation of a missing SQLite file")
    backup = modes.add_parser("backup", help="create and verify database snapshots")
    sub = backup.add_subparsers(dest="action", required=True)
    sub.add_parser("create")
    sub.add_parser("list")
    sub.add_parser("verify").add_argument("file", type=Path)
    restore = sub.add_parser("restore", help="restore SQLite to a new file only")
    restore.add_argument("file", type=Path)
    restore.add_argument("--to", required=True, type=Path)
    deploy = modes.add_parser("deploy", help="switch to an already running local release")
    deploy.add_argument("release", nargs="?")
    deploy.add_argument("--port", type=int)
    deploy.add_argument("--dry-run", action="store_true", help="plan only; do not invoke the proxy hook")
    modes.add_parser("rollback", help="switch traffic back; never downgrade the database")
    modes.add_parser("releases", help="show successful local switches")


def _init(metadata):
    if not re.fullmatch(r"[\w.]+:[\w.]+", metadata):
        raise ValueError("Use --metadata module:Base.metadata")
    path = Path("sunstrike.toml")
    if path.exists():
        raise ValueError("sunstrike.toml exists; configure [database] manually, no files replaced")
    Path("migrations/versions").mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as out:
        out.write(f'[database]\nmetadata = "{metadata}"\nurl_env = "DATABASE_URL"\n'
                  'migrations = "migrations/versions"\nbackups = ".sunstrike/backups"\n')
    print("Created sunstrike.toml. Set DATABASE_URL; do not commit credentials or backups.")


def _settings():
    path = Path("sunstrike.toml")
    if not path.exists():
        return {}, {}
    with path.open("rb") as stream:
        config = tomllib.load(stream)
    for key in ("database", "deploy"):
        section = config.get(key, {})
        if not isinstance(section, dict) or not all(isinstance(v, str) and v.strip()
                                                    for v in section.values()):
            raise ValueError(f"Expected nonempty strings in [{key}]")
    return config.get("database", {}), config.get("deploy", {})


def _backup_command(args, backups):
    if args.action == "list":
        for path in sorted(backups.glob("sunstrike-*")):
            if path.suffix in (".dump", ".sqlite3"):
                print(path)
    elif args.action == "verify":
        print(_backup.verify(args.file))
    else:
        _backup.restore(args.file, args.to)
        print(f"Restored a separate copy: {args.to}")


def _show(report, as_json):
    if as_json:
        print(json.dumps(report))
        return
    print(f"Database: {report['database']}")
    print(f"Current: {report['current'] or 'base'}")
    if "target" in report:
        print(f"Target: {report['target'] or 'base'}\nDigest: {report['digest']}")
        for item in report["pending"]:
            print(f"{item['revision']}: {', '.join(item['operations']) or 'no operations'}")
        for reason in report["blocked"]:
            print(f"BLOCKED: {reason}")


def _check_live_schema(root, report):
    if not report["pending"] or not os.path.lexists(root / "release-state.json"):
        return
    live = _releases.history(root)[-1]["release"]
    try:
        _releases.check_schema(root, live, report["target"])
    except RuntimeError as exc:
        report["blocked"].append(str(exc))


def _database_command(args, settings, deploy, backups, root):
    # Keep db extras optional, including for --help and offline docs.
    from alembic.util.exc import CommandError
    from filelock import FileLock, Timeout
    from sqlalchemy.exc import SQLAlchemyError

    from . import _migrations as migrations

    env = settings.get("url_env", "DATABASE_URL")
    if not os.getenv(env):
        raise ValueError(f"Set {env} to a SQLite or PostgreSQL URL")
    try:
        url = migrations.database_url(os.environ[env])
    except SQLAlchemyError:
        raise ValueError(f"Invalid database URL in {env}") from None
    label = (url.database if url.drivername == "sqlite"
             else f"postgresql://{url.host or 'local'}:{url.port or 5432}/{url.database}")
    directory = Path(settings.get("migrations", "migrations/versions"))
    action = args.action if args.mode == "db" else args.mode
    dry = action == "deploy" and args.dry_run
    lock = action in ("deploy", "rollback", "migrate", "makemigrations", "backup") and not dry
    if (action in ("deploy", "rollback") and not dry or "root" in deploy) and not root.is_dir():
        raise ValueError("Prepare [deploy].root and its releases directory first")
    if action == "deploy" and (not args.release or not args.port) and not (
            dry and args.release is None and args.port is None):
        raise ValueError("Use sunstrike deploy RELEASE --port PORT [--dry-run]")
    if action == "migrate" and args.create and url.drivername != "sqlite":
        raise ValueError("--create is for a new SQLite file only")
    if url.drivername == "sqlite" and not Path(url.database).exists():
        if action in ("deploy", "rollback", "current"):
            raise ValueError("SQLite database missing; check the path")
        if action == "migrate" and args.create:
            if os.path.lexists(root / "release-state.json"):
                raise ValueError("Refusing to create a missing database for an active deployment")
            # Validate approval before creating a new file.
            with tempfile.TemporaryDirectory() as tmp, migrations.connection(url) as db:
                report = migrations.plan(db, directory, Path(tmp))
                if (report["blocked"] or report["target"] != args.revision
                        or args.digest and report["digest"] != args.digest):
                    raise ValueError("Cannot initialize database from this plan; run db plan again")
    if lock:
        root.mkdir(parents=True, exist_ok=True)
    mutex = FileLock(str(root / "operation.lock"), timeout=0) if lock else nullcontext()
    try:
        with mutex:
            if action == "backup":
                path = _backup.create(url.render_as_string(hide_password=False), backups)
                print(path)
                print(_backup.verify(path))
                return 0
            with tempfile.TemporaryDirectory() as tmp, migrations.connection(
                    url, write=action == "migrate", create=getattr(args, "create", False), lock=lock) as db:
                if action == "current":
                    _show({"database": label, "current": migrations.current(db)}, args.json)
                    return 0
                if action == "rollback":
                    hook, health = _proxy(deploy)
                    result = _releases.rollback(root, health, hook, migrations.current(db))
                else:
                    report = migrations.plan(db, directory, Path(tmp))
                    report["database"] = label
                    _check_live_schema(root, report)
                    if action == "plan" or dry:
                        return _preview(args, report, deploy, root)
                    if report["blocked"]:
                        raise ValueError("Blocked migration: " + "; ".join(report["blocked"]))
                    if action == "migrate":
                        result = migrations.migrate(db, url, backups, Path(tmp), report, args)
                    elif report["pending"]:
                        raise ValueError("Pending revisions; review db plan and migrate separately first")
                    elif action == "makemigrations":
                        metadata = settings.get("metadata", "models:Base.metadata")
                        result = migrations.generate(db, directory, metadata, args.message)
                    else:
                        hook, health = _proxy(deploy)
                        result = _releases.activate(root, args.release, args.port, health, hook, report["current"])
        print(result)
        return 0
    except Timeout:
        raise RuntimeError("Another Sunstrike operation holds the deployment lock") from None
    except SQLAlchemyError as exc:
        raise RuntimeError(f"{type(exc).__name__}: check database settings, connectivity and schema") from None
    except CommandError as exc:
        raise RuntimeError(f"Alembic: {exc}") from None


def _preview(args, report, deploy, root):
    _show(report, getattr(args, "json", False))
    if report["blocked"]:
        return 1
    if args.mode == "deploy" and args.release:
        if report["pending"]:
            raise ValueError("Migrate separately before checking the running candidate")
        hook, health = _proxy(deploy)
        _releases.preview(root, args.release, args.port, health, hook, report["target"])
        print("Candidate ready. No traffic switched.")
    return 0


def _proxy(deploy):
    if not deploy.get("hook"):
        raise ValueError("Set [deploy].hook to an executable proxy switch script")
    return Path(deploy["hook"]), deploy.get("health_path", "/health")


def run(args):
    try:
        if args.mode == "db" and args.action == "init":
            _init(args.metadata)
            return 0
        settings, deploy = _settings()
        backups = Path(settings.get("backups", ".sunstrike/backups"))
        root = Path(deploy.get("root", ".sunstrike"))
        if args.mode == "backup" and args.action != "create":
            _backup_command(args, backups)
            return 0
        if args.mode == "releases":
            print(json.dumps(_releases.history(root), indent=2))
            return 0
        return _database_command(args, settings, deploy, backups, root)
    except ImportError as exc:
        print(f"Missing {exc.name}. Install the team wheel with [db] or [postgres] "
              "and check your metadata imports.", file=sys.stderr)
    except (OSError, ValueError, RuntimeError, AttributeError, SyntaxError) as exc:
        print(f"sunstrike {args.mode}: {exc}", file=sys.stderr)
    return 1
