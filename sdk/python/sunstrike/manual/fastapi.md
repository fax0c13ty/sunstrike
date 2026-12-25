# FastAPI integration

Create one `Sunstrike` per app **before registering routes**. Save as `main.py`,
run `sunstrike dev main:app` and request `/items/42` twice. With a fresh broker,
expect `X-Sunstrike-Cache: MISS` then `HIT`.

```python
from fastapi import FastAPI
from sunstrike import Sunstrike

app = FastAPI()
sun = Sunstrike(app, namespace="shop:public")

@app.get("/items/{item_id}")
@sun.cache("5m", tag="items")
async def item(item_id: int):
    return {"id": item_id}
```

Place `@sun.cache` below `@app.get` on direct, public, side-effect-free GET
routes. A hit skips the handler and replays FastAPI's validated response.
Existing routes are not retrofitted. Don't rely on caching for included
routers, dependencies or injected request/response objects. Monitoring covers
HTTP requests even without a decorator.

## Configuration and ownership

- `profile="hackathon"` gives static files a seven-day default; `"development"`
  sets it to zero. Neither disables response caching. Other profiles and
  repeated setup raise `ValueError`.
- `namespace=None` uses `[app.title, app.version]` (also for falsey values).
  Choose a distinct cache namespace per app and change it on incompatible
  deployments. Share it across workers.
- `wait=2.0` seconds and `lease="15s"` control concurrent misses.
  `monitor=True` enables HTTP observations.
- `broker=None` creates an `AsyncBroker` with eight slots and a 0.25-second
  command timeout. It uses `SUNSTRIKE_SOCKET`, otherwise `SUNSTRIKE_PORT`
  on loopback (default 6380). ASGI lifespan shutdown closes this client.
  If passing `broker=`, use one async client per event loop and
  `await broker.close()` in your own lifespan cleanup.

Access the instance as `app.state.sunstrike`. Await `sun.get`, `set`, `delete`,
`incr`, `expire`, `enqueue` or `publish` in async handlers. These delegate to
`sun.broker` and propagate failures. Enqueuing does not start a worker.
The cache namespace does not prefix raw keys. `AsyncBroker(namespace=...)`
prefixes key and queue helpers, not channels or raw commands.

See `sunstrike docs cache`, `sunstrike docs assets` and `sunstrike docs monitoring`.
