# Python queues, leases and tasks

`sunstrike.Broker` and `sunstrike.AsyncBroker` talk to a running broker.
Both prefix queue names with the configured namespace. Await the async
client's queue calls. Only the sync client provides `task` and `worker`.

1. `push` stores a text payload. `enqueue` JSON-encodes a Python value
   instead, rejecting non-finite floats. Both return a **push ID**, not
   an acknowledgement token. Omit `delay` for immediate delivery.
2. `take` polls without waiting. It returns `None` if nothing is ready
   or a `Job(receipt, payload)` with an integer receipt and text payload.
   Ready jobs are FIFO. Due delays and expired leases join the tail.
   `depth` counts ready, delayed and leased jobs, not just ready jobs.
3. A lease hides the job for 30 seconds by default. `delay` and `lease`
   accept positive integer durations ending in `ms`, `s`, `m`, `h` or `d`
   (maximum `365d`). `ack(queue, job.receipt)` returns 1 and removes the
   job only for a live receipt on that queue. Wrong, stale or reused
   positive receipts return 0. Redelivery gets a new receipt.

## Run a JSON task

```python
from sunstrike import Broker

with Broker(namespace="demo") as db:
    @db.task("totals")
    def total(order):
        db.set("total:" + order["id"], str(sum(order["prices"])))

    db.enqueue("totals", {"id": "a7", "prices": [120, 300]})
    print(db.worker("totals", once=True, lease="10s"))
```

Registration is local to this client; the last handler per queue wins.
Coroutine and generator functions are rejected with `TypeError`. A missing
registration raises `KeyError`. The worker decodes JSON, calls the handler
with that value alone and acknowledges on normal return, ignoring its result.
JSON or handler errors propagate without acknowledgement. A rejected
acknowledgement raises `BrokerError`.

`once=True` polls once, returning `True` after success or `False` if idle.
Otherwise the worker loops until interrupted or an error escapes, sleeping
`poll_interval` seconds (default 0.1) only when idle.

## Handle text explicitly with asyncio

```python
import asyncio
from sunstrike import AsyncBroker, BrokerError

async def main():
    async with AsyncBroker(namespace="demo") as db:
        await db.push("labels", "fragile")
        job = await db.take("labels", lease="15s")
        if job is not None:
            print(job.payload)
            if not await db.ack("labels", job.receipt):
                raise BrokerError("Lease no longer valid")

asyncio.run(main())
```

Allow time for processing and acknowledgement. Leases are not automatically
renewed. Work can run more than once, so make side effects idempotent using
a stable ID in the payload, not the receipt.

See `sunstrike docs storage` and `sunstrike docs events`.
