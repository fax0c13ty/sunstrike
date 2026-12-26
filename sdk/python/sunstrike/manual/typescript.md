# TypeScript client for Node.js

This TCP client is for Node 20+, not browser code. From the repository
run `npm --prefix sdk/typescript ci` and `npm --prefix sdk/typescript run build`.
Install the built local package in your Node project with
`npm install /path/to/sunstrike/sdk/typescript`. The Python wheel does
not install a Node module. In a browser call your HTTP API instead.

Import the named `Broker` from `sunstrike-broker`. `new Broker(options?)`
accepts `BrokerOptions`: `host` defaults to `"127.0.0.1"`, `port` to 6380
and `namespace` to `""`. A nonempty namespace adds `namespace + "/"` to
keys, queues and watch filters, not channels. Supply it without a trailing
slash. The client connects lazily to a running server.

```typescript
import { Broker } from "sunstrike-broker";

const db = new Broker({ namespace: "demo" });
try {
  await db.enqueue("totals", { id: "a7", cents: 420 });
  await db.workOnce<{ id: string; cents: number }>("totals", async order => {
    await db.set(`total:${order.id}`, String(order.cents), { ttl: 60000 });
  });
} finally {
  db.close();
}
```

## Public operations

Results below are awaited except for `close()`. Names, messages and stored
values are strings. `Duration` is a number in **milliseconds** or a duration
string. Use positive integers with `ms`, `s`, `m`, `h` or `d` (max `365d`).

- `ping(message?)` returns `"PONG"` or the echoed message. `help()` returns
  command text. `dbsize()` counts live keys globally. No public raw command
  method is exposed.
- `get(key)` returns `string | null`. `set(key, value, options?)` returns
  `true` on write or `false` if `SetOptions.nx` blocks replacement (default
  false). Omitting `ttl` makes the write persistent. `delete(key)` returns
  whether removed. `pttl(key)` returns milliseconds, -1 persistent or -2 absent.
- `push(queue, payload, options?)` sends text; `enqueue` JSON-stringifies
  instead and rejects an undefined JSON result. Both return a numeric push
  ID. `PushOptions.delay` defaults to immediate delivery. `deduplicationKey`
  coalesces outstanding jobs within a queue until ACK or dead-letter transfer.
- `take(queue, options?)` polls for a `Job` (`receipt: number`, `payload:
  string`) or `null`. `TakeOptions.lease` defaults to 30 seconds on the server.
  `ack(queue, receipt)` returns `true` only for a live lease on that queue.
  Use the receipt, not the push ID. Expiry permits redelivery with a new
  receipt. `depth(queue)` counts ready, delayed and leased jobs.
- `jobId(queue, receipt)` returns the original ID or null. `renew(queue,
  receipt, lease)` renews from now. `fail(queue, receipt, options?)` reports
  failure (0 stale, 1 retry, 2 dead-letter transfer).
- `workOnce<T>(queue, handler, options?)` uses `TakeOptions` and `RetryOptions`. It returns
  `false` if idle. Otherwise it parses JSON, awaits `Handler<T>(payload, job)`
  (`void` or `Promise<void>`), acknowledges and returns `true`. `T` defaults
  to `unknown` and is not validated. Parsing or handler errors skip the ack;
  a stale ack throws. Make handlers idempotent.
- `worker<T>(queue, handler, options?)` repeats that cycle. `WorkerOptions`
  adds `once` (default false), `pollMs` (100, idle only) and `signal`
  (`AbortSignal`). Once mode returns the single poll result. Aborting stops
  the loop with `false`, not an interruption of an active handler.
  Workers renew leases while awaiting the handler. Continuous mode retries
  JSON and handler errors three times by default with exponential backoff
  from 1s, then moves the job to `<queue>:dead`. Configure `retries`,
  `retryDelay`, `deadLetter`. One-shot calls propagate errors unless retries
  are explicit. A blocked event loop prevents lease renewal.

## Live streams and errors

`publish(channel, message)` returns a count. Await `subscribe(channel,
listener)` for exact-channel callbacks `(message, channel)` or `watch(prefix,
listener)` for `(fullKey, action)` with `set`, `del`, `expire` or `evict`.
Each returns a dedicated `Subscription` after acknowledgement. Call its
`close()` to stop. Its `closed` promise resolves to `undefined` on normal
close or an `Error` on failure. Listeners are synchronous, not awaited.

Command failures reject promises. A later request can reconnect after
disconnection; requests are not replayed. `Broker.close()` is synchronous
and final: it closes commands and streams and rejects pending requests.

See `sunstrike docs queues` and `sunstrike docs events`.
