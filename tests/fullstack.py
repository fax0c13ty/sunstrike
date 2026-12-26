"""End-to-end tests; run npm ci and npm run build in examples/frontend first."""

import asyncio
import os
import signal
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx
from websockets.asyncio.client import connect

from dev_stack import ROOT, stack

FRONTEND = ROOT / "examples/frontend"
HTML = {"Accept": "text/html"}


async def demo():
    config = FRONTEND / "vite.config.ts"
    original = config.read_bytes()
    async with stack(app=None, cwd=ROOT, options=("--frontend-port", "0")) as urls:
        async with httpx.AsyncClient(base_url=urls["Frontend"], trust_env=False) as web:
            assert "/@vite/client" in (await web.get("/", headers=HTML)).text
            assert (await web.get("/@vite/client")).status_code == 200
            response = await web.get("/api/products?category=books")
            assert response.json()["category"] == "books"
            assert response.headers["x-sunstrike-cache"] == "MISS"
            assert (await web.get("/api/products?category=books")).headers["x-sunstrike-cache"] == "HIT"
            assert (await web.get("/api/missing", headers=HTML)).status_code == 404
            assert (await web.get("/apiary", headers=HTML)).status_code == 200
    assert config.read_bytes() == original

    async with stack("serve", options=("--frontend", FRONTEND / "dist", "--workers", "2"),
                     env={"PATH": ""}) as urls:
        async with httpx.AsyncClient(base_url=urls["App"], trust_env=False) as web:
            index = await web.get("/")
            assert index.content == (FRONTEND / "dist/index.html").read_bytes()
            assert (await web.get("/teams/42", headers=HTML)).content == index.content
            assert (await web.get("/api/products")).json()["items"] == ["poster", "sticker"]
            assert (await web.get("/api/missing", headers=HTML)).status_code == 404
            assert (await web.get("/docs")).status_code == 200


async def custom_proxy(directory, key):
    # Exercise an existing project with a stale target, rewrite and unrelated rule.
    (directory / "node_modules").symlink_to(FRONTEND / "node_modules", target_is_directory=True)
    (directory / "package.json").write_text('{"type":"module"}')
    (directory / "vite.config.mjs").write_text("""
import { writeFileSync } from 'node:fs'
writeFileSync('vite.pid', String(process.pid))
export default { server: { proxy: {
  '^/backend/search/': { target: 'http://127.0.0.1:1', bypass: (_req, res) => {
    res.setHeader('X-Project-Proxy', 'search')
    return false
  } },
  '%s': { target: 'http://127.0.0.1:1', rewrite: url => url.replace(/^\\/backend\\/?/, '/') },
  '/other': { target: 'http://127.0.0.1:1', bypass: (_req, res) => {
    res.setHeader('X-Project-Proxy', 'preserved')
    return false
  } },
} } }
""" % key)
    (directory / "index.html").write_text("<p>Project home</p>")
    (directory / "sample.py").write_text("""
from fastapi import FastAPI, WebSocket
app = FastAPI()
@app.get("/")
async def root(value: str):
    return {"echo": value}
@app.websocket("/events")
async def events(ws: WebSocket):
    await ws.accept()
    await ws.send_text(await ws.receive_text())
    await ws.close()
""")
    options = ("--frontend", ".", "--frontend-port", "0", "--api-prefix", "/backend")
    events = asyncio.Queue()
    async with stack(app="sample:app", options=options, cwd=directory, events=events) as urls:
        async with httpx.AsyncClient(base_url=urls["Frontend"], trust_env=False) as web:
            response = await web.get("/backend/?value=hello")
            assert response.json() == {"echo": "hello"}
            assert (await web.get("/backend?value=root")).json() == {"echo": "root"}
            assert (await web.get("/backend/search/items")).headers["x-project-proxy"] == "search"
            assert "Project home" in (await web.get("/backend-ui", headers=HTML)).text
            assert (await web.get("/other")).headers["x-project-proxy"] == "preserved"
            if key.startswith("^"):
                os.kill(int((directory / "vite.pid").read_text()), signal.SIGKILL)
                async def wait_for_restart():
                    while not (await events.get()).startswith("vite recovered"):
                        pass
                await asyncio.wait_for(wait_for_restart(), 20)
                assert (await web.get("/backend/?value=again")).json() == {"echo": "again"}
        async with connect(urls["Frontend"].replace("http:", "ws:") + "/backend/events") as ws:
            await ws.send("sunstrike")
            assert await asyncio.wait_for(ws.recv(), 3) == "sunstrike"


def failures():
    def reject(*args):
        result = subprocess.run(
            [sys.executable, "-m", "sunstrike.dev", args[0], "examples.api:app",
             "--port", "0", "--no-dashboard", "--broker-port", "0", *args[1:]],
            cwd=ROOT, env={**os.environ, "SUNSTRIKE_BINARY": str(ROOT / "build/sunstrike")},
            capture_output=True, text=True, timeout=15)
        assert result.returncode != 0 and "Traceback" not in result.stderr, result
        return result.stderr

    assert "source tree" in reject("serve", "--frontend", FRONTEND)
    assert "directory not found" in reject("dev", "--frontend", FRONTEND / "nonexistent")
    assert "--api-prefix" in reject("dev", "--frontend", FRONTEND, "--api-prefix", "/")
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        reject("dev", "--frontend", FRONTEND, "--frontend-port", str(occupied.getsockname()[1]))


async def main():
    failures()
    await demo()
    for key in ("/backend", "^/backend/"):
        with tempfile.TemporaryDirectory(dir=ROOT / "build") as temp:
            await custom_proxy(Path(temp), key)
    print("Fullstack dev, proxy, WebSocket, SPA, failure and shutdown checks passed.")


if __name__ == "__main__":
    asyncio.run(main())
