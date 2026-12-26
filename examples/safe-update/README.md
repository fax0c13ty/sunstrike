# Safe update: add a display name without losing users

In v1, the API returns `username` as the public `display_name`. In v2, users
can choose a different name. Both versions return the same JSON fields.
Only migrations change the schema; starting FastAPI never creates or drops tables.

Use a virtual environment with a Sunstrike build that includes the `db` and
`backup` commands. Start with a fresh local SQLite file, not a shared database.
From the repository root, switch to the example directory and stay there for
all CLI and Uvicorn commands:

```sh
cd examples/safe-update
python -m pip install fastapi uvicorn 'SQLAlchemy>=2,<3' 'alembic>=1.16,<2' 'filelock>=3.13,<4'
export DATABASE_URL="sqlite:///$PWD/app.db"
```

## 1. Create the v1 schema

```sh
sunstrike db init --metadata models:Base.metadata
sunstrike db makemigrations 'initial'
sunstrike db plan
```

Review the generated migration and plan. Check that the target is the local
`app.db` and that the migration creates `users` with an integer primary key
and a unique, required `username`. Replace `REV` below with the exact revision
ID you reviewed. Start the server only after the migration succeeds.

```sh
sunstrike db migrate --revision REV --create
sunstrike backup list
uvicorn main:app --host 127.0.0.1 --port 8000
```

In a second terminal, create one user. Keep this terminal open for the v2 checks.

```sh
api=http://127.0.0.1:8000
curl -fsS "$api/health"
# {"status":"ok"}
curl -fsS -H 'Content-Type: application/json' -d '{"username":"ada"}' "$api/users"
# {"id":1,"display_name":"ada"}
curl -fsS "$api/users"
# [{"id":1,"display_name":"ada"}]
```

`/health` runs `SELECT 1` to check connectivity, not the schema. The `/users`
requests test the actual tables. Stop Uvicorn with Ctrl+C in the first terminal.
Keep the same `DATABASE_URL`, database file and migration history.

## 2. Expand the schema before starting v2

Add this field to `User` in `models.py`, directly below `username`:

```python
    display_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
```

In the first terminal, generate and inspect the change:

```sh
sunstrike db makemigrations 'add nullable display_name'
sunstrike db plan
```

Check that the upgrade only adds the nullable column. Stop if it drops or
renames anything. Existing rows will have `NULL`, and v1 can still insert
users without supplying the new field. Replace `REV` with **this new reviewed
revision ID**, not the initial one.

```sh
sunstrike db migrate --revision REV
sunstrike backup list
```

## 3. Switch to v2 and verify the old row

Make these three changes in `main.py`:

```diff
 class UserCreate(BaseModel):
     username: str = Field(min_length=1, max_length=64)
+    display_name: str | None = Field(default=None, min_length=1, max_length=100)

 def public_user(user: User) -> PublicUser:
-    return PublicUser(id=user.id, display_name=user.username)
+    return PublicUser(id=user.id, display_name=user.display_name or user.username)

 def create_user(data: UserCreate, db: Database) -> PublicUser:
-    user = User(username=data.username)
+    user = User(username=data.username, display_name=data.display_name)
```

Restart the server in the first terminal:

```sh
uvicorn main:app --host 127.0.0.1 --port 8000
```

In the second terminal, read Ada **before** making any new writes. The same
ID and name should still be present. Then check that a new name is persisted:

```sh
curl -fsS "$api/health"
# {"status":"ok"}
curl -fsS "$api/users"
# [{"id":1,"display_name":"ada"}]
curl -fsS -H 'Content-Type: application/json' \
  -d '{"username":"grace","display_name":"Grace Hopper"}' "$api/users"
# {"id":2,"display_name":"Grace Hopper"}
curl -fsS "$api/users"
# [{"id":1,"display_name":"ada"},{"id":2,"display_name":"Grace Hopper"}]
```

## 4. Contract later, if needed

If v2 fails, run v1 against the expanded schema. It ignores the new column;
dropping it would lose the new names. Keep the fallback while names are
optional. To make them required later, retire all v1 writers, ensure every
new write supplies a name, backfill missing names from `username`, and verify
that no nulls remain. Only then plan and review a separate `NOT NULL`
migration. Remove the fallback after the constraint is in place.
