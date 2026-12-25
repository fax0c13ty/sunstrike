# First request and worker

Sunstrike is local infrastructure for FastAPI, not a replacement for the
application, its database or its authentication. The full private wheel
contains a native C++ broker, CLI, Python SDK, Studio and Vite launcher.
Install the approved wheel matching your machine in a Python 3.10+ virtual
environment. Use the exact file path, not a package name on PyPI. Installation
may fetch Python dependencies. The manual itself needs no network access.

## A small project

In a new directory create `main.py`:

```python
from fastapi import FastAPI
from sunstrike import Sunstrike

app = FastAPI()
sun = Sunstrike(app, namespace="posters-v1")

@app.get("/api/templates")
@sun.cache("5m", tag="templates")
async def templates() -> list[str]:
    return ["portrait", "landscape"]

@app.post("/api/render/{poster_id}", status_code=202)
async def render(poster_id: int) -> dict[str, int]:
    job_id = await sun.enqueue("posters/render", {"id": poster_id})
    return {"job_id": job_id}
```

Run `sunstrike dev` in that directory. In another terminal:

```sh
curl -i http://127.0.0.1:8000/api/templates
curl -i http://127.0.0.1:8000/api/templates
curl -X POST http://127.0.0.1:8000/api/render/42
```

On a fresh broker expect `X-Sunstrike-Cache: MISS`, then `HIT`, and a job
ID from the POST. The response does not mean work has finished. Open Studio
at http://127.0.0.1:8080 to check the queue or inspect `/docs` on the API
for FastAPI's OpenAPI UI. Only cache public, side-effect-free GETs.

Run this separate `worker.py` in the same Python environment:

```python
from sunstrike import Broker

with Broker(timeout=5) as broker:
    @broker.task("posters/render")
    def render(job):
        broker.set(f"posters/{job['id']}", "ready", ttl="5m")

    broker.worker("posters/render", once=True)
```

It polls once. `sunstrike-cli GET posters/42` should now print `ready`.
Omit `once=True` to keep polling. The handler is synchronous and must
tolerate redelivery. The app namespace scopes cache entries, not this queue.
Use the same broker port and queue prefix on both sides.

## Boundaries

- One trusted machine, one broker. No TLS, authentication, replication,
  transparent failover or cross-host coordination. Do not expose Studio or
  the broker publicly. Key prefixes are not access control.
- The API can bypass an unavailable response cache. Direct reads, writes,
  invalidations and queue operations can fail; decide how the app handles
  them. Stopping the default broker discards its data.
- `sunstrike dev` supervises HTTP services, not custom job handlers or
  PostgreSQL. Stop with Ctrl+C. Use `sunstrike docs cli` for persistence,
  frontend discovery and port overrides.
- For coding assistants, read `sunstrike docs --json` first, then request
  a topic. Use `sunstrike docs api` to check names, defaults and awaits.
  The Node and C++ SDKs are separate source integrations, not Python imports.
