"""Local stack registry and controls. Only the owning supervisor manages its children."""

import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


def _registry():
    project = os.path.normcase(str(Path.cwd().resolve()))
    return Path.home() / ".sunstrike" / "run", hashlib.sha256(os.fsencode(project)).hexdigest()


def _publish(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    # Windows may not allow replacement while another CLI is reading status.
    for attempt in range(6):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 5:
                raise
            time.sleep(0.02)


def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def _lock(fd: int) -> bool:
    # Only byte zero is locked on Windows. A second byte requests shutdown.
    try:
        if sys.platform == "win32":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise


class Registration:
    def __init__(self, args, endpoints):
        port = endpoints["App"]
        directory, key = _registry()
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.fd, name = tempfile.mkstemp(prefix=f"{key}-{port}-", suffix=".run", dir=directory)
        self.path = Path(name)
        self.metadata = self.path.with_suffix(".json")
        self.restart = self.path.with_suffix(".restart")
        self.log = self.path.with_suffix(".log")
        self.mutex = threading.Lock()
        self.readers = {}
        self.log_failed = False
        self.info = dict(project=str(Path.cwd()), pid=os.getpid(), mode=args.mode,
                         detached=args.detach, started=time.time(), ports=endpoints,
                         generation=0, timeout=args.startup_timeout, state="starting", services={})
        try:
            os.write(self.fd, b".")
            if not _lock(self.fd):
                raise RuntimeError("Could not register the stack")
            self.log.touch(mode=0o600, exist_ok=False)
            _publish(self.metadata, self.info)
        except BaseException:
            os.close(self.fd)
            self.path.unlink(missing_ok=True)
            raise

    def requested(self):
        return os.fstat(self.fd).st_size > 1

    def update(self, state, children, offline=(), **changes):
        services = {name: None if name in offline or child.returncode is not None else child.pid
                    for name, child in children.items()}
        info = dict(self.info, state=state, services=services, **changes)
        if info != self.info:
            try:
                _publish(self.metadata, info)
            except OSError as exc:
                # Losing the status file must not kill a live broker or skip cleanup.
                print(f"Cannot update stack status: {exc}", file=sys.stderr)
            self.info = info

    def record(self, data):
        # Keep a bounded live log, including for foreground stacks.
        with self.mutex:
            try:
                with self.log.open("r+b") as out:
                    if out.seek(0, os.SEEK_END) + len(data) > 2 * 1024 * 1024:
                        out.seek(0)
                        out.truncate()
                    out.write(data)
            except OSError as exc:
                if not self.log_failed:
                    self.log_failed = True
                    print(f"Cannot write stack log: {exc}", file=sys.stderr)

    def capture(self, name, stream):
        def drain():
            with stream:
                while chunk := stream.read1(65536):
                    self.record(chunk)
                    if not self.info["detached"]:
                        try:
                            sys.stderr.buffer.write(chunk)
                            sys.stderr.buffer.flush()
                        except OSError:
                            pass

        thread = threading.Thread(target=drain, daemon=True)
        self.readers[name] = thread
        thread.start()

    def finish(self, name):
        thread = self.readers.pop(name, None)
        if thread:
            thread.join(timeout=1)

    def close(self, success):
        os.close(self.fd)
        for path in (self.metadata, self.log, self.restart, self.metadata.with_suffix(".tmp")):
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                print(f"Cannot clean up {path}: {exc}", file=sys.stderr)
        if success:
            self.path.unlink(missing_ok=True)


def _active(path, request=False):
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return False
        with path.open("r+b", buffering=0) as control:
            if _lock(control.fileno()):
                return False  # A crashed supervisor left an unlocked registration.
            if request:
                control.seek(1)
                control.write(b"!")
            return True
    except FileNotFoundError:
        return False


def _matches(port, *, everywhere=False):
    directory, key = _registry()
    for path in sorted(directory.glob("*.run" if everywhere else f"{key}-*.run")):
        if path.name.count("-") < 2:
            continue
        number = path.name.split("-", 2)[1]
        if number.isdecimal() and (port is None or number == str(port)) and _active(path):
            yield number, path


def _select(mode, port):
    matches = list(_matches(port))
    if not matches:
        if port is not None:
            raise RuntimeError(f"No managed stack on app port {port} in this directory")
        if mode == "stop":
            return None
        raise RuntimeError("No managed Sunstrike stack running in this directory.")
    if len(matches) > 1:
        ports = ", ".join(sorted(number for number, _ in matches))
        raise RuntimeError(f"Multiple stacks running. Use sunstrike {mode} --port PORT (app ports: {ports})")
    return matches[0]


def _stop(number, path):
    if not _active(path, request=True):
        raise RuntimeError("The stack exited before receiving the stop request")
    print(f"Stopping Sunstrike on app port {number}...", flush=True)
    deadline = time.monotonic() + 45
    while path.exists():
        if time.monotonic() >= deadline:
            raise RuntimeError("Shutdown not confirmed. Check the supervisor terminal.")
        time.sleep(0.1)
    print("Sunstrike stopped.")


def _show(info):
    print(f"{info['mode']} {info['state']}  PID {info['pid']}  uptime {info['uptime']}s  "
          f"{info['project']}")
    services = {"App": "uvicorn", "Dashboard": "dashboard", "Frontend": "vite", "Broker": "broker"}
    for name, port in info["ports"].items():
        pid = info["services"].get(services[name])
        status = f"PID {pid}" if pid else "pending" if info["state"] == "starting" else "offline"
        scheme = "" if name == "Broker" else "http://"
        print(f"  {name:<10} {scheme}127.0.0.1:{port:<6}  {status}")


def _status(path):
    info = _read(path.with_suffix(".json"))
    if info:
        info["uptime"] = max(0, int(time.time() - info["started"]))
    return info


def _restart(path, info):
    if info["state"] not in ("running", "degraded"):
        raise RuntimeError("Stack is not ready for a restart")
    try:
        path.with_suffix(".restart").touch(exist_ok=False)
    except FileExistsError:
        raise RuntimeError("A restart is already pending") from None
    deadline = time.monotonic() + 45 + info["timeout"]
    while time.monotonic() < deadline:
        current = _status(path)
        if not current or not _active(path):
            raise RuntimeError("Supervisor exited during restart")
        if current["generation"] > info["generation"]:
            if current.get("error"):
                raise RuntimeError(current["error"])
            print("Sunstrike restarted.")
            _show(current)
            return
        time.sleep(0.1)
    raise RuntimeError("Restart not confirmed. Check sunstrike status and sunstrike logs.")


def _logs(path, args):
    log = path.with_suffix(".log")
    offset = 0
    first = True
    while True:
        try:
            with log.open("rb") as stream:
                if stream.seek(0, os.SEEK_END) < offset:
                    offset = 0
                stream.seek(offset)
                chunk = stream.read()
                offset = stream.tell()
        except FileNotFoundError:
            return
        if first:
            chunk = b"".join(chunk.splitlines(keepends=True)[-args.lines:]) if args.lines else b""
            first = False
        if chunk:
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()
        if not args.follow or not _active(path):
            return
        time.sleep(0.2)


def run(args):
    if args.mode == "ps":
        stacks = [info for _, path in _matches(None, everywhere=True) if (info := _status(path))]
        if args.json:
            print(json.dumps(stacks))
        elif not stacks:
            print("No managed Sunstrike stacks running.")
        else:
            for info in stacks:
                _show(info)
        return
    selected = _select(args.mode, args.port)
    if not selected:
        print("No managed Sunstrike stack running in this directory.")
        return
    number, path = selected
    if args.mode == "stop":
        return _stop(number, path)
    info = _status(path)
    if not info:
        raise RuntimeError("Stack metadata unavailable; check the supervisor terminal")
    if args.mode == "status":
        if args.json:
            print(json.dumps(info))
        else:
            _show(info)
    elif args.mode == "restart":
        _restart(path, info)
    else:
        if args.lines < 0:
            raise ValueError("--lines must be nonnegative")
        _logs(path, args)


def detach(argv, timeout):
    # The launcher waits for actual readiness, not just a successful Popen.
    with tempfile.TemporaryDirectory(prefix="sunstrike-start-") as tmp:
        result = Path(tmp) / "startup.json"
        env = dict(os.environ, _SUNSTRIKE_STARTUP=str(result))
        child = subprocess.Popen(
            [sys.executable, "-m", "sunstrike.dev", *argv], env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=os.name != "nt",
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            if os.name == "nt" else 0)
        deadline = time.monotonic() + 2 * timeout + 50
        while True:
            info = _read(result)
            if info:
                if "error" in info:
                    child.wait(timeout=45)
                    raise RuntimeError(info["error"])
                print("Sunstrike started in the background.")
                _show(info)
                return
            if child.poll() is not None and not result.exists():
                raise RuntimeError("Background startup failed; try without --detach")
            if time.monotonic() >= deadline:
                raise RuntimeError("Background startup timed out; check sunstrike ps")
            time.sleep(0.1)
