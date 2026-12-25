"""Local Sunstrike dashboard. Run from source; no package installation needed."""

import argparse
import json
import math
import re
import sys
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "sdk" / "python"))
from sunstrike import Broker, BrokerError


ASSETS = {
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/": ("index.html", "text/html"),
    "/app.css": ("app.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
}
FIELDS = {
    "/api/metrics": set(),
    "/api/list": {"kind", "prefix"},
    "/api/inspect": {"kind", "name"},
    "/api/set": {"name", "value", "ttl"},
    "/api/enqueue": {"name", "payload", "delay"},
}
MAX_BODY = 1024 * 1024
CACHE_PREFIX = "__sun:"


def metrics(raw):
    def check_numbers(row, fields):
        if not isinstance(row, dict):
            raise ValueError
        for field in fields:
            value = row.get(field)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError

    snapshot = json.loads(raw)
    common = ("requests", "p95_ms", "hits", "misses", "errors")
    check_numbers(snapshot, common + ("window_s", "rps", "p50_ms", "p99_ms", "stale", "bypass", "bytes"))
    if snapshot["window_s"] != 60 or not isinstance(snapshot.get("endpoints"), list):
        raise ValueError
    for row in snapshot["endpoints"]:
        check_numbers(row, common)
        if not isinstance(row.get("route"), str):
            raise ValueError
    return snapshot


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate field.")
    return result


def validate(path, body):
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=unique_fields)
        if (not isinstance(data, dict) or data.keys() != FIELDS[path]
                or not all(isinstance(v, str) for v in data.values())):
            raise ValueError
        for value in data.values():
            value.encode("utf-8")
    except (ValueError, RecursionError):
        raise ValueError("Expected a UTF-8 JSON object with the required string fields.") from None
    if "kind" in data and data["kind"] not in ("keys", "queues"):
        raise ValueError("Unknown collection.")
    if "name" in data and not data["name"]:
        raise ValueError("Enter a name.")
    duration = data.get("ttl") or data.get("delay")
    if duration and not re.fullmatch(r"[1-9][0-9]{0,10}(ms|s|m|h|d)", duration):
        raise ValueError("Use a positive duration like 500ms, 30s, 2m, 1h or 7d (max 365d).")
    return data


def execute(client, path, data):
    command = client.command
    if path == "/api/metrics":
        return {"metrics": metrics(command("METRICS"))}
    if path == "/api/list":
        stats = command("STATS")
        prefix = data["prefix"]
        names = command(data["kind"].upper(), *([prefix] if prefix else []))
        if data["kind"] == "keys":
            names = [name for name in names if not name.startswith(CACHE_PREFIX)]
        return {"stats": dict(zip(stats[::2], stats[1::2])), "names": names}
    name = data["name"]
    if (path == "/api/set" or data.get("kind") == "keys") and name.startswith(CACHE_PREFIX):
        raise BrokerError("The __sun: prefix is reserved for internal cache keys.")
    if path == "/api/inspect":
        if data["kind"] == "queues":
            return {"depth": command("QLEN", name)}
        return {"value": command("GET", name), "ttl": command("PTTL", name)}
    if path == "/api/set":
        options = ["TTL", data["ttl"]] if data["ttl"] else []
        return {"result": command("SET", name, data["value"], *options)}
    options = ["DELAY", data["delay"]] if data["delay"] else []
    return {"id": command("QPUSH", name, data["payload"], *options)}


class DashboardServer(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer normally does a blocking reverse lookup before listen().
        # Studio only binds a numeric loopback address and never needs its FQDN.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address


class Dashboard(BaseHTTPRequestHandler):
    timeout = 10

    def reply(self, status, data, mime="application/json"):
        if mime == "application/json":
            data = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(data)

    def allowed(self):
        port = self.server.server_port
        suffix = f":{port}" if port != 80 else ""
        host = self.headers.get("Host")
        return (host in ("localhost" + suffix, "127.0.0.1" + suffix)
                and self.headers.get_all("Host") == [host]
                and self.headers.get("Sec-Fetch-Site", "same-origin") in ("none", "same-origin"))

    def do_GET(self):
        if not self.allowed():
            return self.reply(403, {"error": "Local access only."})
        if self.path not in ASSETS:
            return self.reply(404, {"error": "Not found."})
        filename, mime = ASSETS[self.path]
        self.reply(200, (ROOT / filename).read_bytes(), mime)

    def do_POST(self):
        if not self.allowed() or self.headers.get_all("Origin") != ["http://" + self.headers["Host"]]:
            return self.reply(403, {"error": "Same-origin requests only."})
        if self.path not in FIELDS:
            return self.reply(404, {"error": "Not found."})
        if (self.headers.get_content_type() != "application/json"
                or len(self.headers.get_all("Content-Type", [])) != 1):
            return self.reply(415, {"error": "Expected application/json."})
        size = self.headers.get("Content-Length", "")
        if ("Transfer-Encoding" in self.headers or self.headers.get_all("Content-Length") != [size]
                or not re.fullmatch("[0-9]{1,9}", size)):
            return self.reply(400, {"error": "Invalid content length."})
        if int(size) > MAX_BODY:
            return self.reply(413, {"error": "JSON request exceeds 1 MiB."})
        try:
            data = validate(self.path, self.rfile.read(int(size)))
        except ValueError as exc:
            return self.reply(400, {"error": str(exc)})
        try:
            with closing(Broker(port=self.server.broker_port, timeout=5)) as client:
                result = execute(client, self.path, data)
        except BrokerError as exc:
            return self.reply(400, {"error": str(exc)})
        except OSError:
            return self.reply(503, {"error": "No broker reply. Check the process and port before retrying."})
        except (ValueError, TypeError, OverflowError, RecursionError):
            if self.path == "/api/metrics":
                return self.reply(502, {"error": "Unexpected METRICS response from the broker."})
            return self.reply(502, {"error": "Unexpected broker response. Only UTF-8 text is supported."})
        self.reply(200, {**result, "port": self.server.broker_port})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--broker-port", type=int, default=6380)
    args = parser.parse_args()
    if not all(1 <= port <= 65535 for port in (args.port, args.broker_port)):
        parser.error("Ports must be in the range 1–65535.")
    with DashboardServer(("127.0.0.1", args.port), Dashboard) as server:
        server.broker_port = args.broker_port
        print(f"Dashboard: http://127.0.0.1:{args.port} -> broker 127.0.0.1:{args.broker_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
