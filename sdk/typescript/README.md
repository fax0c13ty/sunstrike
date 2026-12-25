# Sunstrike for Node.js

Node 20+, ESM, no runtime dependencies. With a broker running on port 6380,
run `npm install`, `npm run build`, then `npm test -- 6380` here.

```ts
import { Broker } from "./dist/index.js";

const db = new Broker({ port: 6380, namespace: "demo" });
try {
  const changes = await db.watch("user/", (key, action) => console.log(key, action));
  await db.set("user/42", "online", { ttl: "5m", nx: true });
  console.log(await db.get("user/42"), await db.pttl("user/42"));
  await db.delete("user/42");
  changes.close();

  const news = await db.subscribe("news", (message, channel) => console.log(channel, message));
  console.log(await db.publish("news", "hello")); // subscriber count
  news.close();

  await db.push("files", "poster.png"); // optional { delay: "1s" }
  const job = await db.take("files", { lease: "30s" });
  if (job) {
    console.log(job.payload);
    await db.ack("files", job.receipt); // not the push ID
  }
  console.log(await db.depth("files")); // includes leased and delayed jobs

  await db.enqueue("welcome", { name: "Sam" });
  await db.worker<{ name: string }>("welcome", async data => {
    console.log("Hello", data.name);
  }, { once: true });
} finally {
  db.close();
}
```

Keys, watch prefixes and queues get `demo/`; watch callbacks receive full keys.
Channels are literal. Awaiting `subscribe` or `watch` waits for the server ACK
on a dedicated socket. `stream.closed` resolves with an error on failure or
`undefined` on normal close. Reopen failed streams explicitly.

Raw values are UTF-8 strings. `get` and nonblocking `take` return `null` on
a miss. `set`, `delete` and `ack` return booleans. Durations accept milliseconds
or strings like `2m`. `pttl` returns milliseconds, -1 for persistent or -2 for absent.

Pair JSON `enqueue` with `worker`. `once` returns whether a job was processed;
otherwise the worker polls until stopped with `{ signal }` or `db.close()`.
Handlers run before ACK. Errors propagate without ACK, so make handlers
idempotent for redelivery after lease expiry. Type arguments don't validate JSON.
