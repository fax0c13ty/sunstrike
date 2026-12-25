# Sunstrike Studio

Start the broker, then run from the repository root with Python 3.10+:

```sh
python3 dashboard/server.py --port 8080 --broker-port 6380
```

Open <http://127.0.0.1:8080/>. The server uses the bundled Python SDK and
standard library. No install, remote assets or frontend build is needed.

## FastAPI overview

Point your instrumented FastAPI app at the same broker and send requests
to it. Studio posts `{}` to `/api/metrics`, which reads `METRICS` and
returns the parsed snapshot as `metrics` alongside the broker `port`.
Each snapshot covers the last 60 seconds.

- While the page is visible, Studio samples about every 3 seconds.
  **Refresh metrics** takes an immediate sample. Neither action reloads
  the key/queue list, changes the prefix filter or resets an editor draft.
- The graph shows observed rolling requests per second, not individual
  requests. It builds up locally after two samples and resets on reload.
  Gaps indicate missing samples, not zero traffic.
- Hit ratio is `hits / (hits + misses)`. Hits include coalesced requests.
  Stale and bypass are separate outcomes, shown in the cache bar but not
  counted in the ratio. A dash means no eligible observations.
- Endpoint performance ranks routes by request count. Latency percentiles
  are in milliseconds. An empty table means no routes were reported.
- If metrics fail, Studio labels the last successful snapshot and retries.
  Check that the broker supports `METRICS`. Broker tools work independently.

## Broker overview

- **Refresh** updates the broker counters and filtered list. Select a row
  to read its current value and TTL or queue depth.
- **Set key** writes UTF-8 text and replaces any previous value. The TTL
  starts again when saved; clear the field to make a key persistent.
- Internal `__sun:` cache keys are excluded from key lists and cannot
  be read or written here. Broker-wide counters still include them.
- **Enqueue job** sends the payload as entered. Leave delay blank for
  immediate delivery. Durations include `500ms`, `30s`, `2m`, `1h`, `7d`.

Requests are limited to 1 MiB of JSON. This console has no authentication:
use it on a trusted machine only. It binds to IPv4 loopback and checks
Host and same-origin API requests. Do not proxy or forward the port.
