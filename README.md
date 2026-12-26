![Sunstrike — Build features, not infrastructure.](docs/sunstrike.svg)

[**Quick start**](#quick-start) · [AI agents](#ai-agents) · [FastAPI](docs/fastapi.md) · [React + Vite](#try-react-and-typescript) · [Studio](dashboard/) · [Broker commands](docs/commands.md) · [**Русский**](README.ru.md)

# Sunstrike for FastAPI

**One command starts your API, a shared cache, a job broker and a live dashboard.**
If your project uses Vite, Sunstrike starts it too and proxies `/api` to FastAPI.
No Redis server, Docker setup or separate proxy config required.

```sh
sunstrike dev
```

| When you need to… | Use |
| --- | --- |
| Cache a public response across Uvicorn workers | [`@sun.cache("5m")`](docs/fastapi.md#cache-public-responses) |
| Move slow work out of a request | [`await sun.enqueue("render", job)` and a worker](#run-a-worker) |
| Find slow endpoints and check cache hits | [Sunstrike Studio](dashboard/) |
| Demo a built SPA without a Node server | [`sunstrike serve`](#try-react-and-typescript) |
| Update a live schema without replacing the database | [Reviewed migrations and rollback](#updating-a-live-application) |

Underneath is a [C++20 broker](#standalone-broker) with expiring keys, leased
queues and pub/sub. Use it directly from [Python](sdk/python/),
[TypeScript](sdk/typescript/) or [C++](#integrate).

## Quick start

> **Private team preview.** Install the wheel for your commit, not a package
> of the same name from PyPI. [Team builds and testing](docs/team-builds.md)

Use 64-bit Python 3.10+ (3.12 recommended). Open **Actions → Team wheels**,
select the agreed commit and download the artifact for your platform from
a successful job. Extract the ZIP into `wheel/` inside your project. Keep
just one `.whl` there. No compiler is needed. The package includes Studio,
the Python SDK, the C++ broker and the CLI. Pip downloads Python dependencies.

| Your machine | Artifact target |
| --- | --- |
| Linux x86-64, glibc 2.28+ | `manylinux_x86_64` |
| macOS 13+ Apple Silicon | `macosx_arm64` |
| macOS 13+ Intel | `macosx_x86_64` |
| Windows x64 (experimental) | `win_amd64` |

**macOS / Linux**

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install ./wheel/sunstrike-*.whl
```

**Windows PowerShell**

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install (Get-Item .\wheel\sunstrike-*.whl).FullName
```

Alternatively, from a source checkout, `python -m pip install .` builds
the same package locally with a C++20 compiler.

For a new project, use this as `main.py`:

```python
from fastapi import FastAPI
from sunstrike import Sunstrike

app = FastAPI()
sun = Sunstrike(app)

@app.get("/api/products")
@sun.cache("5m")
async def products() -> list[str]:
    return ["poster", "sticker"]
```

```sh
sunstrike dev
```

Open [your API](http://127.0.0.1:8000/api/products), [Swagger](http://127.0.0.1:8000/docs)
and [Studio](http://127.0.0.1:8080). If the project includes an installed Vite
frontend, open [the frontend](http://127.0.0.1:5173). Press `Ctrl+C` or run
`sunstrike stop` in another terminal from the same project directory.
If multiple stacks are running there, use `sunstrike stop --port 8000`
with the selected app's actual FastAPI port.

## Background mode

Start from the project directory. `-d` waits for the services to start,
then returns the terminal. Use `sunstrike serve -d` for a built SPA.

```sh
sunstrike dev -d
sunstrike status       # process IDs, ports and uptime
sunstrike ps           # all local stacks for this user
sunstrike logs -f      # Ctrl+C stops following, not the app
sunstrike restart      # restart Uvicorn, Studio and Vite, not the broker
sunstrike stop
```

`restart` briefly interrupts requests. It reuses the original settings
and keeps the broker running, including in-memory queues and cached data.
`stop` ends the whole stack. Start with `--data-dir ./sunstrike-data` to
retain broker state across stops. See `sunstrike docs cli` for details.

## AI agents

The team wheel includes an English [manual](llms.txt), [Python signatures](sdk/python/sunstrike/manual/api.md)
and [agent skill](skills/sunstrike/SKILL.md). No checkout, running broker,
GitHub account or network connection is required after installation.

```sh
sunstrike docs                    # list topics
sunstrike docs queues             # read one topic
sunstrike docs api --json         # names, parameters and async flags
sunstrike docs --path             # local files, including llms.txt
sunstrike docs --all              # full manual, also available as llms-full.txt
```

For tools that cannot run commands, attach [llms-full.txt](llms-full.txt).
For project-local instructions, run these **optional** commands from your
application root, reviewing the preview first:

```sh
sunstrike init --ai --dry-run
sunstrike init --ai
```

This manages only a marked section of `AGENTS.md`, `CLAUDE.md` and
`.github/copilot-instructions.md`. It creates the Cursor rule and local
skill only if missing. Check the diff. Reload your agent if needed; file
discovery depends on the tool. No agent or MCP service is installed.

Try: *Read `sunstrike docs start` and `sunstrike docs queues`. Add a
public cached GET and a separate JSON worker. Verify MISS, HIT and the
worker's result without adding external services.*

## Run the source demo

For development on Sunstrike itself on Linux or macOS, use CMake 3.20+ and the editable SDK.
From the repository root:

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --parallel
python3 -m venv build/fastapi-env
source build/fastapi-env/bin/activate
python -m pip install -e 'sdk/python[fastapi]'
sunstrike dev --no-frontend --workers 2
```

Open [Studio](http://127.0.0.1:8080) and [API docs](http://127.0.0.1:8000/docs).
Try the same request twice in a second terminal:

```sh
curl -i http://127.0.0.1:8000/products
curl -i http://127.0.0.1:8000/products
```

Look for `X-Sunstrike-Cache: MISS`, then `HIT`. Studio reports requests,
latency percentiles, errors and cache outcomes over the last minute. Press
`Ctrl+C` in the first terminal to stop the stack.

### Recover from a process exit

```sh
sunstrike dev --data-dir ./sunstrike-data --workers 2
# In a second terminal:
sunstrike doctor
```

After startup, the launcher restarts a failed broker, Uvicorn, Studio or Vite
on its original port. The default is five attempts per service with backoff.
Set `--restart-limit 0` to opt out. Without `--data-dir`, a replacement
broker starts empty. This is not failover to a second machine.
Use `sunstrike doctor --health-path /health --json` if your app implements a
read-only readiness route. See `sunstrike docs cli` for custom ports and
restart limits. Start queue consumers separately and make jobs idempotent.

### Try React and TypeScript

With the Python environment active and the previous stack stopped, install
the [sample frontend](examples/frontend/) once with Node.js 22.12+ and npm:

```sh
npm --prefix examples/frontend ci
sunstrike dev --reload
```

Open [the cache inspector](http://127.0.0.1:5173) and click **Replay request**.
Vite handles HMR and proxies `/api` to FastAPI. No project config is rewritten.

For a demo, stop `dev`, build once, and serve both the SPA and API on
[port 8000](http://127.0.0.1:8000) without running Node:

```sh
npm --prefix examples/frontend run build
sunstrike serve
```

See [fullstack mode](docs/fastapi.md#fullstack-mode) for custom ports,
prefixes, proxy rules and SPA routing.

To override auto-discovery, run `sunstrike dev main:app --reload`. Use `--workers 2`
instead of `--reload` to test a shared cache. Only opt in public, read-only
GET routes. See the [FastAPI guide](docs/fastapi.md) for cache eligibility,
invalidation, static files, and failure behavior.

## Standalone broker

If you only need the broker, run the two CMake commands above, then:

```sh
./build/sunstrike
```

When the server prints `READY 127.0.0.1:6380`, open a second terminal:

```sh
./build/sunstrike-cli PING
./build/sunstrike-cli SET demo/status "waiting for worker" TTL 5m
./build/sunstrike-cli GET demo/status
```

Expect `PONG`, `OK`, and `waiting for worker`. Run `./build/sunstrike-cli`
without arguments for an interactive prompt. Use `HELP` to list commands.
By default, stopping the server discards its data.

## Run a worker

With the server running, try the bundled Python client. Python 3.10+ is enough;
there is nothing to install.

```sh
PYTHONPATH=sdk/python python3 - <<'PY'
from sunstrike import Broker

with Broker(namespace="demo") as app:
    @app.task("render")
    def render(job):
        app.set("status", f"Rendered {job['file']}", ttl="5m")

    app.enqueue("render", {"file": "poster.png"})
    app.worker("render", once=True)
    print(app.get("status"))
PY
```

On an empty queue this prints `Rendered poster.png`. The worker acknowledges
only after the handler returns successfully. If it exits early, the job becomes
available again after its lease. **A job can run more than once.** Use a stable
job ID and make external side effects idempotent.

For a continuous consumer, put a sync or async `render(job)` function in
`tasks.py` and run `sunstrike worker tasks:render render --broker-port 6380`.
Workers renew live leases, retry reported failures after 1, 2 and 4 seconds,
then transfer the original payload to `render:dead`. Use `--retries 0` to
skip retries. `once=True` preserves exception propagation unless retries
are explicit. `deduplication_key="poster:42"` on `enqueue` suppresses
duplicate submissions while the job is outstanding, not after ACK.
See `sunstrike docs queues` for raw delivery and failure semantics.

To see changes as they happen, run `./build/sunstrike-cli WATCH demo/` in
another terminal before running the example. Use `Ctrl+C` to stop watching.

## Choose the right primitive

| Use case | Commands | What happens |
| --- | --- | --- |
| Cache a result | `SET`, `GET`, `PTTL` | Values can expire. `NX` avoids overwriting an existing key. |
| Distribute work | `QPUSH`, `QTAKE`, `QACK` | One worker holds a lease. A late ACK cannot remove a redelivered job. |
| Notify live listeners | `PUBLISH`, `SUBSCRIBE` | Each connected subscriber receives the message. There is no replay. |
| React to KV changes | `WATCH` | A prefix stream reports writes, deletes, expiry, and eviction. |
| Group application data | `USE`, `KEYS`, `QUEUES` | Slash-separated prefixes organize names; they do not enforce access control. |

## Inspect a running broker

`sunstrike dev` includes Studio. For a standalone broker, run with Python 3.10+:

```sh
python3 dashboard/server.py
```

Open [127.0.0.1:8080](http://127.0.0.1:8080/). The [local console](dashboard/)
shows logical memory usage, keys, TTLs, and queue depths. You can edit text
values and enqueue jobs. It uses the bundled Python SDK, with no Node build.

## Keep data across restarts

Start the server with a dedicated directory and an optional logical byte budget:

```sh
./build/sunstrike --data-dir ./sunstrike-data --max-bytes 16777216
```

Use the same directory on restart. Only one process can own it. `SAVE` creates
a checkpoint. Unacknowledged jobs are ready for redelivery after recovery;
previous receipts no longer work. TTLs and delayed jobs account for downtime.

Writes synchronously commit checksummed operations rather than serializing
all resident data. Checkpoints still block the broker during recovery, `SAVE`,
graceful shutdown and journal rotation at 16 MiB. Use `--max-clients 256`
to raise the default limit of 128 connections on the server, `dev` or `serve`.

**Before upgrading to 1.6**, stop the old broker and copy its entire data
directory. Startup reads previous images and deltas, then writes a new
snapshot that older binaries cannot read. Test on a copy first. Update
the broker before enabling new worker commands.

The memory budget evicts least-recently-used KV entries, never queued jobs.
Writes that cannot fit return an error. The budget is not a process RSS limit.
See [operational details](docs/commands.md#operating-limits).

## Integrate

- **[Python 3.10+](sdk/python/)** — sync and async clients, task decorators, subscriptions, and JSON workers.
- **[Node.js 20+ / TypeScript](sdk/typescript/)** — typed ESM client, async workers, and event callbacks.
- **[RESP2](docs/commands.md)** — binary-safe requests and pipelining. See the [redis-py example](examples/worker.py).
- **[C++20](include/sunstrike/broker.hpp)** — use the core without sockets, serialization, or a background thread.

For CMake consumers, add the source tree and link just the core:

```cmake
add_subdirectory(path/to/sunstrike-broker EXCLUDE_FROM_ALL)
target_link_libraries(my_app PRIVATE sunstrike_core)
```

```cpp
#include <sunstrike/broker.hpp>

int main() {
    using namespace std::chrono_literals;
    sunstrike::Broker broker;
    broker.set("status", "ready", 5min);
    return broker.get("status") == "ready" ? 0 : 1;
}
```

Keep each `Broker` on one thread or synchronize access externally. Call
`sweep()` periodically to reclaim expired data during idle periods.

## Implementation and verification

The [TCP and Unix socket loop](src/server.cpp) feeds an incremental [RESP2 parser](src/protocol.cpp).
The [command layer](src/commands.cpp) validates requests and dispatches them to
the [storage engine](src/broker.cpp). The [journal](src/journal.cpp) owns file
locking, record validation, and atomic snapshot replacement.

```sh
ctest --test-dir build --output-on-failure
python3 benchmarks/bench.py -n 1000 --warmup 100
```

CTest runs core, metrics and journal tests. With Python available at configure time it
also exercises real sockets, the CLI, restart recovery, and, on Python 3.10+,
the Python SDK. The [benchmark](benchmarks/) starts an isolated in-memory server.
The [Node SDK](sdk/typescript/) has a separate build and smoke suite.

To test the FastAPI integration, use the activated environment from Quick start:

```sh
python -m pip install -e 'sdk/python[fastapi,test]'
python tests/assets.py
python tests/spa.py
python tests/fastapi_integration.py
python tests/memoize.py
python tests/stability.py --seconds 60
python tests/dev_stack.py
```

After installing and building the sample frontend, run `python tests/fullstack.py`
for real Vite, HTTP and WebSocket proxy, static serving and shutdown checks.
The stability check starts a disposable broker and verifies delivery,
acknowledgements, counters and cleanup while clients reconnect. It does
not guarantee exactly-once delivery after a failure.

## Updating a live application

The database tools are optional. Install the **actual wheel path** with
an extra, e.g. `python -m pip install './wheel/NAME.whl[db]'` for SQLite
or `[postgres]` for PostgreSQL. PostgreSQL also needs `pg_dump` and
`pg_restore`. Try the [working FastAPI example](examples/safe-update/README.md)
on a fresh local database before using these commands on a server.

```sh
# Development only, with DATABASE_URL pointing at your development database
sunstrike db init --metadata models:Base.metadata
sunstrike db makemigrations "add nullable display name"
sunstrike db plan
```

Commit the reviewed migrations, not database files. On staging, then on the
target host, confirm the database and replace `REV` and `DIGEST` with the
values you reviewed. Add `--create` only to initialize a new SQLite file.

```sh
sunstrike db current
sunstrike db plan
sunstrike db migrate --revision REV --digest DIGEST
sunstrike backup list
```

The CLI blocks unsupported or destructive upgrades, backs up the SQL
database and verifies the copy before applying eligible changes. SQLite
also rehearses on a restored copy. PostgreSQL archive readability is not
a restore test. Keep independent off-host backups and test restoring them.

For prepared blue-green releases, `sunstrike deploy green --port 8002 --dry-run`
checks the candidate. Remove `--dry-run` to call your configured proxy hook.
`sunstrike rollback` switches back only to a healthy, compatible process.
It **does not restore the old database**: new writes stay in place. Your
process manager and proxy must keep both services running and drain requests.
See [database operations](sdk/python/sunstrike/manual/database.md) and
[release setup](sdk/python/sunstrike/manual/deploy.md), also available
offline with `sunstrike docs database` and `sunstrike docs deploy`.

## Scope

Sunstrike is a single-node, local service for trusted environments.
There is no authentication, TLS, replication, or failover. Do not expose the
broker or dashboard to an untrusted network. RESP2 describes the wire format;
Sunstrike is not a drop-in Redis replacement.
