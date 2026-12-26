"""Run against an isolated broker built in build/ with the Python extras installed."""

import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from sunstrike import AsyncBroker, BrokerError, Sunstrike

ROOT = Path(__file__).resolve().parents[1]


class Integration(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(folder.cleanup)
        self.path = str(Path(folder.name) / "broker.sock")
        self.server = subprocess.Popen(
            [ROOT / "build/sunstrike", "--port", "0", "--socket", self.path],
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.server.stdout.close)
        self.addCleanup(self.server.wait, 5)
        self.addCleanup(self.server.terminate)
        self.port = int(self.server.stdout.readline().strip().split(":")[1])
        self.db = AsyncBroker(socket_path=self.path, timeout=2)
        self.addAsyncCleanup(self.db.close)

    def client(self, app):
        client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(client.aclose)
        return client

    def test_async_pool(self):
        subprocess.run([sys.executable, ROOT / "tests/async_sdk.py", str(self.port), self.path],
                       check=True, timeout=20)

    async def test_shared_cache(self):
        calls = 0

        def worker(db):
            app = FastAPI()
            sun = Sunstrike(app, broker=db)

            @app.get("/items/{item}")
            @sun.cache(ttl="1m", tag="catalog")
            async def items(item: int, lang: str = "en"):
                nonlocal calls
                calls += 1
                await asyncio.sleep(0.08)
                return [item, lang, calls]

            return self.client(app), sun

        other = AsyncBroker(port=self.port, timeout=2)
        self.addAsyncCleanup(other.close)
        a, sun = worker(self.db)
        b, _ = worker(other)
        responses = await asyncio.gather(*[c.get("/items/1") for c in [a, b] * 10])
        self.assertEqual(calls, 1)
        self.assertTrue(all(r.json() == [1, "en", 1] for r in responses))
        stats = json.loads(await self.db.command("METRICS"))
        self.assertEqual((stats["hits"], stats["misses"]), (19, 1))
        self.assertEqual(stats["endpoints"][0]["route"], "GET /items/{item}")
        await a.get("/items/1?lang=fr")
        await b.get("/items/2")
        await sun.invalidate("catalog")
        await b.get("/items/1")
        self.assertEqual(calls, 4)
        self.server.terminate()
        self.server.wait(3)
        result = await a.get("/items/1")
        self.assertEqual(result.json(), [1, "en", 5])
        self.assertEqual(result.headers["x-sunstrike-cache"], "BYPASS")

    async def test_bypass(self):
        app = FastAPI()
        sun = Sunstrike(app, broker=self.db)
        calls = 0

        async def guard():
            nonlocal calls
            calls += 1
            return calls

        @app.get("/private")
        @sun.cache()
        async def private(user=Depends(guard)):
            return user

        @app.get("/public")
        @sun.cache()
        async def public():
            return await guard()

        @app.get("/cookie")
        @sun.cache()
        async def cookie():
            return JSONResponse(await guard(), headers={"Set-Cookie": "x=1; Max-Age=0"})

        @app.get("/error")
        @sun.cache()
        async def error():
            return JSONResponse(await guard(), status_code=503)

        c = self.client(app)
        for path in ["/private", "/cookie", "/error"]:
            self.assertNotEqual((await c.get(path)).content, (await c.get(path)).content)
        first = await c.get("/public")
        for header in ["Authorization", "Cookie", "X-API-Key", "Cache-Control"]:
            result = await c.get("/public", headers={header: "private"})
            self.assertNotEqual(first.content, result.content)
        self.assertEqual(first.content, (await c.get("/public")).content)

    async def test_uncacheable_waiters_do_not_serialize(self):
        app = FastAPI()
        sun = Sunstrike(app, broker=self.db)
        all_waiting = asyncio.Event()
        attempts = 0
        command = self.db.command

        async def observe(*args):
            nonlocal attempts
            reply = await command(*args)
            if args[0] == "SET" and args[1].endswith(":lock"):
                attempts += 1
                if attempts == 12:
                    all_waiting.set()
            return reply

        @app.get("/missing")
        @sun.cache()
        async def missing():
            await asyncio.wait_for(all_waiting.wait(), 5)
            raise HTTPException(404)

        c = self.client(app)
        with patch.object(self.db, "command", observe):
            results = await asyncio.gather(*(c.get("/missing") for _ in range(12)))
        self.assertTrue(all(r.status_code == 404 for r in results))
        self.assertEqual(attempts, 12)
        self.assertFalse(any(k.endswith(b":lock") for k in await command("KEYS")))

    async def test_rejected_store_releases_lease(self):
        server = subprocess.Popen([ROOT / "build/sunstrike", "--port", "0", "--max-bytes", "1024"],
                                  stdout=subprocess.PIPE, text=True)
        self.addCleanup(server.stdout.close)
        self.addCleanup(server.wait, 5)
        self.addCleanup(server.terminate)
        async with AsyncBroker(port=int(server.stdout.readline().split(":")[1])) as db:
            app = FastAPI()
            sun = Sunstrike(app, broker=db)

            @app.get("/large")
            @sun.cache()
            async def large():
                return "x" * 2048

            c = self.client(app)
            for _ in range(2):
                response = await c.get("/large")
                self.assertEqual(response.json(), "x" * 2048)
                self.assertEqual(response.headers["x-sunstrike-cache"], "BYPASS")
                self.assertFalse(any(k.endswith(b":lock") for k in await db.command("KEYS")))

    async def test_stale_and_invalidation(self):
        app = FastAPI()
        sun = Sunstrike(app, broker=self.db)
        calls = 0

        @app.get("/counter")
        @sun.cache(ttl="200ms", stale="10s", tag="counter")
        async def counter():
            nonlocal calls
            calls += 1
            return calls

        c = self.client(app)
        self.assertEqual((await c.get("/counter")).json(), 1)
        await asyncio.sleep(0.25)
        stale = await c.get("/counter")
        self.assertEqual(stale.headers["x-sunstrike-cache"], "STALE")
        self.assertEqual(stale.json(), 1)
        self.assertEqual((await c.get("/counter")).json(), 2)

        entered = asyncio.Event()
        release = asyncio.Event()

        @sun.memoize(ttl="5s", tag="counter")
        async def compute():
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()
            return calls

        pending = asyncio.create_task(compute())
        await asyncio.wait_for(entered.wait(), 2)
        await sun.invalidate("counter")
        release.set()
        self.assertEqual(await pending, 3)
        self.assertEqual(await compute(), 4)
        self.assertEqual(await compute(), 4)

    async def test_cancel_lease_acquisition(self):
        sun = Sunstrike(FastAPI(), broker=self.db, wait=0)
        acquired = asyncio.Event()
        command = self.db.command

        async def interrupt_read(*args):
            if args[0] == "GET" and acquired.is_set():
                await asyncio.Future()
            reply = await command(*args)
            if args[0] == "SET" and args[1].endswith(":lock") and reply:
                acquired.set()
            return reply

        @sun.memoize()
        async def compute():
            return 42

        with patch.object(self.db, "command", interrupt_read):
            task = asyncio.create_task(compute())
            await asyncio.wait_for(acquired.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(any(k.endswith(b":lock") for k in await command("KEYS")))
        self.assertEqual(await compute(), 42)

    async def test_repair_cached_response(self):
        app = FastAPI()
        sun = Sunstrike(app, broker=self.db)
        calls = 0

        @app.get("/catalog")
        @sun.cache("1m", stale="2m")
        async def catalog():
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.02)
            return calls

        client = self.client(app)
        self.assertEqual((await client.get("/catalog")).json(), 1)
        key, = [k for k in await self.db.command("KEYS") if b":tag:" not in k]
        valid = await self.db.command("GET", key)

        # An old reader must not delete a newer response from a concurrent writer.
        await self.db.command("SET", key, valid[:8] + b"old format")
        command = self.db.command

        async def replace_before_delete(*args):
            if args[:2] == ("DELIF", key.decode()):
                await command("SET", key, valid, "TTL", "1m")
            return await command(*args)

        with patch.object(self.db, "command", replace_before_delete):
            response = await client.get("/catalog")
        self.assertEqual(response.json(), 1)
        self.assertEqual(calls, 1)

        for invalid in (b"short", valid[:8] + b"old format", bytes(8) + b"old format", valid[:-1]):
            await command("SET", key, invalid, "TTL", "1m")
            before = calls
            results = await asyncio.gather(*(client.get("/catalog") for _ in range(8)))
            self.assertEqual(calls, before + 1)
            self.assertEqual({r.json() for r in results}, {calls})
            self.assertEqual(sum(r.headers["x-sunstrike-cache"] == "MISS" for r in results), 1)
            self.assertEqual((await client.get("/catalog")).headers["x-sunstrike-cache"], "HIT")

    async def test_repair_memoized_result(self):
        sun = Sunstrike(FastAPI(), broker=self.db)
        calls = 0

        @sun.memoize("1m")
        async def compute():
            nonlocal calls
            calls += 1
            return None

        await compute()
        key, = [k for k in await self.db.command("KEYS") if b":tag:" not in k]
        await self.db.command("SET", key, bytes(8) + b"invalid JSON", "TTL", "1m")
        self.assertIsNone(await compute())
        self.assertIsNone(await compute())
        self.assertEqual(calls, 2)

    async def test_atomic_commands(self):
        cmd = self.db.command
        await cmd("SET", "lock", "old", "TTL", "10ms")
        await asyncio.sleep(0.03)
        await cmd("SET", "lock", "new", "NX")
        self.assertEqual(await cmd("DELIF", "lock", "old"), 0)
        self.assertEqual(await cmd("SETIF", "lock", "old", "data", "1", "TTL", "1m"), 0)
        self.assertEqual(await cmd("SETIF", "lock", "new", "data", "2", "TTL", "1m"), 1)
        self.assertEqual(await cmd("EXISTS", "lock"), 0)
        self.assertEqual(await cmd("GETDEL", "data"), b"2")
        self.assertIsNone(await cmd("GET", "data"))
        await cmd("SET", "n", 2**63 - 1)
        with self.assertRaises(BrokerError):
            await cmd("INCR", "n")
        self.assertEqual(await cmd("GET", "n"), str(2**63 - 1).encode())

    async def test_async_worker_rejects_expired_delivery(self):
        command = self.db.command

        async def delayed_take(*args):
            reply = await command(*args)
            if args[0] == "QTAKE":
                await asyncio.sleep(0.1)
            return reply

        async def expired(_):
            self.fail("Ran the handler after the lease expired in transit")

        await self.db.enqueue("late", 42)
        with patch.object(self.db, "command", delayed_take):
            with self.assertRaisesRegex(BrokerError, "receipt no longer valid"):
                await self.db.worker("late", expired, lease="50ms", once=True)
        self.assertEqual((await self.db.take("late")).payload, "42")

    async def test_async_worker_survives_bad_jobs(self):
        await self.db.enqueue("work", "broken")
        await self.db.enqueue("work", "slow")
        handled = []
        finished = asyncio.Event()

        async def process(item):
            handled.append(item)
            if item == "broken":
                if handled.count(item) == 2:
                    finished.set()
                raise ValueError("failed")
            # Complete after the initial lease. Without renewal, the final ACK
            # fails and the slow job remains outstanding or is delivered twice.
            await asyncio.sleep(1.25)

        with self.assertLogs("sunstrike.worker", level="ERROR"):
            worker = asyncio.create_task(self.db.worker("work", process, lease="1s",
                                         retries=1, retry_delay="100ms", poll_interval=0.01))
            try:
                await asyncio.wait_for(finished.wait(), 5)
                for _ in range(100):
                    if await self.db.depth("work:dead"):
                        break
                    await asyncio.sleep(0.01)
                self.assertFalse(worker.done())
                self.assertEqual(await self.db.depth("work"), 0)
                self.assertEqual(handled, ["broken", "slow", "broken"])
                self.assertEqual((await self.db.take("work:dead")).payload, '"broken"')
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    async def test_worker_retains_receipt_on_invalid_utf8(self):
        await self.db.command("QPUSH", "raw", b"\xff")
        with self.assertLogs("sunstrike.worker", level="ERROR"):
            self.assertTrue(await self.db.worker("raw", asyncio.sleep, retries=0, once=True))
        self.assertEqual(await self.db.depth("raw"), 0)
        receipt, payload = await self.db.command("QTAKE", "raw:dead")
        self.assertEqual(payload, b"\xff")
        self.assertTrue(await self.db.ack("raw:dead", receipt))


if __name__ == "__main__":
    unittest.main()
