"""Exercise the actual dev supervisor, two Uvicorn workers and Studio."""

import asyncio
import os
import re
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]


@asynccontextmanager
async def stack(mode="dev", app="examples.api:app", *, options=(), cwd=ROOT / "build", env=None):
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "sunstrike.dev", mode, *([app] if app else []),
        "--port", "0", "--broker-port", "0", "--dashboard-port", "0", *options,
        # The bundled example must also work from outside the import root.
        cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        env={**os.environ, "SUNSTRIKE_BINARY": str(ROOT / "build/sunstrike"), **(env or {})})
    ready = asyncio.Event()
    addresses = {}
    expected = {"App", "Dashboard", "socket"}
    if mode == "dev" and "--frontend" in options:
        expected.add("Frontend")

    async def logs():
        async for raw in process.stdout:
            line = raw.decode().strip()
            if match := re.fullmatch(r"(Dashboard|App|Frontend): (http://127.0.0.1:\d+)", line):
                addresses[match[1]] = match[2]
            if match := re.search(r"Unix socket: (.+)\)", line):
                addresses["socket"] = match[1]
            if expected <= addresses.keys():
                ready.set()
            if not ready.is_set():
                print(line)
        ready.set()

    reader = asyncio.create_task(logs())
    try:
        await asyncio.wait_for(ready.wait(), 15)
        assert expected <= addresses.keys(), f"{mode} exited before startup"
        yield addresses
    finally:
        if process.returncode is None:
            process.terminate()
        await asyncio.wait_for(process.wait(), 20)
        await reader
    assert process.returncode == 0 and not Path(addresses["socket"]).exists()
    for name in expected - {"socket"}:
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", int(addresses[name].rsplit(":", 1)[1]))
        except ConnectionRefusedError:
            continue
        writer.close()
        raise AssertionError(f"{name} still running after shutdown")


async def verify():
    async with stack(options=("--workers", "2")) as addresses:
        async with httpx.AsyncClient(base_url=addresses["App"], timeout=5, trust_env=False) as api:
            workers = set()
            for _ in range(10):
                checks = await asyncio.gather(*[api.get("/health") for _ in range(12)])
                workers.update(r.json()["worker_pid"] for r in checks)
                if len(workers) == 2:
                    break
                await asyncio.sleep(0.2)
            assert len(workers) == 2, workers
            results = await asyncio.gather(*[api.get("/products") for _ in range(40)])
            outcomes = [r.headers["x-sunstrike-cache"] for r in results]
            assert outcomes.count("MISS") == 1 and outcomes.count("HIT") == 39, outcomes
            assert len({r.content for r in results}) == 1
            origin = addresses["Dashboard"]
            for _ in range(20):
                response = await api.post(origin + "/api/metrics", json={}, headers={"Origin": origin})
                stats = response.raise_for_status().json()["metrics"]
                if stats["hits"] == 39:
                    break
                await asyncio.sleep(0.05)
            assert stats["hits"] == 39 and stats["misses"] == 1, stats
            print("Two workers, 40 requests, one origin call; Studio metrics verified.")


if __name__ == "__main__":
    asyncio.run(verify())
