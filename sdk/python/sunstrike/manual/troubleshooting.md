# Troubleshooting Sunstrike

## The stack will not start

- **Missing command or import:** Check the active virtual environment and
  `sunstrike --help`. Use the matching project wheel. The standalone Python
  SDK is not the complete distribution with native binaries and Studio.
- **Wrong app discovered:** Run `sunstrike dev main:app --app-dir backend`
  for `backend/main.py` exporting `app`. With an explicit app, also specify
  `--frontend frontend` if you want Vite.
- **Port busy:** Stop the old process or use distinct ports. `--broker-port 0`
  picks a free port. Give external workers the printed port explicitly:
  `Broker(port=...)` does not inherit the API process's settings.
- **Reload fails:** Use `--reload` with one Uvicorn worker. To test sharing
  across processes, omit reload and use `--workers 2`.
- **Frontend missing or returning HTML:** For `dev`, point `--frontend` at
  the Vite project with installed dependencies and Node available. For `serve`,
  point it at build output containing `index.html`, never the source tree.
  Match `--api-prefix` to both the browser URL and the FastAPI route.

## A running service went offline

Run `sunstrike doctor --json` against the actual ports printed at startup.
See `sunstrike docs cli` for strict application readiness checks. Inspect
the first child error before the restart messages. If the restart limit
is reached, fix the cause and restart the stack with the original data
directory. A new in-memory broker reporting OK does not imply old data
survived. Check any external queue consumers and subscriptions separately.

## No cache hit

Repeat `curl -i http://127.0.0.1:8000/api/items` against your own cached
route, adjusting the path and port. Browser reloads can send cache directives.

| Symptom | What to check |
| --- | --- |
| No `X-Sunstrike-Cache` | Configure `Sunstrike(app)` before registration. Put `@app.get` above `@sun.cache`. Check route dependencies, injected request objects, cookies, authorisation and conditional headers. These can skip caching entirely. |
| `BYPASS` | Check broker connectivity and lock waits. Use a small buffered 200 response without background tasks, private cache directives, `Set-Cookie` or custom headers. |
| Repeated `MISS` | Compare raw query strings, host, origin and content negotiation headers. Check TTL, namespace, lease length and eviction. Encoded entries near or over one MiB may not be stored. |
| `STALE` | A configured stale window permits the previous response while a lease holder refreshes it. Check refresh errors or omit `stale` if this is unsuitable. |
| Old result after a write | Await `sun.invalidate(tag)` after committing. Match the tag and cache namespace across processes. A direct key write does not invalidate cached HTTP responses. |

Do not remove authentication to obtain hits. Cache a pure async function with
JSON inputs and outputs using `@sun.memoize` instead, including every relevant
access boundary in its arguments. Cache lookups can fall back to the origin;
direct storage, queue and invalidation calls can raise errors.

## Jobs never run or run twice

- `sun.enqueue` queues JSON. It does not start a consumer. Run a separate
  `Broker.worker` with a synchronous `@broker.task` handler registered on
  that same instance. Use `push` with `take` for raw text.
- Match the broker address and effective queue name. `Sunstrike(namespace=...)`
  scopes caching only. Client namespaces prefix keys and queues, not pub/sub
  channels or raw `command` arguments.
- Depth includes delayed and leased jobs. `take` can return `None` even when
  depth is positive. `once=True` polls once rather than waiting for work.
- Check `<queue>:dead` for exhausted retries. In one-shot mode without
  explicit retries, handler exceptions propagate. An expired lease allows
  redelivery. Acknowledge the current receipt,
  not a job ID. An ACK of zero means the receipt is no longer valid.
- A timeout does not prove a write failed. Avoid blindly repeating enqueues
  or increments. Use stable job IDs and idempotent side effects.

## Missing data or events

Default storage is in memory. Reuse the same `--data-dir` for persistence;
only one broker can own it. Expiry continues across downtime. `--max-bytes`
limits logical data, not process memory. Keys can be evicted and writes can
fail if queued jobs occupy the budget.

Subscribe before publishing. `subscribe` receives channel messages; `watch`
reports key changes by prefix. Reconnect and fetch current state after a
disconnect. Neither subscription is a durable event log.

## Database updates

`--data-dir` is for broker state, not application SQL tables. Confirm the
database and revision with `sunstrike db current` and `sunstrike db plan`.
If these commands are missing, check your wheel version. Install the `db`
or `postgres` extra from the same wheel if dependencies are missing.
Do not create a fresh file to resolve a missing production database, stamp
an unknown schema, or edit an applied revision. See `sunstrike docs database`.
`sunstrike rollback` switches code, not data. See `sunstrike docs deploy`.

## Unsupported APIs and deployment assumptions

- Use `@sun.cache`, not `@sun.cached`. There is no `@sun.limit`, `@sun.every`,
  `sun.rate_limit`, `sun.sessions`, `sun.realtime`, `sun.task` or `sun.worker`.
  Use framework session middleware, application WebSockets or SSE and a
  separate job consumer. See `sunstrike docs recipes`.
- Python `AsyncBroker` has no `subscribe` or `watch`. Use `worker` or `take`
  and `ack` for async processing. Keep blocking `Broker` subscriptions off
  the event loop. Raw `command` rejects `USE`, `SUBSCRIBE` and `WATCH`.
- RESP is a wire format, not full Redis compatibility. Check
  `sunstrike docs commands` before using another client's commands. `WATCH` is a change
  stream, not a Redis transaction primitive.
- This is a single-node service without authentication, TLS, replication or
  failover. Namespaces are not access controls. Keep Studio and the broker
  on trusted local interfaces, never directly accessible to browsers.
