"""Run a local Sunstrike broker, FastAPI, Studio and an optional frontend."""

import argparse
import asyncio
from dataclasses import dataclass
import errno
import importlib
import inspect
import os
from pathlib import Path
import re
import queue
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time

from . import AsyncBroker, Broker, _docs, _doctor, _ops, _stacks
from .ai_init import init_ai
from .discovery import discover_app, discover_frontend

if os.name == "nt":
    import psutil


HOST = "127.0.0.1"
STARTUP_TIMEOUT = 30
PACKAGE = Path(__file__).resolve().parent
EXE = ".exe" if os.name == "nt" else ""


def _checkout():
    for root in (*Path(__file__).resolve().parents, Path.cwd(), *Path.cwd().parents):
        if (root / "src/server.cpp").is_file() and (root / "sdk/python/sunstrike").is_dir():
            return root
    return None


def _is_broker(path):
    if not path.is_file() or not os.access(path, os.X_OK):
        return False
    # A virtualenv's console script often shadows the native executable.
    if Path(sys.argv[0]).exists() and path.samefile(sys.argv[0]):
        return False
    with path.open("rb") as stream:
        header = stream.read(4096)
    return not (header.startswith(b"#!") and
                (b"sunstrike.dev" in header or b"load_entry_point" in header))


def _binary(override, root):
    name = override or os.getenv("SUNSTRIKE_BINARY")
    if name and (os.path.dirname(name) or Path(name).is_file()):
        path = Path(name).absolute()
        if _is_broker(path):
            return path
        raise RuntimeError(f"{path} is not an executable Sunstrike broker")
    if not name:
        folders = [PACKAGE / "bin"]
        if root:
            folders.extend([root / "build", root / "build/Release"])
        for folder in folders:
            binary = folder / ("sunstrike" + EXE)
            if _is_broker(binary):
                return binary
    for directory in os.get_exec_path():
        path = Path(directory, name or "sunstrike").absolute()
        if _is_broker(path):
            return path
    raise RuntimeError(f"Cannot find broker {name or 'sunstrike'}; build it or set --binary PATH")


def _dashboard(root):
    override = os.getenv("SUNSTRIKE_DASHBOARD")
    if override:
        path = Path(override)
        if not path.is_file():
            raise RuntimeError(f"SUNSTRIKE_DASHBOARD not found: {path}")
        return path
    if (PACKAGE / "dashboard/server.py").is_file():
        return PACKAGE / "dashboard/server.py"
    if root and (root / "dashboard/server.py").is_file():
        return root / "dashboard/server.py"
    print("Dashboard unavailable; set SUNSTRIKE_DASHBOARD to server.py", file=sys.stderr)
    return None


class _Shutdown(Exception):
    pass


@dataclass
class _Recovery:
    attempts: int = 0
    retry_at: float | None = None
    deadline: float | None = None
    healthy_since: float = 0
    disabled: bool = False


