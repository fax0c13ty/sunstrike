"""Exercise the actual dev supervisor, two Uvicorn workers and Studio."""

import asyncio
import io
import json
import os
import re
import runpy
import signal
import socket
import sys
import tempfile
from contextlib import asynccontextmanager, redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from sunstrike import AsyncBroker, dev

ROOT = Path(__file__).resolve().parents[1]


@asynccontextmanager
async def stack(mode="dev", app="examples.api:app", *, options=(), cwd=ROOT / "build", env=None,
                offline=None, stop_signal=signal.SIGTERM, events=None):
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
            if events is not None:
                events.put_nowait(line)
            if match := re.match(r"Broker: 127.0.0.1:(\d+)", line):
                addresses["broker_port"] = int(match[1])
            if offline is not None and line.startswith("Broker offline;"):
                offline.set()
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
            process.send_signal(stop_signal)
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


async def verify_startup_failure():
    async def failed(port):
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "sunstrike.dev", "dev", "missing_sunstrike_app:app",
            "--port", str(port), "--broker-port", "0", "--no-dashboard",
            "--binary", str(ROOT / "build/sunstrike"), "--startup-timeout", "5",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            output, _ = await asyncio.wait_for(process.communicate(), 30)
        finally:
            if process.returncode is None:
                process.terminate()
                await asyncio.wait_for(process.wait(), 20)
        assert process.returncode == 1 and b"App: http://" not in output, output
        return output.decode(errors="replace")

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        output = await failed(port)
        assert f"Port {port} is busy" in output and "Broker:" not in output, output

    output = await failed(0)
    assert "uvicorn exited unexpectedly" in output, output
    match = re.search(r"Unix socket: (.+)\)", output)
    assert match and not Path(match[1]).exists(), output


async def verify_broker_exit():
    with tempfile.TemporaryDirectory() as directory:
        dist = Path(directory) / "dist"
        dist.mkdir()
        (dist / "index.html").write_text("SPA")
        # Record the managed PID, then replace the wrapper with the real broker.
        wrapper = Path(directory) / "broker"
        wrapper.write_text('#!/bin/sh\necho $$ > "$0.pid"\nexec "$SUNSTRIKE_BINARY" "$@"\n')
        wrapper.chmod(0o700)
        offline = asyncio.Event()
        async with stack("serve", options=("--frontend", str(dist), "--binary", str(wrapper),
                                           "--restart-limit", "0"),
                         offline=offline, stop_signal=signal.SIGINT) as addresses:
            async with httpx.AsyncClient(base_url=addresses["App"], trust_env=False) as api:
                first = await api.get("/api/products")
                assert first.headers["x-sunstrike-cache"] == "MISS"
                os.kill(int(wrapper.with_suffix(".pid").read_text()), signal.SIGTERM)
                await asyncio.wait_for(offline.wait(), 10)
                result = await api.get("/api/products")
                assert result.raise_for_status().json() == first.json()
                assert result.headers["x-sunstrike-cache"] == "BYPASS"


