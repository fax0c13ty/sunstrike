# Python storage and raw commands

Use `sunstrike.Broker` for blocking UTF-8 calls and `sunstrike.AsyncBroker`
for awaited calls on one event loop. Both connect lazily to a running broker.
The namespace defaults to empty. A nonempty namespace has trailing slashes
removed before `/` is appended to prefix keys, queues and watch filters.
This is a naming convention, not access control.

- `with Broker()` uses one locked TCP command socket at `127.0.0.1:6380`
  with no timeout by default. `close()` releases it; another call reconnects.
- `async with AsyncBroker()` pools up to 8 connections. Its 0.5-second
  request timeout includes waiting for a slot. `socket_path` selects a Unix
  socket; otherwise use TCP (`host` defaults to `127.0.0.1`). If neither
  path nor port is supplied, resolution is `SUNSTRIKE_SOCKET`, then
  `SUNSTRIKE_PORT`, then port 6380. `await close()` is final.
  The pool skips connections already known to be closed before sending.
  A disconnect during a command can still raise an error: writes are never
  retried automatically because the broker might have applied them already.

## Values and deadlines

`get` returns text or `None` for missing or expired keys. `delete` returns
1 if removed, otherwise 0. `set` returns `True` and replaces both value and
deadline. Omit `ttl` for no expiry. With `nx=True`, an existing key is left
untouched and the result is `False`. Durations are positive integers with
`ms`, `s`, `m`, `h` or `d` suffixes, up to `365d`. `pttl` returns remaining
milliseconds rounded up, -1 for no expiry or -2 for absence.

```python
from sunstrike import Broker

with Broker(namespace="shop") as db:
    if db.set("quote:7", "19.95", ttl="5m", nx=True):
        print("Created quote")
    print(db.get("quote:7"), db.pttl("quote:7"))
    print(db.command("KEYS", "shop/quote:"))
```

Only `AsyncBroker` has `incr` and `expire` helpers. Increment starts from
zero if absent, adds 1 by default and preserves an existing deadline.
Invalid signed 64-bit integers and overflow are errors. `expire` accepts
a duration or integer **seconds** and returns 1 if updated, 0 if absent.

```python
import asyncio
from sunstrike import AsyncBroker

async def main():
    async with AsyncBroker(namespace="shop") as db:
        print(await db.incr("views"))
        await db.expire("views", 60)
        print(await db.command("GET", "shop/views"))  # bytes or None

asyncio.run(main())
```

## Raw requests and failures

`command` takes separate tokens for one reply, **without prefixing**.
Use `command("HELP")` for server syntax, `command("INCRBY", "shop/views", "2")`
for a sync increment or `command("GETDEL", "shop/quote:7")` to read and
remove atomically. Sync tokens and text replies are `str`; async tokens
may be `bytes`, `str` or `int` and text replies are `bytes`. Other replies
are integers, `None` or lists. Empty calls, `USE`, `SUBSCRIBE` and `WATCH`
raise `ValueError`.

Server errors raise `sunstrike.BrokerError`. Handle transport failures,
timeouts and decoding errors separately. Neither client replays failed
requests: a lost reply does not mean the write failed.

See `sunstrike docs queues` and `sunstrike docs events`.
