# Sunstrike recipes

Each API example can stand alone as `main.py`. Stop the previous stack before
starting another on the same ports.

## FastAPI with a Vite frontend

```python
from fastapi import FastAPI
from sunstrike import Sunstrike

app = FastAPI()
sun = Sunstrike(app)

@app.get("/api/items")
@sun.cache("30s")
async def items():
    return ["poster", "sticker"]
```

With a Vite project in `frontend` and its dependencies installed, run
`sunstrike dev main:app --frontend frontend --reload`. In the browser app use
`fetch("/api/items")`. Open the printed Frontend URL, not the API URL. Vite
forwards `/api` to FastAPI without stripping the prefix.

For a demo without a running Node server, stop dev, run
`npm --prefix frontend run build` and then
`sunstrike serve main:app --frontend frontend/dist`. Open the App URL.

## Invalidate every cached variant after a write

```python
from fastapi import FastAPI
from sunstrike import Sunstrike

app = FastAPI()
sun = Sunstrike(app, namespace="shop")

@app.get("/api/price")
@sun.cache("5m", tag="prices")
async def price(sku: str):
    return {"price": await sun.get(f"shop/price/{sku}")}

@app.put("/api/price")
async def update_price(sku: str, cents: int):
    await sun.set(f"shop/price/{sku}", str(cents))
    await sun.invalidate("prices")
    return {"updated": sku}
```

This local example uses temporary keys and an unprotected write route. In an
app, authorise the write and invalidate **after** the database commit. Tag
rotation makes old entries unreachable, including results of older in-flight
requests. It does not delete the underlying price keys. Invalidation can fail
independently of the write, so handle errors and keep a bounded TTL.

Run `sunstrike dev main:app`. Request `/api/price?sku=poster` twice, PUT
`/api/price?sku=poster&cents=500` and repeat the GET. Expect a fresh `MISS`
after the PUT, even for other previously cached SKUs under that tag.

## Generate text in a separate worker

Return a job ID immediately and let the client poll. In `main.py`:

```python
from uuid import uuid4
from fastapi import FastAPI
from sunstrike import Sunstrike

app = FastAPI()
sun = Sunstrike(app)

@app.post("/api/generate", status_code=202)
async def generate(prompt: str):
    job_id = uuid4().hex
    await sun.enqueue("ai/generate", {"id": job_id, "prompt": prompt})
    return {"id": job_id}

@app.get("/api/results/{job_id}")
async def result(job_id: str):
    return {"text": await sun.get(f"ai/results/{job_id}")}
```

In `worker.py`, replace the stand-in with a synchronous model call. Keep
provider credentials in the worker, not the payload.

```python
from sunstrike import Broker

with Broker(port=6380) as broker:
    @broker.task("ai/generate")
    def generate(job):
        key = f"ai/results/{job['id']}"
        if broker.get(key) is None:
            text = f"Demo response to: {job['prompt']}"
            broker.set(key, text, ttl="10m", nx=True)

    broker.worker("ai/generate", lease="2m")
```

1. Run `sunstrike dev main:app --broker-port 6380`.
2. In another terminal, run `python worker.py`.
3. POST `/api/generate?prompt=hello`. GET `/api/results/{id}` with the returned
   ID. A null result means pending, missing or expired. Stop polling on timeout.

The worker acknowledges only after the handler returns. Set a model timeout
and supervise the worker. Check `ai/generate:dead` after exhausted retries.
`nx=True` protects an existing result, not the model call. Pass the job ID as
a provider idempotency key where supported. For real users, authorise result
access, send sensitive prompts in request bodies and persist job status and
important results outside the temporary store.

## Temporary state or a session?

For a disposable draft, use a key derived from a verified user ID:

```python
from sunstrike import AsyncBroker

async def save_draft(broker: AsyncBroker, user_id: str, text: str):
    await broker.set(f"draft/{user_id}", text, ttl="15m")
```

Read it with `await broker.get(key)` and treat `None` as an absent draft.
For login sessions use your framework's session and authentication mechanisms.
A TTL neither authenticates a user nor issues, rotates or revokes cookies.

## Pub/sub or realtime browser updates?

For live server notifications, start a blocking listener in a separate process:

```python
from sunstrike import Broker

with Broker() as broker, broker.subscribe("catalog") as events:
    for kind, channel, message in events:
        print(channel, message)
```

After a successful change, call `await sun.publish("catalog", "prices")`
in the API. Use `broker.watch("shop/price/")` instead to observe key changes
without explicit publication. Neither stream replays missed events.

For browser updates, have your backend authorise WebSocket or SSE clients
and forward selected events. Fetch current state on connect and reconnect.
Use a queue instead when a worker must claim and acknowledge work.
