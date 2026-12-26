# Sunstrike for Python

For `sunstrike dev`, HTTP caching, assets and Studio, see the [FastAPI guide](../../docs/fastapi.md).

Use `sunstrike docs` for the offline [manual](sunstrike/manual/llms.txt) or
`sunstrike docs api --json` for the SDK contract. The standalone SDK includes
the manual and `sunstrike init --ai` but not the native executables or Studio.
Install the full team wheel instead if you want the complete stack.

## Schema upgrades

Install this SDK with `python -m pip install '.[db]'` for SQLite or
`'.[postgres]'` for PostgreSQL (also install `pg_dump` and `pg_restore`).
See `sunstrike docs database` for reviewed Alembic migrations and snapshots,
`sunstrike docs deploy` for code-only rollback and the
[FastAPI walkthrough](../../examples/safe-update/README.md) for a data-preserving update.

## Async client

```python
from sunstrike import AsyncBroker

async def visit():
    async with AsyncBroker(namespace="demo") as db:
        await db.set("status", "ready", ttl="1m")
        return await db.incr("visits")
```

Use a single pool per event loop. By default it opens up to eight connections
to `SUNSTRIKE_SOCKET`, or `SUNSTRIKE_PORT` on localhost (default `6380`).
An explicit `port=` or `socket_path=` overrides autodetection. The default
timeout is 0.5 seconds including pool wait. `command(*args)` accepts bytes,
strings and integers, returns raw bytes for strings, and ignores the namespace.

## Synchronous client

Python 3.10+ (3.10 requires `tomli` for CLI discovery). Run `python -m pip install .` here,
or use the package directly with `python smoke.py 6380` against a running broker.

```python
from sunstrike import Broker

with Broker(port=6380, namespace="demo") as db:
    db.set("status", "ready", ttl="5m", nx=True)  # False if already present
    print(db.get("status"), db.pttl("status"))
    db.delete("status")

    db.push("render", "poster.png")  # optional delay="1s"
    if job := db.take("render", lease="30s"):
        print(job.payload)
        db.ack("render", job.receipt)  # not the ID returned by push
    print(db.depth("render"))  # includes delayed and leased jobs

    with db.subscribe("news") as messages, db.watch("user/") as changes:
        print(db.publish("news", "hello"))  # subscriber count
        print(next(messages))  # ["message", "news", "hello"]
        db.set("user/42", "online")
        print(next(changes))   # ["change", "demo/user/42", action]

    @db.task("welcome")
    def welcome(data):
        print("Hello", data["name"])

    db.enqueue("welcome", {"name": "Sam"})
    db.worker("welcome", once=True)
```

Keys, watch prefixes and queues get `demo/`; channels are literal. Use UTF-8
strings for raw values. `get` and nonblocking `take` return `None` on a miss.
`enqueue` encodes one JSON value. Pass `deduplication_key="welcome:42"` to
coalesce submissions while outstanding. For async jobs use
`await db.worker("welcome", handler)` on `AsyncBroker`. Continuous workers
renew leases, retry JSON and handler failures three times with exponential
backoff, then transfer to `welcome:dead`. Set `retries`, `retry_delay` and
`dead_letter` to override. One-shot handlers propagate exceptions unless
`retries` is explicit. Make handlers idempotent even with renewal.

Each subscription waits for acknowledgment before returning and owns a separate
socket. Iterate with `for event in messages` and use `with` or `close()` for
each stream. Reads block unless you set `Broker(timeout=5)` (seconds).
After a connection failure the next command reconnects, but failed commands
are never replayed. Reopen disconnected subscriptions explicitly.
