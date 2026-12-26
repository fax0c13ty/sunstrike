"""Read-only, deadline-bounded checks of the local Sunstrike stack."""

import argparse
import asyncio
import json
import time

from .async_broker import AsyncBroker
from ._resp import BrokerError


def _port(text):
    value = int(text)
    if not 1 <= value <= 65535:
        raise argparse.ArgumentTypeError("use the actual listening port (1-65535)")
    return value


def _path(text):
    if not text.startswith("/") or not all(33 <= ord(c) < 127 for c in text):
        raise argparse.ArgumentTypeError("expected an HTTP path such as /health")
    return text


def add_parser(modes):
    parser = modes.add_parser("doctor", help="check a running local stack")
    parser.add_argument("--port", type=_port, default=8000)
    parser.add_argument("--broker-port", type=_port, default=6380)
    dashboard = parser.add_mutually_exclusive_group()
    dashboard.add_argument("--dashboard-port", type=_port, default=8080)
    dashboard.add_argument("--no-dashboard", action="store_true")
    parser.add_argument("--frontend-port", type=_port, help="also check Vite")
    parser.add_argument("--health-path", type=_path, help="require GET PATH to return 2xx")
    parser.add_argument("--json", action="store_true")


async def _broker(port):
    async with AsyncBroker(port=port, timeout=2) as db:
        if await db.command("PING") != b"PONG":
            raise ConnectionError("unexpected PING reply")
        stats = await db.command("STATS")
        if not isinstance(stats, list) or len(stats) % 2:
            raise ConnectionError("invalid STATS reply")
        values = dict(zip(stats[::2], stats[1::2]))
        if values.get(b"persistence") not in (0, 1):
            raise ConnectionError("missing Sunstrike persistence status")
        return {"persistence": bool(values[b"persistence"])}


async def _http(port, path):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        method = "GET" if path else "HEAD"
        writer.write(f"{method} {path or '/'} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                     "Connection: close\r\n\r\n".encode("ascii"))
        await writer.drain()
        parts = (await reader.readline()).split()
        if len(parts) < 2 or not parts[0].startswith(b"HTTP/"):
            raise ConnectionError("missing HTTP response")
        status = int(parts[1])
        if not 200 <= status < (300 if path else 500):
            raise ConnectionError(f"HTTP {status}")
        return {"http": status}
    finally:
        writer.close()


async def _check(name, port, probe):
    start = time.monotonic()
    try:
        detail = await asyncio.wait_for(probe, timeout=2)
        ok = True
    except (OSError, asyncio.TimeoutError, BrokerError, ValueError, TypeError,
            asyncio.IncompleteReadError, asyncio.LimitOverrunError) as exc:
        detail = {"error": str(exc) or "timeout"}
        ok = False
    return {"service": name, "port": port, "ok": ok,
            "ms": round((time.monotonic() - start) * 1000, 1), **detail}


async def _checks(args):
    probes = [_check("broker", args.broker_port, _broker(args.broker_port)),
              _check("app", args.port, _http(args.port, args.health_path))]
    if not args.no_dashboard:
        probes.append(_check("studio", args.dashboard_port, _http(args.dashboard_port, "/")))
    if args.frontend_port:
        probes.append(_check("vite", args.frontend_port, _http(args.frontend_port, "/")))
    return await asyncio.gather(*probes)


def run(args):
    checks = asyncio.run(_checks(args))
    ok = all(c["ok"] for c in checks)
    if args.json:
        print(json.dumps({"ok": ok, "checks": checks}))
    else:
        for check in checks:
            status = "OK" if check["ok"] else "FAIL"
            detail = check.get("error", "")
            if "http" in check:
                detail = f"HTTP {check['http']}"
            if "persistence" in check:
                detail = "persistence on" if check["persistence"] else "memory only"
            print(f"{status:4} {check['service']:7} 127.0.0.1:{check['port']} "
                  f"{check['ms']}ms  {detail}")
    return 0 if ok else 1
