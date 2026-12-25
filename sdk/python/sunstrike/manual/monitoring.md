# HTTP monitoring and broker metrics

`Sunstrike(app)` enables HTTP monitoring by default. Open Studio at
`http://127.0.0.1:8080` with `sunstrike dev` or `sunstrike serve`.
`--dashboard-port` changes the port; `--no-dashboard` stops the UI, not
collection. `Sunstrike(app, monitor=False)` stops automatic observations for
that app without disabling caching.

## Read a snapshot

Run this against the same broker as the app. `METRICS` returns JSON bytes
from `AsyncBroker.command`; it does not reset counters.

```python
import asyncio
import json

from sunstrike import AsyncBroker

async def main():
    async with AsyncBroker() as broker:
        report = json.loads(await broker.command("METRICS"))
        print(report["requests"], report["p95_ms"])
        for endpoint in report["endpoints"]:
            print(endpoint["route"], endpoint["errors"])

asyncio.run(main())
```

The rolling window is broker-wide across workers, apps and namespaces.
Samples expire after 60 seconds and do not survive restart.

| Fields | Meaning |
| --- | --- |
| `window_s`, `requests`, `rps` | Window length, accepted samples and requests divided by 60 even immediately after startup |
| `p50_ms`, `p95_ms`, `p99_ms` | Nearest-rank latency percentiles in milliseconds; zero when empty |
| `hits`, `misses`, `stale`, `bypass` | HTTP cache outcomes, not function memoization; undecorated requests count as bypass |
| `errors`, `bytes` | Status 400 or higher, and total observed response body bytes |
| `endpoints` | Rows with `route`, `requests`, `p95_ms`, `hits`, `misses` and `errors` only |

For a fresh-hit fraction among cache outcomes, divide `hits` by
`hits + misses + stale` when nonzero. For broker resource usage rather
than HTTP traffic, `STATS` returns alternating names and numbers for
`keys`, `queues`, `bytes`, `limit`, `clients` and `persistence`.

## What gets recorded

The middleware labels HTTP requests by method and route template, e.g.
`GET /items/{item_id}`, using `<other>` if no route path is available.
It excludes query strings and WebSockets. Time runs until the final ASGI
body message, excluding subsequent background work, or until application
exit if no final body was seen. Status defaults to 500 before response
start. This is not client round-trip time.

For custom instrumentation only, `OBSERVE route elapsed_us status bytes cache`
returns `OK`. Avoid double counting monitored requests. Use a stable UTF-8
label of 1–512 bytes, nonnegative integer microseconds and body bytes, status
100–599 and exactly `hit`, `miss`, `stale` or `bypass`.

At 256 distinct labels the broker rejects new labels; at 1,000,000 samples
it rejects further observations until space frees up. Automatic reporting
is best effort: failures log at debug level without failing the request.
See `sunstrike docs cache` for bypass and refresh behaviour.
