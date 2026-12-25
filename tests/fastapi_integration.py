"""Run against an isolated broker built in build/ with the Python extras installed."""

import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi import Depends, FastAPI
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


if __name__ == "__main__":
    unittest.main()
