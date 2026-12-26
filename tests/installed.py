"""Smoke-test the full wheel in a clean venv, outside the source checkout."""

import asyncio
import json
import os
from importlib.metadata import version
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.request import urlopen


APP = """import faulthandler
import os
import stat
import sys

print("Smoke app: importing FastAPI and Sunstrike", file=sys.stderr, flush=True)
assert not stat.S_ISFIFO(os.fstat(0).st_mode), "app inherited supervisor control pipe"
faulthandler.dump_traceback_later(8)
from fastapi import FastAPI
from sunstrike import Sunstrike

api = FastAPI()
sun = Sunstrike(api)

@api.get("/api/count")
@sun.cache("1m")
async def count(phase: str):
    await sun.set("ready", "yes", "1m")
    return await sun.incr("visits")

faulthandler.cancel_dump_traceback_later()
print("Smoke app: routes registered", file=sys.stderr, flush=True)
"""


async def run(root, mode):
    scripts = Path(sys.executable).parent
    windows = os.name == "nt"
    env = {key: os.environ[key] for key in ("HOME", "SYSTEMROOT", "TEMP", "TMP", "USERPROFILE")
           if key in os.environ}
    env["PATH"] = str(scripts)
    if windows:
        env["PATH"] += os.pathsep + str(Path(os.environ["SYSTEMROOT"]) / "System32")
        env["PYTHONIOENCODING"] = "cp1252"
    command = [scripts / "sunstrike"]
    if windows:
        # CI may lack a shared console. Trigger SIGINT inside the supervisor
        # instead of terminating the Windows console-script launcher.
        command = [sys.executable, "-c", """
import _thread, sys, threading
from sunstrike.dev import main
def stop():
    sys.stdin.readline()
    _thread.interrupt_main()
threading.Thread(target=stop, daemon=True).start()
sys.exit(main())
"""]
    process = await asyncio.create_subprocess_exec(
        *command, mode, "--port", "0", "--dashboard-port", "0", "--broker-port", "0",
        "--data-dir", "data", "--max-clients", "256", cwd=root, env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    addresses = {}
    try:
        # Let the CLI report its own startup deadline before the test watchdog.
        while line := await asyncio.wait_for(process.stdout.readline(), 60):
            print(line.decode(errors="replace").rstrip(), flush=True)
            if match := re.match(rb"Broker: 127.0.0.1:(\d+)", line):
                addresses["Broker"] = match[1].decode()
            if match := re.fullmatch(rb"(Dashboard|App): (http://127\.0\.0\.1:\d+)\s*", line):
                addresses[match[1].decode()] = match[2].decode()
            if len(addresses) == 3:
                break
        else:
            missing = {"App", "Dashboard", "Broker"} - addresses.keys()
            raise RuntimeError(f"{mode} exited with status {await process.wait()}; missing: {sorted(missing)}")
        port, url, studio = addresses["Broker"], addresses["App"], addresses["Dashboard"]
        report = json.loads(subprocess.check_output([
            scripts / "sunstrike", "doctor", "--json", "--broker-port", port,
            "--port", url.rsplit(":", 1)[1], "--dashboard-port", studio.rsplit(":", 1)[1]
        ], cwd=root, env=env, timeout=10))
        assert report["ok"] and len(report["checks"]) == 3, report
        client = scripts / ("sunstrike-cli.exe" if windows else "sunstrike-cli")
        if mode == "dev":
            (root / "tasks.py").write_text(
                "def sync(job):\n    assert job == 17\n"
                "async def asynchronous(job):\n    assert job == 17\n", encoding="utf-8")
            for name in ("sync", "asynchronous"):
                subprocess.check_call([client, "--port", port, "QPUSH", name, "17"], cwd=root, env=env)
                subprocess.check_call([scripts / "sunstrike", "worker", "tasks:" + name, name,
                                       "--broker-port", port, "--once"], cwd=root, env=env, timeout=10)
                assert subprocess.check_output([client, "--port", port, "QLEN", name],
                                               cwd=root, env=env).strip() == b"0"
        if mode == "serve":
            restored = subprocess.check_output([client, "--port", port, "GET", "ready"],
                                               cwd=root, env=env, timeout=4)
            assert restored.strip() == b"yes"
        for state in ("MISS", "HIT"):
            with urlopen(url + "/api/count?phase=" + mode, timeout=4) as result:
                assert result.headers["x-sunstrike-cache"] == state
                assert result.read() == (b"1" if mode == "dev" else b"2")
        with urlopen(studio, timeout=4) as result:
            assert b"Sunstrike Studio" in result.read()
        cli = subprocess.check_output([client, "--port", port, "GET", "ready"], cwd=root, env=env, timeout=4)
        assert cli.strip() == b"yes"
        assert subprocess.check_output([client, "--port", port, "SAVE"], cwd=root,
                                       env=env, timeout=4).strip() == b"OK"
        if mode == "serve":
            with urlopen(url, timeout=4) as result:
                assert result.read() == b"demo"
        stop = await asyncio.create_subprocess_exec(
            scripts / "sunstrike", "stop", cwd=root, env=env, stdout=asyncio.subprocess.PIPE)
        message, _ = await asyncio.wait_for(stop.communicate(), 55)
        assert stop.returncode == 0 and b"Sunstrike stopped." in message, message
        await asyncio.wait_for(process.wait(), 10)
    finally:
        if process.returncode is None:
            if windows:
                process.stdin.write(b"\n")
            else:
                process.terminate()
        process.stdin.close()
        await asyncio.wait_for(process.wait(), 20)
    assert process.returncode == 0, f"{mode} shutdown failed: exit {process.returncode}"


def detached(launcher, root):
    def cli(*args):
        return subprocess.check_output([launcher, *args], cwd=root, timeout=90).decode("utf-8")

    try:
        cli("serve", "-d", "--port", "0", "--broker-port", "0", "--no-dashboard")
        first = json.loads(cli("status", "--json"))
        assert first["detached"] and first["mode"] == "serve" and first["state"] == "running"
        url = f"http://127.0.0.1:{first['ports']['App']}"
        with urlopen(url + "/api/count?phase=detached", timeout=5) as response:
            assert response.read() == b"1"
        cli("restart")
        second = json.loads(cli("status", "--json"))
        assert first["pid"] == second["pid"] and first["ports"] == second["ports"]
        assert first["services"]["broker"] == second["services"]["broker"]
        assert first["services"]["uvicorn"] != second["services"]["uvicorn"]
        assert "Restarting application services" in cli("logs")
        with urlopen(url + "/api/count?phase=after", timeout=5) as response:
            assert response.read() == b"2"
    finally:
        cli("stop")


def check_agent_tools(launcher, root):
    def cli(*args):
        return subprocess.check_output([launcher, *args], cwd=root, timeout=15).decode("utf-8").strip()

    # Run without an app, broker, checkout or project instructions.
    manual = Path(cli("docs", "--path"))
    assert (manual.parent / "py.typed").is_file()
    index = json.loads(cli("docs", "--json"))
    assert index["version"] == version("sunstrike")
    assert index["signatures"]["Sunstrike.invalidate"]["async"]
    assert "X-Sunstrike-Cache" in cli("docs", "cache")
    assert "sunstrike db plan" in cli("docs", "database")
    assert "sunstrike rollback" in cli("docs", "deploy")
    assert "--revision" in cli("db", "migrate", "--help")
    assert "--dry-run" in cli("deploy", "--help")
    assert cli("docs", "--all") == (manual / "llms-full.txt").read_text(encoding="utf-8").strip()
    assert "AGENTS.md" in cli("init", "--ai", "--dry-run")
    assert not list(root.iterdir())
    cli("init", "--ai")
    assert (root / ".agents/skills/sunstrike/SKILL.md").read_bytes() == (manual / "SKILL.md").read_bytes()
    assert cli("init", "--ai").count("unchanged") == 5


async def main():
    launcher = Path(sys.executable).parent / ("sunstrike.exe" if os.name == "nt" else "sunstrike")
    assert b"serve" in subprocess.check_output([launcher, "--help"], timeout=10)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        check_agent_tools(launcher, root)
        (root / "backend/app").mkdir(parents=True)
        (root / "backend/app/main.py").write_text(APP)
        await run(root, "dev")
        (root / "web/dist").mkdir(parents=True)
        (root / "web/package.json").write_text('{"devDependencies":{"vite":"^8"}}')
        (root / "web/dist/index.html").write_text("demo")
        await run(root, "serve")
        detached(launcher, root)
        (root / "main.py").write_text(APP)
        result = subprocess.run([sys.executable, "-m", "sunstrike.dev", "dev"], cwd=root,
                                text=True, capture_output=True, timeout=5)
        assert result.returncode and "Multiple FastAPI apps" in result.stderr, result
        assert "Traceback" not in result.stderr
    print("Installed wheel: auto-discovery, CLI, Studio, cache and SPA passed.")


if __name__ == "__main__":
    asyncio.run(main())
