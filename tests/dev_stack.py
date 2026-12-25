"""Exercise the actual dev supervisor, two Uvicorn workers and Studio."""

import asyncio
import io
import os
import re
import runpy
import signal
import socket
import sys
from contextlib import asynccontextmanager, redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from sunstrike import dev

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
    if mode == "dev" and ("--frontend" in options or "--frontend-port" in options):
        expected.add("Frontend")

    async def logs():
        async for raw in process.stdout:
            line = raw.decode(errors="replace").strip()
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
        # Must outlast broker startup, HTTP readiness and cleanup on failure.
        await asyncio.wait_for(ready.wait(), 70)
        missing = expected - addresses.keys()
        assert not missing, f"{mode} exited before startup; missing: {sorted(missing)}"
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


def verify_cold_start():
    # Real TCP probes, simulated elapsed time: either child can be slow in CI.
    for slow in ("App", "Dashboard"):
        with socket.socket() as app, socket.socket() as studio, patch.object(dev, "time") as clock:
            services = {"App": app, "Dashboard": studio}
            for name, listener in services.items():
                listener.bind(("127.0.0.1", 0))
                if name != slow:
                    listener.listen()
            ports = {name: s.getsockname()[1] for name, s in services.items()}
            clock.monotonic.side_effect = [0, 11, 12]
            clock.sleep.side_effect = lambda _: services[slow].listen()
            log = io.StringIO()
            with redirect_stderr(log):
                dev._Supervisor().wait_http(ports, timeout=dev.STARTUP_TIMEOUT)
            assert f"{slow} on 127.0.0.1:{ports[slow]}" in log.getvalue()
            assert all(f"{name} on" not in log.getvalue() for name in services if name != slow)


def verify_shutdown_race():
    # Darwin may deny the signal-0 probe as the last group member exits.
    child = Mock(pid=123)
    child.wait.return_value = 0
    with patch.object(dev.sys, "platform", "darwin"), \
            patch.object(dev.os, "killpg", side_effect=[None, PermissionError("group gone")]):
        dev._Supervisor._close_posix(child)
    child.wait.assert_called_once()

    # An actual failure to send SIGTERM must not be mistaken for successful cleanup.
    with patch.object(dev.os, "killpg", side_effect=PermissionError("live child")) as send:
        try:
            dev._Supervisor._close_posix(child)
        except PermissionError:
            send.assert_called_once_with(child.pid, signal.SIGTERM)
        else:
            raise AssertionError("SIGTERM permission error was suppressed")


async def verify():
    verify_cold_start()
    verify_shutdown_race()
    # Binding an IPv4 loopback listener must not depend on a working resolver.
    dashboard = runpy.run_path(str(ROOT / "dashboard/server.py"))
    with patch("socket.getfqdn", side_effect=AssertionError("unexpected reverse DNS")):
        with dashboard["DashboardServer"](("127.0.0.1", 0), dashboard["Dashboard"]) as server:
            assert server.server_port == server.server_address[1] != 0

    # Redirected Windows consoles can have a legacy encoding even on modern Python.
    async with stack(options=("--workers", "2"), env={"PYTHONIOENCODING": "cp1252"}) as addresses:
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
