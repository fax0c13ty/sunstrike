# Reviewed schema changes and SQL backups

Install the team's **local** wheel with `[db]` for SQLite or `[postgres]`
for PostgreSQL. Both include SQLAlchemy 2, Alembic and filelock. PostgreSQL
also needs the psycopg 3 driver (included in that extra) and compatible
`pg_dump` and `pg_restore` binaries on PATH. Use a PostgreSQL client at
least as new as the server. No database driver is needed to read this page.

## Start in development

Run from the project root. Use a dedicated development database with the
same dialect and extensions as production. Export `DATABASE_URL` through
your environment; never commit credentials. Supported URLs: `sqlite:///app.db`
(relative file), `sqlite:////absolute/path/app.db` and synchronous
`postgresql+psycopg://user@host/dbname` (`postgresql://` is normalized by
the CLI). Only `sslmode` is accepted as a PostgreSQL backup URL option.

```sh
export DATABASE_URL="sqlite:///$PWD/app.db"
sunstrike db init --metadata models:Base.metadata
sunstrike db makemigrations "initial"
sunstrike db plan --json
```

`init` creates `migrations/versions` and `sunstrike.toml`, never replacing
an existing configuration. If you already have a config, add this section:

```toml
[database]
metadata = "models:Base.metadata"
url_env = "DATABASE_URL"
migrations = "migrations/versions"
backups = ".sunstrike/backups"
```

Only `makemigrations` imports the metadata module. Keep that module free
of startup side effects and import all models before exposing `Base.metadata`.
Generation compares tables with the live development schema and writes a
draft Python revision. Review both directions by hand. Autogeneration is
not complete: e.g. a rename may look like a drop and add. Commit the
reviewed revision and config, not databases, `.sunstrike/` or credentials.
Do not generate migrations on production. Never edit an applied revision.

`db current` reports the database and revision. `db plan` shows current
and target revisions, pending operations, blocking reasons and a digest
of the pending files in order. Both accept `--json`. Planning does not
execute revision files or project env.py. A blocked plan exits nonzero.
Check the database identity as well as the digest. For **first creation**
of a missing SQLite file only, add `--create` to `db migrate`.

## Apply a reviewed change

```sh
sunstrike db current
sunstrike db plan
sunstrike db migrate --revision REV --digest DIGEST
sunstrike db current
```

Replace REV and DIGEST with the reviewed target and digest. The revision
is required. Supplying the digest additionally rejects changes to pending
file contents. Deploy code separately; `dev`, `serve` and `deploy` never
run migrations. No implicit downgrade or force option exists.

Only linear, trusted Alembic scripts using the standard `op` and `sa`
imports and the default schema are supported. The static check allows a
small subset: new tables with simple columns, primary and unique constraints,
nullable column additions without defaults and ordinary nonunique indexes.
It rejects drops, renames, custom SQL, unknown operations, unsupported types,
foreign keys, branches and merges. A database with existing tables and no
revision requires a separately verified baseline, not automatic stamping.
Use a reviewed native Alembic process for changes outside this subset.
This is not a Python sandbox, a full drift detector or a guarantee of
application compatibility. Even additive DDL can lock large tables.

The migration takes a nonblocking deployment file lock and uses a SQLite
immediate transaction or PostgreSQL advisory transaction lock. All launchers
must share the same deployment root. Other tools do not honor these locks.
Before DDL, a new database backup is made and checked. SQLite rehearses
the upgrade on a restored copy, then applies it in a transaction. Schedule
a write window: SQLite writers may wait throughout backup and rehearsal.
PostgreSQL uses a 5s lock timeout and 120s statement timeout. Rehearse on
staging with representative data before deploying. A failure should be
investigated with `db current` and `db plan`, not a blind retry.

## Backup and recovery

```sh
sunstrike backup create
sunstrike backup list
sunstrike backup verify PATH
sunstrike backup restore PATH --to ./recovered.db
```

PATH is a listed `.sqlite3` or `.dump` path. Retain its `.sha256` sidecar.
Use a private directory on a filesystem supporting hard links. Copy both
files off-host and manage retention separately. These snapshots cover the
SQL database only, not uploaded files, broker state, secrets or releases.

SQLite uses the online backup API. Verification restores a temporary copy
and runs `integrity_check`. Restore writes a **new** file only and refuses
existing destinations and journal companions. Inspect and reconcile the
copy before any manual cutover. PostgreSQL verification checks the checksum
and archive readability, **not** live restore. Use `pg_restore --exit-on-error`
against a separate empty database, test data and permissions there, and
maintain independent point-in-time recovery where needed. A backup cannot
include later writes. Do not restore it just to roll back a release.
