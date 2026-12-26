"""End-to-end CLI test for the disposable service in database.yml only."""

import json
import os
from pathlib import Path
import subprocess
import tempfile


MODELS = """\
from sqlalchemy import String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

class Base(DeclarativeBase):
    pass

class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
"""


def main():
    if (os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("SUNSTRIKE_ISOLATED_POSTGRES_CI") != "1"):
        raise SystemExit("Only run with SUNSTRIKE_ISOLATED_POSTGRES_CI=1 in isolated GitHub Actions CI")
    if "DATABASE_URL" in os.environ or "PGHOSTADDR" in os.environ or "PGSERVICE" in os.environ:
        raise SystemExit("Refusing inherited database connection settings")

    import psycopg

    # Require this run's bootstrap database; never accept a user-supplied URL.
    port = int(os.environ["SUNSTRIKE_POSTGRES_PORT"])
    run_id = int(os.environ["GITHUB_RUN_ID"])
    server = f"sunstrike_ci:ci_only@127.0.0.1:{port}"
    source = f"postgresql://{server}/sunstrike_migration_test"
    restore = f"postgresql://{server}/sunstrike_restore_test"
    # Creation must fail if either name is already in use. The service owns cleanup.
    with psycopg.connect(f"postgresql://{server}/sunstrike_ci_{run_id}", autocommit=True) as conn:
        conn.execute("CREATE DATABASE sunstrike_migration_test TEMPLATE template0")
        conn.execute("CREATE DATABASE sunstrike_restore_test TEMPLATE template0")

    exercise(source, restore)


def exercise(source, restore):
    import psycopg

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        project.mkdir()
        env = dict(os.environ, HOME=tmp,
                   DATABASE_URL=source.replace("postgresql://", "postgresql+psycopg://"))

        def cli(*args):
            return subprocess.check_output(["sunstrike", *args], cwd=project, env=env, text=True)

        def migrate(message):
            cli("db", "makemigrations", message)
            plan = json.loads(cli("db", "plan", "--json"))
            target = plan["target"]
            assert isinstance(target, str) and target.strip(), plan
            assert plan["blocked"] == [], plan
            cli("db", "migrate", "--revision", target)
            return target

        models = project / "models.py"
        models.write_text(MODELS, encoding="utf-8")
        cli("db", "init", "--metadata", "models:Base.metadata")
        initial = migrate("initial")
        with psycopg.connect(source) as conn:
            conn.execute("INSERT INTO users (id, name) VALUES (1, 'Ada')")

        before = set(root.rglob("*.dump"))
        models.write_text(
            MODELS + "    email: Mapped[str | None] = mapped_column(String(255), nullable=True)\n",
            encoding="utf-8",
        )
        second = migrate("add_email")
        assert second != initial
        with psycopg.connect(source) as conn:
            assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [(second,)]
            assert conn.execute("SELECT id, name, email FROM users").fetchall() == [(1, "Ada", None)]
            column = conn.execute("""
                SELECT is_nullable, character_maximum_length FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'users' AND column_name = 'email'
            """).fetchone()
            assert column == ("YES", 255), column

        listing = cli("backup", "list")
        new = set(root.rglob("*.dump")) - before
        assert len(new) == 1, (new, listing)
        archive = new.pop()
        assert archive.name in listing and archive.stat().st_size > 0, listing
        subprocess.run(["pg_restore", "--exit-on-error", "--no-password", "--dbname", restore, archive],
                       check=True)
        with psycopg.connect(restore) as conn:
            # The automatic snapshot must contain the pre-migration schema and row.
            assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [(initial,)]
            assert conn.execute("SELECT id, name FROM users").fetchall() == [(1, "Ada")]
    print("PostgreSQL migrations, backup and restore passed.")


if __name__ == "__main__":
    main()
