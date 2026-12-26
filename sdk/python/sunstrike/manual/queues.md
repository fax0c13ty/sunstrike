# Python queues, leases and tasks

`sunstrike.Broker` and `sunstrike.AsyncBroker` talk to a running broker.
Both prefix queue names with the configured namespace. Await the async
client's queue calls. Both provide `worker`; only `Broker` uses `@db.task`.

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
4. `job_id(queue, receipt)` returns the original push ID while leased.
   `push` and `enqueue` accept `deduplication_key="order:42"`: the first
   payload wins while ready, delayed or leased on the same queue. ACK or
   dead-letter transfer frees the key. This is not permanent deduplication.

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
For async handlers pass the function directly to
`await db.worker("totals", total)` on `AsyncBroker`. Alternatively run
`sunstrike worker tasks:total totals` with a plain function in `tasks.py`.

Both Python workers schedule renewal every third of the lease, counting
from request start. If the first renewal is due when `take` returns, the
worker verifies ownership by renewing before calling the handler. A stale
receipt raises `BrokerError` in one-shot mode; a continuous worker skips it.
Allow margin for scheduling and network delays: a pause longer than the
lease can still cause redelivery. Continuous mode logs JSON and
handler failures and retries three times by default (1s, 2s, 4s), then
moves the original payload to `totals:dead`. Configure `retries=0` to send
directly to the dead-letter queue, or set `retry_delay="5s"` and
`dead_letter="failed"` to change the initial delay and target. Inspect
that queue with `take` and acknowledge after resolving the failure.
Retries count reported failures, not interrupted leases. An unreachable
broker or rejected transfer can stop a worker. Supervise it separately.

`once=True` polls once, returning `False` if idle. For compatibility it
propagates handler errors without ACK unless `retries` is explicit.
With that option `True` means a delivery was handled, including retry or
transfer. Continuous workers sleep `poll_interval` (0.1 seconds) when idle.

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

Raw `take` does not renew. Use `renew(queue, receipt, "30s")` or
`fail(queue, receipt, retries=3)` for manual processing. Avoid blocking the
event loop. A stalled heartbeat, disconnect or crash can still cause duplicate
work. Make side effects idempotent using
a stable ID in the payload, not the receipt.

See `sunstrike docs storage` and `sunstrike docs events`.
