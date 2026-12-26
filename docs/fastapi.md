# Sunstrike for FastAPI

Follow the [one-time setup](../README.md#quick-start). The Python `sunstrike`
command supervises processes; `./build/sunstrike` is the native broker.

```sh
sunstrike dev                 # detect FastAPI and Vite
sunstrike dev --no-frontend   # FastAPI, broker and Studio only
sunstrike serve               # serve a built frontend from dist/
```

Use `sunstrike dev -d` or `sunstrike serve -d` to release the terminal
after startup. From the same directory run `sunstrike status`,
`sunstrike logs -f`, `sunstrike restart` or `sunstrike stop`.
`sunstrike ps` lists all your local stacks. Restarting keeps the broker
running but briefly interrupts HTTP traffic. These are local controls,
not a production process manager. See `sunstrike docs cli`.

Without an explicit target, Sunstrike reads `[tool.fastapi].entrypoint` from
`pyproject.toml` first. Otherwise it looks for `FastAPI()` assignments in
`main.py`, `app.py`, `app/main.py`, `api.py` and `api/main.py` under the
working directory, `backend`, `src` or `backend/src`. It scans Python syntax
without running candidate modules. If multiple apps match, the CLI lists
explicit commands rather than guessing. For example:

```sh
sunstrike dev app.main:app --app-dir backend --frontend web
```

Frontend discovery looks for a Vite dependency in `frontend`, `web`, `client`
or the current directory. Install the project's dependencies first. `serve`
expects `dist` inside the detected project. In the Sunstrike checkout the
bundled demo is the fallback. An explicit `module:app` retains the previous
behavior: pass `--frontend` to run the frontend too.

| Service | Default | Override |
| --- | --- | --- |
| Uvicorn | `127.0.0.1:8000` | `--port` |
| Sunstrike Studio | `127.0.0.1:8080` | `--dashboard-port` or `--no-dashboard` |
| Shared broker | `127.0.0.1:6380` plus a private Unix socket on macOS/Linux | `--broker-port`, `--binary` |

Use `--reload` with a single worker. `--data-dir`, `--max-clients` and `--max-bytes` are
passed to the broker. Stop with `Ctrl+C` or run `sunstrike stop` in another
terminal from the launch directory. Use `sunstrike stop --port 8000` to
select one stack by its actual app port. If the broker exits after startup,
the supervisor keeps the app running without caching while it restarts the
broker on the same port. Queue and storage calls can still report errors.
Without `--data-dir` the replacement broker starts empty. After startup each
managed service has its own restart budget (`--restart-limit 5` by default).
The first retry is after one second. Use `sunstrike doctor --json` to check
the running stack and `sunstrike docs cli` for backoff and recovery details.
`--workers` counts HTTP processes, not background job consumers.
Run `sunstrike worker tasks:render render` separately for a sync or async
`render(job)` function. See `sunstrike docs queues` for retries and lease renewal.

Once the broker starts, `dev` and `serve` wait up to 30 seconds for the
HTTP listeners. If a cold start takes longer, use `--startup-timeout 60`.
The CLI reports pending addresses and connection errors after five seconds.
A child that exits during startup still fails the command immediately.

## Fullstack mode

Run from the directory where Python can import your application. The following
examples assume `app/main.py` exports `app` and `frontend/` contains a Vite
project. Both directories are relative to the current working directory.

### Develop with Vite

```sh
sunstrike dev app.main:app --frontend ./frontend --reload
```

Install the project's dependencies first. Sunstrike loads the project's own
Vite through its JavaScript API, not `npm run dev`. Your `vite.config.*`,
plugins, HMR and `.env` files still apply; custom npm script hooks do not run.
The supervisor starts both servers on IPv4 loopback over HTTP and stops its
children on `Ctrl+C`. It does not install packages or edit your config.

- Visit `http://127.0.0.1:5173`. Use `--frontend-port 5174` to change it.
  Vite fails on a port conflict instead of silently switching ports.
- `fetch("/api/products")` reaches `http://127.0.0.1:8000/api/products`.
  HTTP and WebSocket requests at `/api` and below are proxied. `/apiary`
  is a separate path. `--port 9000` also updates the proxy target.
- Use `--api-prefix /backend/v1` to select a different prefix. This does
  not register or rename FastAPI endpoints. Without an existing rewrite
  the prefix is preserved. An existing matching proxy is retargeted in
  memory, including `/api/` and `^/api/` for the default prefix, preserving
  options such as `rewrite`. Check overlapping custom
  regexes, proxy ordering, and plugins that override server settings.
- `--reload` controls Python reload only. Vite runs HMR independently.
  With multiple HTTP workers omit `--reload`. Without `--frontend`, `dev`
  starts the original backend stack and does not need Node.

### Serve an existing build

```sh
npm --prefix frontend run build
sunstrike serve app.main:app --frontend ./frontend/dist --workers 2
```

Use a root-based build (`base: "/"`) and point `--frontend` at a **public**
directory with `index.html`, not the project sources. `serve` does not build
the frontend, launch Vite or read its proxy rules. FastAPI must implement the
paths the browser actually requests. Use `--api-prefix` here too if different.

The frontend and API share `http://127.0.0.1:8000`. Existing FastAPI routes,
including `/`, mounts, redirects, WebSockets and API documentation, take
precedence. Avoid competing catch-all routes. On a routing miss, existing
files are served first; HTML navigations such as `/teams/42` fall back to
`index.html`. Unknown API paths, non-HTML requests, missing `/assets` files
and dotted paths do not use SPA fallback. The index revalidates; fingerprinted
Vite JS/CSS bundles can be cached for a year. Rebuild after changing sources.

Both modes are for local, trusted development and demos, not public hosting.

## Cache public responses

Initialize before registering routes. Place `@sun.cache` directly below
`@app.get`. See [the runnable app](../examples/api.py).

```python
from fastapi import FastAPI
from sunstrike import Sunstrike

app = FastAPI()
sun = Sunstrike(app, namespace="shop:v1")

@app.get("/catalog/{category}")
@sun.cache("5m", stale="30s", tag="catalog")
async def catalog(category: str, page: int = 1):
    return {"category": category, "page": page}
```

After a successful catalog write, call `await sun.invalidate("catalog")`.
This changes a shared generation. Old entries expire naturally and a slow
request finishing after invalidation cannot repopulate the new generation.
Invalidation itself raises if the broker is unreachable.

- `MISS`: the handler runs and FastAPI builds the response. Sunstrike stores
  the serialized body with selected representation headers, not a Python object.
- `HIT`: the worker serves those bytes directly. Identical misses wait up to
  `wait=2.0` seconds for the lease owner, then fall back to the handler. A lease
  lasts `lease="15s"` by default. Timeout, eviction or failure can cause extra
  computations; this is not an exactly-once guarantee.
- `STALE`: during the optional stale window, one request refreshes the entry
  after sending the old body. Other workers may serve the same stale response.
- `BYPASS`: unavailable broker, rejected cache write or unsuitable response.
  Waiters follow only one lease. If the owner produced no stored response,
  they run uncached instead of queuing behind each other. Ineligible requests
  bypass the cache entirely and may omit `X-Sunstrike-Cache`.

**Only decorate public, side-effect-free GET handlers.** Keys include the app
namespace, tag generation, URL, raw query, and host, origin and accept variants.
Choose a unique namespace per application and change it when response formats
change. The default uses app title and version. Never use this cache for
per-user responses, custom identity headers, or context-dependent permissions.

The integration targets routes registered directly on `app`. It skips routes
with dependencies, request/response injection, body, cookie or header parameters.
Authorization, cookies, API keys, conditional requests and explicit cache
directives also bypass it. Only buffered 200 responses with supported headers
and no background task are stored. Streaming, private, `Set-Cookie` and large
responses are excluded. Keep entries below the broker's 1 MiB frame limit.
Internal keys use `__sun:`; Studio hides them but they count toward storage.

## Cache pure computations

```python
@sun.memoize("1m", tag="catalog")
async def total(prices: list[int]) -> int:
    return sum(prices)
```

Keyword order is part of the key. Use JSON-native inputs and results: tuples,
non-string dictionary keys and non-finite floats bypass memoization rather
than changing type on a hit. Both decorators still accept `ttl=`. Inside
an async handler you can call the most common operations directly:

```python
async def example():
    await sun.set("status", "ready", "5m")
    status = await sun.get("status")
    await sun.incr("views")
    await sun.expire("views", "1h")
    await sun.enqueue("render", {"file": "poster.png"})
    await sun.publish("events", "queued")
    await sun.delete("status")
    return status
```

These shortcuts use the same client as `sun.broker`; `Sunstrike(namespace=...)`
scopes cache entries, not raw keys. Use `AsyncBroker(namespace=...)` for raw
key prefixes. Enqueuing a job does not launch a worker.
Sunstrike closes its pool on lifespan shutdown. If you supply
`broker=AsyncBroker(...)`, close it yourself.

## Static files and monitoring

```python
sun.static("/static", directory="static", cache_ttl="1h", compress=True)
```

Mount only a public directory. ETag and Last-Modified enable 304 responses.
Fresh `.br` and `.gz` siblings are preferred, with dynamic compression for
eligible text assets from 512 bytes through 2 MiB. Fingerprinted names such
as `app.a1b2c3d4.js` are immutable for at least a year. Unversioned assets
default to seven days in `hackathon` and zero seconds in `development`.

[Studio](../dashboard/) samples a broker-wide 60-second window. Routes use
templates rather than query strings. Metrics are best effort, not persisted,
and capped at 256 distinct routes and one million samples per window. Pass
`monitor=False` to disable observations. This does not disable caching.