async def verify_recovery():
    events = asyncio.Queue()

    async def until(prefix):
        async def read():
            while not (line := await events.get()).startswith(prefix):
                pass
            return line
        return await asyncio.wait_for(read(), 20)

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        wrapper = root / "broker"
        # Simulate a failed first restart before normal recovery.
        wrapper.write_text('#!/bin/sh\nif test -f "$0.fail"; then exit 7; fi\n'
                           'echo $$ > "$0.pid"\nexec "$SUNSTRIKE_BINARY" "$@"\n')
        wrapper.chmod(0o700)
        studio = root / "studio.py"
        studio.write_text(
            "import os, runpy\nfrom pathlib import Path\n"
            "Path(__file__).with_suffix('.pid').write_text(str(os.getpid()))\n"
            f"runpy.run_path({str(ROOT / 'dashboard/server.py')!r}, run_name='__main__')\n")
        options = ("--binary", str(wrapper), "--restart-limit", "2",
                   "--data-dir", str(root / "data"))
        async with stack(options=options, events=events,
                         env={"SUNSTRIKE_DASHBOARD": str(studio)}) as addresses:
            async def doctor(path, expected):
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "sunstrike.dev", "doctor", "--json",
                    "--port", addresses["App"].rsplit(":", 1)[1],
                    "--dashboard-port", addresses["Dashboard"].rsplit(":", 1)[1],
                    "--broker-port", str(addresses["broker_port"]), "--health-path", path,
                    stdout=asyncio.subprocess.PIPE)
                output, _ = await asyncio.wait_for(proc.communicate(), 8)
                report = json.loads(output)
                assert proc.returncode == int(not expected) and report["ok"] == expected, report
                return {c["service"]: c for c in report["checks"]}

            report = await doctor("/health", True)
            assert report["broker"]["persistence"]
            assert not (await doctor("/missing", False))["app"]["ok"]
            async with AsyncBroker(port=addresses["broker_port"]) as db, \
                    httpx.AsyncClient(base_url=addresses["App"], trust_env=False) as api:
                first = await api.get("/products")
                assert first.headers["x-sunstrike-cache"] == "MISS"
                await db.push("work", "recover")
                fail = root / "broker.fail"
                fail.touch()
                os.kill(int((root / "broker.pid").read_text()), signal.SIGKILL)
                os.kill(int((root / "studio.pid").read_text()), signal.SIGKILL)
                await until("Broker offline;")
                assert (await api.get("/products")).headers["x-sunstrike-cache"] == "BYPASS"
                assert not (await doctor("/health", False))["broker"]["ok"]
                await until("broker exited (status 7); retry 2/2")
                fail.unlink()
                await until("broker recovered")
                assert (await doctor("/health", True))["studio"]["ok"]
                restored = await api.get("/products")
                assert restored.headers["x-sunstrike-cache"] == "HIT"
                assert restored.json() == first.json()
                job = await db.take("work")
                assert job and job.payload == "recover"
                assert await db.ack("work", job.receipt)
                os.kill(first.json()["origin_pid"], signal.SIGKILL)
                await until("uvicorn recovered")
                assert (await api.get("/health")).json()["worker_pid"] != first.json()["origin_pid"]
                assert (await api.get("/products")).headers["x-sunstrike-cache"] == "HIT"
                await doctor("/health", True)
                os.kill(int((root / "broker.pid").read_text()), signal.SIGKILL)
                await until("broker offline (status")
                assert (await api.get("/products")).headers["x-sunstrike-cache"] == "BYPASS"
                print("Recovery: retry, persistence, worker restart, limit and doctor passed.")


async def verify():
    verify_cold_start()
    verify_shutdown_race()
    await verify_startup_failure()
    await verify_broker_exit()
    await verify_recovery()
    # Binding an IPv4 loopback listener must not depend on a working resolver.
    dashboard = runpy.run_path(str(ROOT / "dashboard/server.py"))
    with patch("socket.getfqdn", side_effect=AssertionError("unexpected reverse DNS")):
        with dashboard["DashboardServer"](("127.0.0.1", 0), dashboard["Dashboard"]) as server:
            assert server.server_port == server.server_address[1] != 0

    # Redirected Windows consoles can have a legacy encoding even on modern Python.
    async with stack(options=("--workers", "2"), env={"PYTHONIOENCODING": "cp1252"}) as addresses:
        async with httpx.AsyncClient(base_url=addresses["App"], timeout=5, trust_env=False) as api:
            # Uvicorn distributes connections, not requests. A keep-alive pool
            # opened before the second worker is ready can stay on one PID.
            workers = set()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 10
            while len(workers) < 2 and loop.time() < deadline:
                checks = await asyncio.gather(*(
                    api.get("/health", headers={"Connection": "close"}) for _ in range(12)
                ))
                workers.update(r.raise_for_status().json()["worker_pid"] for r in checks)
                if len(workers) < 2:
                    await asyncio.sleep(0.1)
            assert len(workers) == 2, f"Expected two serving Uvicorn workers, observed PIDs: {workers}"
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
