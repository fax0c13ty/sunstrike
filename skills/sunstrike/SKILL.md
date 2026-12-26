---
name: sunstrike
description: Use when integrating or debugging Sunstrike in FastAPI, Vite, Python workers, Node or C++, including caching, queues, Studio, database migrations, backups and release switches.
---

# Sunstrike

## Identify the integration

Check the project's app entry point, environment, existing clients and worker
processes. Prefer the installed manual over assumptions based on Redis:

- `sunstrike docs` lists topics. Read one with `sunstrike docs cache` or
  `sunstrike docs api --json`. Use `sunstrike docs --path` to locate the
  manual or `sunstrike docs --all` to read it together.
- Topics: `start`, `fastapi`, `cache`, `storage`, `queues`, `events`, `assets`,
  `monitoring`, `cli`, `recipes`, `troubleshooting`, `typescript`, `cpp`,
  `database`, `deploy`, `commands`, `api`.
- Without the CLI, inspect the available SDK source or examples. Verify methods
  on the actual client before suggesting code.
- For requested project setup, preview `sunstrike init --ai --dry-run`.
  Review existing instructions before applying `sunstrike init --ai`.
- For running stacks use `sunstrike doctor --json` with actual ports. Add
  `--health-path /health` only if the app defines that read-only route.
  Service restarts do not preserve in-memory data. See `sunstrike docs cli`.
- For background operation use `sunstrike dev -d` or `sunstrike serve -d`.
  Inspect `sunstrike ps --json`, `sunstrike status --json` and
  `sunstrike logs -n 50` before restarting anything. `sunstrike restart`
  interrupts HTTP services but leaves the broker running. `sunstrike stop`
  stops the entire stack. Run controls from the launch directory; select
  by FastAPI port with `--port` when needed.

## Preserve data during upgrades

- Read `sunstrike docs database` and `sunstrike docs deploy`. Generate
  revisions only in development. Review the files, `sunstrike db current`
  and `sunstrike db plan --json` before proposing an upgrade.
- Do not assume `--data-dir` protects SQL data or uploads. Do not create a
  missing production database, stamp an unknown schema, or replay writes.
- Use `sunstrike deploy --dry-run` for planning, not to apply migrations.
  Ask for explicit approval for the target environment and reviewed plan
  before changing a live database or routing traffic. Use the reviewed
  revision and digest; keep old writers compatible.
- `rollback` is a proxy switch, never a database restore. A database
  snapshot cannot include later writes. Restore to a separate target.

## Wire up a local app

Reuse the existing FastAPI instance. Configure Sunstrike once before routes.
For a new `main.py`:

```python
from fastapi import FastAPI
from sunstrike import Sunstrike

app = FastAPI()
sun = Sunstrike(app, namespace="catalog")

@app.get("/api/items")
@sun.cache("30s", tag="items")
async def items():
    return ["poster"]
```

Run `sunstrike dev` for discovery. With an explicit target, add the Vite
project explicitly: `sunstrike dev main:app --frontend frontend --reload`.
Use same-origin `/api` URLs. For a built frontend, stop dev and run
`sunstrike serve main:app --frontend frontend/dist`.

## Choose the smallest primitive

- **Public GET:** Place `@sun.cache` below the route decorator. Do not cache
  personalised responses or side effects. Use `await sun.invalidate("items")`
  after a successful write. For pure async JSON functions use `@sun.memoize`.
- **Temporary state:** `await sun.set("draft/42", "text", ttl="5m")` then
  `await sun.get("draft/42")`. Handle missing values. This is not session
  middleware. The integration namespace scopes caches, not raw keys or queues.
- **Background work:** `await sun.enqueue("render", {"id": "42"})` sends JSON.
  Run a separate synchronous `Broker` process on the same port. Register a
  regular function with `@broker.task("render")` and call `broker.worker("render")`.
  Alternatively run `sunstrike worker tasks:render render` with a plain sync
  or async function or use `await db.worker("render", handler)` on AsyncBroker.
  Continuous workers renew leases, retry reported errors three times and move
  exhausted work to `render:dead`. Raw `take` requires manual renewal and ACK.
  Use stable business IDs; `deduplication_key` covers outstanding jobs only.
  Before upgrading to 1.6, stop and copy the data directory. The new snapshot
  written at startup is not readable by old binaries.
- **Live events:** `await sun.publish("updates", "42")` reaches current
  subscribers only. Use synchronous `Broker.subscribe` for messages or
  `Broker.watch` for key changes off the event loop. Bridge to browsers through
  application-owned WebSockets or SSE. Re-read state after reconnecting.

## Verify

Repeat an anonymous GET with identical headers and query. Expect
`X-Sunstrike-Cache: MISS` then `HIT` on a cold cache. Check Studio for latency
and cache outcomes. Test invalidation or job completion, not just HTTP success.
Use `--workers 2` instead of `--reload` to test multiple API processes.

Keep the broker and Studio local to trusted users. No authentication, TLS,
replication or failover is built in. State is in memory unless persistence is
configured. RESP framing does not imply Redis command compatibility.