class _Supervisor:
    def __init__(self):
        self.children = {}
        self.commands = {}
        self.stopping = False
        self.ready = False
        self.closed = set()
        self.registration = None
        self.startup = None

    def report(self, message, *, file=None):
        if self.registration:
            self.registration.record((message + "\n").encode("utf-8", errors="replace"))
        print(message, file=file, flush=True)

    def stop(self, signum, frame):
        # Do not interrupt Popen between spawning and recording a child.
        self.stopping = True

    def check(self):
        if self.stopping or (self.registration and self.registration.requested()):
            raise _Shutdown
        if self.ready:
            return  # supervise() handles exits independently after initial startup.
        for name, child in self.children.items():
            status = child.poll()
            if status is not None:
                raise RuntimeError(f"{name} exited unexpectedly (status {status})")

    def start(self, name, command, **kwargs):
        self.check()
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        # A supervisor control pipe may already have a blocking reader on Windows.
        # None of the managed services are interactive.
        capture = {}
        if self.registration:
            capture = {"stderr": subprocess.PIPE} if name == "broker" else {
                "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, **capture, **kwargs)
        self.closed.discard(name)
        self.children[name] = child
        self.commands[name] = (command, kwargs)
        if self.registration:
            self.registration.capture(name, child.stderr if name == "broker" else child.stdout)
        return child

    @staticmethod
    def _broker_lines(child):
        # Windows selectors cannot wait for a subprocess pipe.
        lines = queue.SimpleQueue()

        def read_ready():
            for line in child.stdout:
                lines.put(line)
                if line.startswith(b"READY "):
                    return
            lines.put(None)

        threading.Thread(target=read_ready, daemon=True).start()
        return lines

    def broker_port(self, child, timeout=10):
        deadline = time.monotonic() + timeout
        lines = self._broker_lines(child)
        while time.monotonic() < deadline:
            self.check()
            try:
                line = lines.get(timeout=0.1)
            except queue.Empty:
                continue
            if line is None:
                raise RuntimeError("broker closed stdout before READY")
            match = re.fullmatch(rb"READY 127\.0\.0\.1:(\d{1,5})", line.strip())
            if match and 1 <= int(match[1]) <= 65535:
                return int(match[1])
            print(line.decode(errors="replace"), flush=True)
        raise RuntimeError("timed out waiting for broker READY")

    def _schedule(self, name, state, status, limit, persistent):
        if name == "broker":
            storage = "persistence enabled" if persistent else "in-memory state lost"
            self.report(f"Broker offline; HTTP cache bypassed; {storage}.", file=sys.stderr)
        if state.attempts >= limit:
            message = f"{name} offline (status {status}); restart limit reached"
            if name == "uvicorn" or (not limit and name != "broker"):
                raise RuntimeError(message)
            self.report(message + ". Restart the stack to recover.", file=sys.stderr)
            state.disabled = True
            return
        delay = min(30, 2 ** min(state.attempts, 5))
        state.retry_at = time.monotonic() + delay
        self.report(f"{name} exited (status {status}); retry {state.attempts + 1}/"
                    f"{limit} in {delay}s", file=sys.stderr)

    @staticmethod
    def _listening(port):
        try:
            with socket.create_connection((HOST, port), timeout=0.1):
                return True
        except OSError:
            return False

    @staticmethod
    def _socket_node(path):
        if os.name != "nt":
            try:
                node = path.lstat()
            except FileNotFoundError:
                return None
            if stat.S_ISSOCK(node.st_mode):
                return node
        return None

    def restart(self, states, ports, timeout):
        registration = self.registration
        registration.update("restarting", self.children)
        self.report("Restarting application services; keeping the broker running.")
        error = None
        names = [name for name in self.children if name != "broker"]
        try:
            for name in reversed(names):
                self._close_child(name, self.children[name])
            for name in names:
                _http_port(ports[name], f"{name} port")
                command, kwargs = self.commands[name]
                self.start(name, command, **kwargs)
                states[name] = _Recovery()
            self.wait_http({name: ports[name] for name in names}, timeout, restarting=True)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            # A bad code edit must not take the broker and its in-memory data down.
            error = f"Restart failed: {exc}. Fix the app and retry sunstrike restart."
            self.report(error, file=sys.stderr)
            for name in names:
                self._close_child(name, self.children[name])
                states[name].disabled = True
        offline = {name for name, state in states.items() if state.disabled}
        registration.update("degraded" if offline else "running", self.children, offline,
                            generation=registration.info["generation"] + 1, error=error)
        registration.restart.unlink(missing_ok=True)

    def supervise(self, args, endpoints, port, path):
        """Restart only failed services, keeping the other listeners available."""
        ports = {"uvicorn": endpoints["App"], "dashboard": endpoints.get("Dashboard"),
                 "vite": endpoints.get("Frontend")}
        # Reuse the actual port chosen for --broker-port 0. Existing workers,
        # Studio and external clients cannot discover a new address.
        broker_command, _ = self.commands["broker"]
        broker_command[broker_command.index("--port") + 1] = str(port)
        node = self._socket_node(path)
        data = Path(args.data_dir) if args.data_dir else None
        original = data.stat() if data else None
        states = {name: _Recovery() for name in self.children}
        lines = None
        self.ready = True
        while True:
            self.check()
            if self.registration and self.registration.restart.exists():
                self.restart(states, ports, args.startup_timeout)
            for name, child in self.children.items():
                state = states[name]
                if state.disabled:
                    continue
                now = time.monotonic()
                status = child.poll()
                if status is None:
                    if state.deadline is None:
                        if state.attempts and now - state.healthy_since >= 60:
                            state.attempts = 0
                        continue
                    if name == "broker":
                        try:
                            line = lines.get_nowait()
                        except queue.Empty:
                            line = b""
                        ready = line is not None and line.strip() == f"READY {HOST}:{port}".encode()
                        if ready and os.name != "nt":
                            node = self._socket_node(path)
                            ready = node is not None
                    else:
                        ready = self._listening(ports[name])
                    if ready:
                        state.deadline = None
                        state.healthy_since = now
                        self.report(f"{name} recovered (pid {child.pid})")
                    elif now >= state.deadline:
                        self.report(f"{name} restart timed out", file=sys.stderr)
                        self._close_child(name, child)
                    continue

                if state.retry_at is None:
                    self._close_child(name, child)
                    state.deadline = None
                    self._schedule(name, state, status, args.restart_limit, args.data_dir)
                    continue
                if now < state.retry_at:
                    continue
                state.retry_at = None
                state.attempts += 1
                command, kwargs = self.commands[name]
                try:
                    if name == "broker":
                        # Never silently create an empty store after a mount disappears.
                        if data and (not os.path.samestat(original, data.stat())
                                     or not (data / "sunstrike.wal").is_file()):
                            raise RuntimeError("original data directory or journal unavailable")
                        # SIGKILL can leave our private socket node behind.
                        current = self._socket_node(path)
                        if node and current and os.path.samestat(node, current):
                            path.unlink()
                    else:
                        _http_port(ports[name], f"{name} port")
                    replacement = self.start(name, command, **kwargs)
                except (OSError, RuntimeError) as exc:
                    self.report(f"Cannot restart {name}: {exc}", file=sys.stderr)
                    continue
                state.deadline = time.monotonic() + args.startup_timeout
                if name == "broker":
                    lines = self._broker_lines(replacement)
            if self.registration:
                offline = {name for name, state in states.items()
                           if state.disabled or state.retry_at or state.deadline}
                self.registration.update("degraded" if offline else "running", self.children, offline)
            time.sleep(0.1)

    def wait_http(self, endpoints, timeout, *, restarting=False):
        pending = endpoints.copy()
        started = time.monotonic()
        next_report = 5
        errors = {}
        while pending:
            self.check()
            if restarting:
                for name in endpoints:
                    if self.children[name].poll() is not None:
                        raise RuntimeError(f"{name} exited during restart")
            for name, port in list(pending.items()):
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                        probe.settimeout(0.1)
                        probe.connect((HOST, port))
                    del pending[name]
                except OSError as exc:
                    errors[name] = str(exc)
            elapsed = time.monotonic() - started
            if pending and (elapsed >= timeout or elapsed >= next_report):
                self.check()
                details = "; ".join(f"{name} on {HOST}:{port}: {errors[name]}"
                                    for name, port in pending.items())
                if elapsed >= timeout:
                    raise RuntimeError(f"Startup timed out after {elapsed:.1f}s: {details}")
                self.report(f"Still waiting after {elapsed:.1f}s: {details}", file=sys.stderr)
                next_report += 10
            if pending:
                time.sleep(0.05)

    def close(self):
        # Stop app workers before the broker so lifespan shutdown can use it.
        # The group may still exist after a reload/worker supervisor exits.
        errors = []
        if self.registration:
            self.registration.update("stopping", self.children)
        for name, child in reversed(self.children.items()):
            try:
                self._close_child(name, child)
            except (OSError, subprocess.TimeoutExpired) as exc:
                errors.append(f"{name} (pid {child.pid}): {exc}")
        if self.registration:
            self.registration.close(not errors)
        if errors:
            raise RuntimeError("Shutdown failed: " + "; ".join(errors))

    def _close_child(self, name, child):
        if name in self.closed:
            return
        try:
            if name != "broker" or child.poll() is None:
                if os.name == "nt":
                    self._close_windows(child)
                else:
                    self._close_posix(child)
                child.wait(timeout=5)
            self.closed.add(name)
        finally:
            if self.registration:
                self.registration.finish(name)
            if name == "broker" and child.stdout and child.poll() is not None:
                child.stdout.close()

    @staticmethod
    def _close_windows(child):
        if child.poll() is not None:
            return
        try:
            group = psutil.Process(child.pid)
            members = [*group.children(recursive=True), group]
        except psutil.NoSuchProcess:
            return
        try:
            child.send_signal(signal.CTRL_BREAK_EVENT)
            _, members = psutil.wait_procs(members, timeout=5)
        except OSError:
            pass  # A service or CI runner may have no console.
        for process in members:
            try:
                process.kill()
            except psutil.NoSuchProcess:
                pass

    @staticmethod
    def _close_posix(child):
        try:
            os.killpg(child.pid, signal.SIGTERM)
            deadline = time.monotonic() + 5
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                return
            # Only probe for leftover workers after reaping the leader. Darwin
            # may return EPERM instead of ESRCH for a disappearing group.
            while time.monotonic() < deadline:
                try:
                    os.killpg(child.pid, 0)
                except PermissionError:
                    if sys.platform == "darwin":
                        return
                    raise
                time.sleep(0.05)
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _http_port(port, option):
    # Reject an occupied port before a readiness probe can hit another server.
    with socket.socket() as sock:
        reuse = socket.SO_EXCLUSIVEADDRUSE if os.name == "nt" else socket.SO_REUSEADDR
        sock.setsockopt(socket.SOL_SOCKET, reuse, 1)
        try:
            sock.bind((HOST, port))
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                raise RuntimeError(f"Port {port} is busy. Use {option} 0 to pick a free port.") from None
            raise
        return sock.getsockname()[1]


def _frontend(args):
    if args.frontend is None:
        return None
    path = args.frontend.expanduser().resolve()
    if not path.is_dir():
        if args.mode == "serve" and path.name == "dist":
            raise RuntimeError(f"No build at {path}. Run 'npm run build' in {path.parent} first.")
        raise RuntimeError(f"frontend directory not found: {path}")
    if args.mode == "dev":
        if not (path / "package.json").is_file():
            raise RuntimeError(f"expected package.json in {path}; point --frontend at the Vite project")
        if not shutil.which("node"):
            raise RuntimeError("Vite requires Node.js on PATH")
    else:
        if (path / "package.json").exists() or (path / "node_modules").exists():
            raise RuntimeError("refusing to serve a source tree; use the built dist directory")
        entry = path / "index.html"
        if not entry.is_file() or not entry.resolve().is_relative_to(path):
            raise RuntimeError(f"expected a built index.html in {path}; run your frontend build first")
    return path


def _run(args, supervisor, directory):
    root = _checkout()
    if args.app is None:
        args.app, args.app_dir = discover_app(args.mode, root)
        if args.frontend is None and not args.no_frontend:
            args.frontend = discover_frontend(args.mode, demo=(
                args.app == "examples.api:app" and root == Path.cwd()))
    if not all(args.app.partition(":")[::2]):
        raise RuntimeError("Expected module:app, for example main:app")
    if args.app_dir is not None and not args.app_dir.is_dir():
        raise RuntimeError(f"App directory not found: {args.app_dir}")
    if args.mode == "serve" and args.frontend is None:
        raise RuntimeError("No frontend build detected. Specify --frontend ./frontend/dist")
    if args.frontend is None and (args.frontend_port is not None or args.api_prefix != "/api"):
        raise RuntimeError("--frontend-port and --api-prefix require a frontend")
    frontend = _frontend(args)
    print(f"FastAPI: {args.app}" + (f" in {args.app_dir}" if args.app_dir else ""), flush=True)
    if frontend:
        print(f"{'Vite' if args.mode == 'dev' else 'SPA'}: {frontend} (API: {args.api_prefix})", flush=True)
    dashboard = None if args.no_dashboard else _dashboard(root)
    endpoints = {"App": _http_port(args.port, "--port")}
    if dashboard:
        endpoints["Dashboard"] = _http_port(args.dashboard_port, "--dashboard-port")
    if frontend and args.mode == "dev":
        port = args.frontend_port if args.frontend_port is not None else 5173
        endpoints["Frontend"] = _http_port(port, "--frontend-port")
    if len(set(endpoints.values())) != len(endpoints) or args.broker_port in endpoints.values():
        raise RuntimeError("app, broker, dashboard and frontend need distinct ports")
    if args.broker_port:
        _http_port(args.broker_port, "--broker-port")
    try:
        supervisor.registration = _stacks.Registration(args, endpoints)
    except (OSError, RuntimeError) as exc:
        if args.detach:
            raise
        print(f"Sunstrike stack controls unavailable: {exc}. Use Ctrl+C instead.", file=sys.stderr)
    path = Path(directory) / "broker.sock"
    command = [_binary(args.binary, root), "--port", str(args.broker_port)]
    if os.name != "nt":
        command.extend(["--socket", path])
    if args.data_dir:
        command.extend(["--data-dir", args.data_dir])
    if args.max_bytes is not None:
        command.extend(["--max-bytes", str(args.max_bytes)])
    if args.max_clients is not None:
        command.extend(["--max-clients", str(args.max_clients)])
    broker = supervisor.start("broker", command, stdout=subprocess.PIPE)
    port = supervisor.broker_port(broker, args.startup_timeout)
    env = dict(os.environ, SUNSTRIKE_PORT=str(port), PYTHONUNBUFFERED="1")
    if os.name == "nt":
        env.pop("SUNSTRIKE_SOCKET", None)
        supervisor.report(f"Broker: {HOST}:{port}")
    else:
        if not path.is_socket():
            raise RuntimeError(f"broker did not create socket {path}")
        env["SUNSTRIKE_SOCKET"] = str(path)
        supervisor.report(f"Broker: {HOST}:{port} (Unix socket: {path})")
    target = args.app
    if args.mode == "serve":
        env.update(SUNSTRIKE_ASGI_APP=args.app, SUNSTRIKE_DIST=str(frontend),
                   SUNSTRIKE_API_PREFIX=args.api_prefix)
        target = "sunstrike._serve:create_app"
    uvicorn = [sys.executable, "-m", "uvicorn", target, "--host", HOST,
               "--port", str(endpoints["App"]), "--workers", str(args.workers)]
    if args.mode == "serve":
        uvicorn.append("--factory")
    # Resolve the bundled demo without changing how users' own apps are imported.
    if args.app_dir is not None:
        uvicorn.extend(["--app-dir", str(args.app_dir.resolve())])
    elif args.app == "examples.api:app" and not Path("examples/api.py").is_file() and root:
        uvicorn.extend(["--app-dir", str(root)])
    if args.reload:
        uvicorn.append("--reload")
    if dashboard:
        dashboard_env = os.environ.copy()
        dashboard_env.pop("SUNSTRIKE_SOCKET", None)
        supervisor.start("dashboard", [sys.executable, dashboard, "--port",
                         str(endpoints["Dashboard"]), "--broker-port", str(port)], env=dashboard_env)
    supervisor.start("uvicorn", uvicorn, env=env)
    if "Frontend" in endpoints:
        supervisor.start("vite", ["node", Path(__file__).with_name("vite.mjs"),
                         str(endpoints["Frontend"]), str(endpoints["App"]), args.api_prefix],
                         cwd=frontend)
    supervisor.wait_http(endpoints, args.startup_timeout)
    supervisor.check()
    if supervisor.registration:
        supervisor.registration.update("running", supervisor.children, ports={**endpoints, "Broker": port})
    for name, number in endpoints.items():
        supervisor.report(f"{name}: http://{HOST}:{number}")
    if supervisor.startup:
        _stacks._publish(supervisor.startup, dict(supervisor.registration.info, uptime=0))
        supervisor.startup = None
    supervisor.supervise(args, endpoints, port, path)


def client():
    """Forward argv to the native client installed in the platform wheel."""
    binary = PACKAGE / "bin" / ("sunstrike-cli" + EXE)
    if os.name == "nt":
        return subprocess.call([binary, *sys.argv[1:]])
    os.execv(binary, [str(binary), *sys.argv[1:]])


def _run_worker(args):
    module, _, name = args.handler.partition(":")
    if not module or not name.isidentifier():
        raise ValueError("expected module:handler")
    sys.path.insert(0, str(Path.cwd()))
    try:
        handler = getattr(importlib.import_module(module), name)
        if not inspect.isfunction(handler):
            raise ValueError("expected a Python function")
        options = dict(once=args.once, retries=args.retries, retry_delay=args.retry_delay,
                       lease=args.lease, dead_letter=args.dead_letter)
        if inspect.iscoroutinefunction(handler):
            async def consume():
                async with AsyncBroker(port=args.broker_port, namespace=args.namespace) as client:
                    await client.worker(args.queue, handler, **options)

            asyncio.run(consume())
        else:
            with Broker(port=args.broker_port, namespace=args.namespace, timeout=5) as client:
                client.task(args.queue)(handler)
                client.worker(args.queue, **options)
    finally:
        sys.path.pop(0)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="sunstrike", description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    _docs.add_parser(modes)
    _doctor.add_parser(modes)
    _ops.add_parser(modes)
    worker = modes.add_parser("worker", help="run a JSON queue consumer in this process")
    worker.add_argument("handler", metavar="module:handler")
    worker.add_argument("queue")
    worker.add_argument("--broker-port", type=_doctor._port, default=os.getenv("SUNSTRIKE_PORT") or 6380)
    worker.add_argument("--namespace", default="")
    worker.add_argument("--lease", default="30s")
    worker.add_argument("--retries", type=int)
    worker.add_argument("--retry-delay", default="1s")
    worker.add_argument("--dead-letter")
    worker.add_argument("--once", action="store_true")
    controls = {}
    for name, help_text in (
        ("stop", "stop a local dev or serve stack"),
        ("restart", "restart app services without stopping the broker"),
        ("status", "show stack processes, ports and uptime"),
        ("ps", "list this user's local stacks"),
        ("logs", "read the live stack log"),
    ):
        control = controls[name] = modes.add_parser(name, help=help_text)
        if name != "ps":
            control.add_argument("--port", type=_doctor._port, help="select a stack by its FastAPI port")
        if name in ("status", "ps"):
            control.add_argument("--json", action="store_true", help="print machine-readable status")
    controls["logs"].add_argument("-f", "--follow", action="store_true", help="follow new output")
    controls["logs"].add_argument("-n", "--lines", type=int, default=100, help="initial lines (default: 100)")
    init = modes.add_parser("init", help="prepare project instructions for coding agents")
    init.add_argument("--ai", action="store_true", required=True, help="add local Sunstrike guidance")
    init.add_argument("--dry-run", action="store_true", help="preview changes without writing files")
    dev = modes.add_parser("dev", help="run FastAPI, optionally with Vite and HMR")
    serve = modes.add_parser("serve", help="serve a built SPA through FastAPI without Node")
    for command in (dev, serve):
        command.add_argument("-d", "--detach", action="store_true", help="start in the background")
        command.add_argument("app", nargs="?", metavar="module:app", help="auto-detect if omitted")
        command.add_argument("--app-dir", type=Path, help="Python import root for an explicit app")
        command.add_argument("--binary", metavar="PATH")
        command.add_argument("--port", type=int, default=8000)
        command.add_argument("--broker-port", type=int, default=6380)
        command.add_argument("--dashboard-port", type=int, default=8080)
        command.add_argument("--workers", type=int, default=1)
        command.add_argument("--restart-limit", type=int, default=5, metavar="N",
                             help="restarts per service after startup (default: 5, 0 disables)")
        command.add_argument("--startup-timeout", type=int, default=STARTUP_TIMEOUT, metavar="SECONDS",
                             help="timeout for broker and HTTP startup phases (default: %(default)s)")
        command.add_argument("--no-dashboard", action="store_true")
        command.add_argument("--data-dir")
        command.add_argument("--max-bytes", type=int)
        command.add_argument("--max-clients", type=int, help="broker connection limit (default: 128)")
        command.add_argument("--api-prefix", default="/api", help="backend path prefix (default: /api)")
    frontend = dev.add_mutually_exclusive_group()
    frontend.add_argument("--frontend", type=Path, metavar="DIR", help="Vite project directory")
    frontend.add_argument("--no-frontend", action="store_true", help="skip Vite auto-discovery")
    dev.add_argument("--frontend-port", type=int, help="Vite port (default: 5173)")
    dev.add_argument("--reload", action="store_true")
    serve.add_argument("--frontend", type=Path, metavar="DIST",
                       help="public build output containing index.html")
    serve.set_defaults(reload=False, frontend_port=None, no_frontend=False)
    args = parser.parse_args(argv)
    if args.mode == "worker":
        try:
            _run_worker(args)
        except KeyboardInterrupt:
            return 130
        except Exception as exc:
            print(f"sunstrike worker: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.mode in controls:
        try:
            _stacks.run(args)
        except KeyboardInterrupt:
            return 130
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"sunstrike {args.mode}: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.mode in {"db", "backup", "deploy", "rollback", "releases"}:
        return _ops.run(args)
    if args.mode == "doctor":
        return _doctor.run(args)
    if args.mode in {"docs", "init"}:
        try:
            if args.mode == "docs":
                _docs.show(args)
            else:
                init_ai(Path.cwd(), dry_run=args.dry_run)
        except (OSError, RuntimeError, UnicodeError) as exc:
            parser.error(str(exc))
        return 0
    command = dev if args.mode == "dev" else serve
    if args.app_dir is not None and not args.app:
        command.error("--app-dir requires an explicit module:app")
    if not re.fullmatch(r"(?:/[A-Za-z0-9_~-][A-Za-z0-9_.~-]*)+/?", args.api_prefix):
        command.error("--api-prefix must be a path such as /api or /api/v1")
    args.api_prefix = args.api_prefix.rstrip("/")
    if not all(0 <= p <= 65535 for p in (args.port, args.broker_port, args.dashboard_port,
                                         args.frontend_port or 0)):
        command.error("ports must be in the range 0–65535")
    if args.workers < 1 or (args.reload and args.workers != 1):
        command.error("--workers must be positive and must be 1 with --reload")
    if args.startup_timeout < 1:
        command.error("--startup-timeout must be positive")
    if args.restart_limit < 0:
        command.error("--restart-limit must be nonnegative")
    if args.max_bytes is not None and args.max_bytes < 0:
        command.error("--max-bytes must be nonnegative")
    if args.max_clients is not None and not 1 <= args.max_clients <= 65535:
        command.error("--max-clients must be between 1 and 65535")

    supervisor = _Supervisor()
    startup = os.environ.pop("_SUNSTRIKE_STARTUP", None) if args.detach else None
    if args.detach and not startup:
        try:
            _stacks.detach(sys.argv[1:] if argv is None else argv, args.startup_timeout)
        except KeyboardInterrupt:
            return 130
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            print(f"sunstrike {args.mode}: {exc}", file=sys.stderr)
            return 1
        return 0
    if startup:
        supervisor.startup = Path(startup)
    previous = {sig: signal.signal(sig, supervisor.stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        # Keep the path short even on macOS with a deep per-user TMPDIR.
        with tempfile.TemporaryDirectory(prefix="sunstrike-", dir=None if os.name == "nt" else "/tmp") as directory:
            try:
                _run(args, supervisor, directory)
            except (OSError, RuntimeError) as exc:
                if supervisor.startup:
                    detail = ""
                    if supervisor.registration:
                        with supervisor.registration.log.open("rb") as log:
                            log.seek(max(0, log.seek(0, os.SEEK_END) - 4096))
                            detail = log.read().decode(errors="replace")
                    _stacks._publish(supervisor.startup, {"error": f"{exc}\n{detail}".rstrip()})
                raise
            finally:
                supervisor.close()
    except _Shutdown:
        return 0
    except (OSError, RuntimeError) as exc:
        print(f"sunstrike {args.mode}: {exc}", file=sys.stderr)
        return 1
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


if __name__ == "__main__":
    sys.exit(main())
