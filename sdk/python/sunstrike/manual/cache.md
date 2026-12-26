# Shared response and function caching

Use `@sun.cache` for public GET responses and `@sun.memoize` for pure async
computations. Invalidate a shared tag **after** a successful write. This
example keeps the write in a service function, not an open HTTP endpoint.

```python
from fastapi import FastAPI
from sunstrike import Sunstrike

app = FastAPI()
sun = Sunstrike(app, namespace="shop:catalogue")

@app.get("/price/{sku}")
@sun.cache("5m", stale="30s", tag="prices")
async def price(sku: str):
    return {"cents": await sun.get(f"price:{sku}")}

async def update_price(sku: str, cents: int):
    await sun.set(f"price:{sku}", str(cents))
    await sun.invalidate("prices")
```

Invalidation rotates a generation across workers and both decorators in this
cache namespace. Old entries expire naturally. In-flight requests can return
old data but cannot refill the new generation. Writes and invalidation are
not atomic: invalidation errors propagate, so handle them separately from a
failed write. This does not purge browser caches.

## Policy and concurrency

Both decorators default to `ttl="1m"` (also positional) and `tag=None`
(module plus qualified function name). Only HTTP accepts `stale`, default
`None`. Use positive integer strings without leading zeros followed by `ms`,
`s`, `m`, `h` or `d`. Maximum duration and combined TTL plus stale: 365 days.

`X-Sunstrike-Cache` describes the HTTP lookup:

- `MISS`: a worker acquired the lease and stored the result. Waiters follow
  one lease for up to `wait=2.0` seconds by default. If it ends without
  a cached result, they run uncached. Choose a `Sunstrike` lease longer than the expected
  work (default `lease="15s"`). Expiry or eviction can duplicate work.
- `HIT`: replay the stored body and headers without calling the handler.
- `STALE`: after TTL, serve old bytes during the extra window. The lease
  owner refreshes after sending the body, not on a timer. Refresh failure
  does not extend expiry.
- `BYPASS`: lookup or write failure, contention timeout or unsuitable response.
  A failed write triggers a best-effort release of that owner's lock only.
  Early skips may omit the header. Cache failures do not retry the handler
  or suppress its errors.

## HTTP eligibility

Register directly on the app after setup, with `@app.get` above `@sun.cache`.
Never cache personalised, permission-dependent or side-effecting handlers.
Keys include namespace, tag generation, policy durations, scheme, root path,
path, raw query (order matters) and all values of Host, Accept, Accept-Language,
Accept-Encoding and Origin. Other custom identity headers do not vary the key.

- Dependencies, body/header/cookie parameters and injected request, connection,
  response, background tasks or security scopes skip caching.
- Only GET with Content-Length absent or exactly `0` qualifies. Authorization,
  Proxy-Authorization, Cookie, X-API-Key, Range, Transfer-Encoding, Cache-Control,
  Pragma, If-Match, If-None-Match, If-Modified-Since, If-Unmodified-Since
  and If-Range bypass it.
- Store only buffered byte responses with status 200 and no background task.
  Allowed headers: Content-Type, Content-Length, Content-Language, Content-Encoding,
  ETag, Last-Modified, Cache-Control and Vary. Set-Cookie or any extra header
  disqualifies the response. Vary may list only the five keyed headers.
  Cache-Control containing `private`, `no-store`, `no-cache` or `max-age=0`
  prevents storage. Other max-age values do not set the broker TTL.

If an entry cannot be decoded, the reader conditionally removes only the
bytes it read. A concurrent replacement wins. The reader checks again once
and uses normal miss coordination; persistent decode errors bypass caching.

## Memoization

```python
from fastapi import FastAPI
from sunstrike import Sunstrike

app = FastAPI()
sun = Sunstrike(app, namespace="shop:totals")

@sun.memoize(ttl="2m")
async def total(prices: list[int]) -> int:
    return sum(prices)
```

Sync functions raise `TypeError` at decoration. Use JSON-native arguments
and results with finite numbers and string object keys. Unsupported inputs
(including tuples) skip lookup; unsupported results are returned uncached.
Keys distinguish qualified function names, positional arguments and the
order of keyword arguments. Omitted defaults and explicit arguments can differ.
The new key format ignores memoized results from 1.3.0; they expire naturally.

Both caches skip encoded payloads over 1 MiB minus 1 KiB, including HTTP
header metadata. Internal `__sun:` keys count towards storage even when
hidden in Studio. See `sunstrike docs monitoring`.
