"""Linear Alembic upgrades. Only generation imports the application's metadata."""

import hashlib
import importlib
import re
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

import sqlalchemy as sa
from alembic import autogenerate, command
from alembic.config import Config
from alembic.migration import MigrationContext

from . import _backup
from ._migration_guard import inspect_revision

_ENV = """from alembic import context
context.configure(connection=context.config.attributes["connection"])
with context.begin_transaction():
    context.run_migrations()
"""


def database_url(value):
    url = sa.engine.make_url(value)
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+psycopg")
    if url.drivername not in ("sqlite", "postgresql+psycopg") or not url.database:
        raise ValueError("Use sqlite:///file.db or postgresql+psycopg://.../database")
    if url.drivername == "sqlite":
        if (url.database == ":memory:" or url.query or url.database.startswith("file:")
                or url.host or url.username or url.password or url.port):
            raise ValueError("Use a local SQLite file, not a URI or in-memory database")
        url = url.set(database=str(Path(url.database).resolve()))
    return url


@contextmanager
def connection(url, *, write=False, create=False, lock=False):
    sqlite = url.drivername == "sqlite"
    if sqlite:
        path = Path(url.database)
        if not path.exists() and not write:
            # Planning an initial revision must not create a file.
            engine = sa.create_engine("sqlite://")
        else:
            if not path.exists() and not create:
                raise ValueError("SQLite database missing; check the path or use migrate --create")
            mode = ("rwc" if create else "rw") if write else "ro"
            engine = sa.create_engine("sqlite:///" + path.as_uri() + f"?mode={mode}&uri=true")
    else:
        engine = sa.create_engine(url, connect_args={"connect_timeout": 10})
    try:
        with engine.begin() as db:
            if sqlite:
                db.exec_driver_sql("PRAGMA foreign_keys=ON")
                if write:
                    # sqlite3 legacy mode does not begin a transaction for DDL.
                    db.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                if not write:
                    db.exec_driver_sql("SET TRANSACTION READ ONLY")
                db.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
                db.exec_driver_sql("SET LOCAL statement_timeout = '120s'")
                if lock and not db.scalar(sa.text(
                    "SELECT pg_try_advisory_xact_lock(1398099539, hashtext(current_database()))"
                )):
                    raise RuntimeError("Another Sunstrike deployment holds the database lock")
            yield db
    finally:
        engine.dispose()


def current(db):
    heads = MigrationContext.configure(db).get_current_heads()
    if len(heads) > 1:
        raise ValueError("Database has multiple Alembic heads; resolve branches first")
    return heads[0] if heads else None


def generate(db, directory, metadata, message):
    module, _, attr = metadata.partition(":")
    sys.path.insert(0, str(Path.cwd()))
    try:
        model = importlib.import_module(module)
        for name in attr.split("."):
            model = getattr(model, name)
    finally:
        sys.path.pop(0)
    if not isinstance(model, sa.MetaData) or not model.tables:
        raise ValueError("Expected nonempty SQLAlchemy MetaData, e.g. models:Base.metadata")
    ctx = MigrationContext.configure(db)
    changes = autogenerate.produce_migrations(ctx, model)
    if changes.upgrade_ops.is_empty():
        return "No model changes"
    up = autogenerate.render_python_code(changes.upgrade_ops, migration_context=ctx)
    down = autogenerate.render_python_code(changes.downgrade_ops, migration_context=ctx)
    parent = current(db)
    revision = hashlib.sha256(f"{parent}\n{up}\n{down}".encode()).hexdigest()[:16]
    slug = re.sub("[^a-z0-9]+", "_", message.lower()).strip("_")[:48] or "change"
    path = directory / f"{revision}_{slug}.py"
    source = (f"{message!r}\nfrom alembic import op\nimport sqlalchemy as sa\n\n"
              f"revision = {revision!r}\ndown_revision = {parent!r}\n\n"
              f"def upgrade():\n    {up}\n\n\ndef downgrade():\n    {down}\n")
    compile(source, str(path), "exec")
    with path.open("x", encoding="utf-8", newline="\n") as out:
        out.write(source)
    return f"Created {path}. Review the file and run sunstrike db plan."


def plan(db, directory, stage):
    if not directory.is_dir():
        raise ValueError(f"Missing {directory}. Run sunstrike db init or check your checkout.")
    versions = stage / "versions"
    versions.mkdir()
    by_parent = {}
    seen = set()
    for path in sorted(directory.glob("*.py")):
        if path.name == "__init__.py":
            continue
        # Inspect and run the same bytes, without project env.py or stale bytecode.
        copy = versions / path.name
        copy.write_bytes(path.read_bytes())
        rev = inspect_revision(copy)
        if rev.revision in seen or rev.down_revision in by_parent:
            raise ValueError("Duplicate or branched migration history")
        seen.add(rev.revision)
        by_parent[rev.down_revision] = (rev, copy)
    applied = current(db)
    if applied and applied not in seen:
        raise ValueError("Database revision not in this checkout; refusing to change it")
    blocked = []
    if not applied and set(sa.inspect(db).get_table_names()) - {"alembic_version"}:
        blocked.append("Existing unversioned tables: reconcile an Alembic baseline before upgrading")
    pending = []
    parent = None
    already_applied = bool(applied)
    digest = hashlib.sha256()
    while parent in by_parent:
        rev, copy = by_parent.pop(parent)
        if already_applied:
            # Already applied migrations need only their graph metadata.
            copy.write_text(f"revision = {rev.revision!r}\ndown_revision = {parent!r}\n",
                            encoding="utf-8")
            already_applied = rev.revision != applied
        else:
            digest.update(hashlib.sha256(copy.read_bytes()).digest())
            pending.append({"revision": rev.revision, "operations": rev.operations})
            blocked.extend(f"{rev.revision}: {reason}" for reason in rev.blocked)
        parent = rev.revision
    if by_parent:
        raise ValueError("Disconnected migration history or missing parent revision")
    return {"current": applied, "target": parent, "pending": pending,
            "blocked": blocked, "digest": digest.hexdigest()}


def _upgrade(db, stage, revision):
    (stage / "env.py").write_text(_ENV, encoding="utf-8")
    config = Config()
    config.set_main_option("script_location", str(stage).replace("%", "%%"))
    config.attributes["connection"] = db
    command.upgrade(config, revision)
    if current(db) != revision:
        raise RuntimeError("Migration did not reach requested revision")
    if db.dialect.name == "sqlite" and db.exec_driver_sql("PRAGMA foreign_key_check").first():
        raise RuntimeError("Foreign key validation failed")


def migrate(db, url, backups, stage, report, args):
    if report["target"] != args.revision or (args.digest and args.digest != report["digest"]):
        raise ValueError("Reviewed target or digest differs from this plan; run db plan again")
    if not report["pending"]:
        return "Already at requested revision"
    backup = _backup.create(url.render_as_string(hide_password=False), backups)
    print(f"Backup: {backup}", flush=True)
    print(_backup.verify(backup), flush=True)
    if url.drivername == "sqlite":
        with tempfile.TemporaryDirectory() as temp:
            rehearsal = Path(temp) / "rehearsal.db"
            _backup.restore(backup, rehearsal)
            with connection(url.set(database=str(rehearsal)), write=True) as scratch:
                _upgrade(scratch, stage, args.revision)
        print("SQLite rehearsal passed", flush=True)
    _upgrade(db, stage, args.revision)
    return f"Applied {args.revision}"
