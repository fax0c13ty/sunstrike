import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { test } from "node:test";
import { Broker } from "./dist/index.js";

const port = Number(process.argv[2] ?? 6380);

function smoke(name, run) {
  test(name, { timeout: 5000 }, async t => {
    const namespace = `ts-${randomUUID()}`;
    const db = new Broker({ port, namespace });
    t.after(() => db.close());
    await run(db, namespace);
  });
}

smoke("KV: TTL, NX, partial UTF-8 replies and recovery after an error", async db => {
  const value = "☀\r\n".repeat(30000);
  assert.equal(await db.set("key", value, { ttl: "1m", nx: true }), true);
  assert.equal(await db.set("key", "other", { nx: true }), false);
  const [actual, ttl] = await Promise.all([db.get("key"), db.pttl("key")]);
  assert.equal(actual, value);
  assert.ok(ttl > 0 && ttl <= 60000);
  await assert.rejects(db.set("key", "", { ttl: 0 }), /ERR/);
  assert.equal(await db.delete("key"), true);
  assert.equal(await db.get("key"), null);
  assert.equal(await db.pttl("key"), -2);
});

smoke("queue: only the current receipt acknowledges the job", async db => {
  const id = await db.push("jobs", "poster.png", { deduplicationKey: "poster" });
  assert.ok(id > 0);
  assert.equal(await db.push("jobs", "duplicate", { deduplicationKey: "poster" }), id);
  const job = await db.take("jobs", { lease: "10s" });
  assert.equal(await db.jobId("jobs", job.receipt), id);
  assert.equal(job.payload, "poster.png");
  assert.equal(await db.depth("jobs"), 1);
  assert.equal(await db.ack("jobs", job.receipt), true);
  assert.equal(await db.ack("jobs", job.receipt), false);
  assert.equal(await db.take("jobs"), null);
  assert.equal(await db.depth("jobs"), 0);
});

smoke("worker: a rejected handler leaves JSON work for redelivery", async db => {
  const data = { file: "☀.png" };
  await db.enqueue("render", data);
  await assert.rejects(db.worker("render", async () => {
    throw new Error("retry");
  }, { once: true, lease: 50 }), /retry/);
  assert.equal(await db.depth("render"), 1);
  const stop = new AbortController();
  await db.worker("render", payload => {
    assert.deepEqual(payload, data);
    stop.abort();
  }, { signal: stop.signal });
  assert.equal(await db.depth("render"), 0);
});

smoke("worker: renews long work and dead-letters repeated failures", async db => {
  await db.enqueue("long", 1);
  await db.workOnce("long", async () => {
    await new Promise(resolve => setTimeout(resolve, 350));
    assert.equal(await db.take("long"), null);
  }, { lease: 180 });
  await db.push("broken", "bad json");
  await db.workOnce("broken", () => {}, { retries: 0 });
  assert.equal(await db.depth("broken"), 0);
  assert.equal((await db.take("broken:dead")).payload, "bad json");
});

smoke("events: immediate publish and set after subscription acknowledgments", async (db, channel) => {
  let message, change;
  const received = new Promise(resolve => { message = resolve; });
  const changed = new Promise(resolve => { change = resolve; });
  const sub = await db.subscribe(channel, (...args) => message(args));
  const watch = await db.watch("kv/", (...args) => change(args));
  assert.equal(await db.publish(channel, "☀\r\n"), 1);
  assert.equal(await db.set("kv/key", "ready", { ttl: "1m" }), true);
  assert.deepEqual(await received, ["☀\r\n", channel]);
  assert.deepEqual(await changed, [`${channel}/kv/key`, "set"]);
  sub.close();
  watch.close();
  assert.equal(await sub.closed, undefined);
  assert.equal(await watch.closed, undefined);
  await db.delete("kv/key");
});
