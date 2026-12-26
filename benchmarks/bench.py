"""Sequential loopback benchmark for Sunstrike."""

import argparse
import select
import socket
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from time import perf_counter_ns


SERVER = Path(__file__).resolve().parents[1] / "build" / "sunstrike"


@contextmanager
def broker(persistent):
    with tempfile.TemporaryDirectory() as folder:
        options = ["--data-dir", folder] if persistent else []
        with subprocess.Popen([SERVER, "--port", "0", *options], stdout=subprocess.PIPE) as server:
            try:
                if not select.select([server.stdout], [], [], 5)[0]:
                    raise RuntimeError("broker startup timed out")
                ready = server.stdout.readline().strip()
                prefix = b"READY 127.0.0.1:"
                if not ready.startswith(prefix):
                    raise RuntimeError(f"unexpected broker startup: {ready!r}")
                port = int(ready[len(prefix):])
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    yield sock
            finally:
                server.terminate()
                try:
                    server.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    server.kill()


def frame(*args):
    return b"*%d\r\n" % len(args) + b"".join(
        b"$%d\r\n%s\r\n" % (len(arg), arg) for arg in args
    )


def measure(name, operation, count, warmup):
    for _ in range(warmup):
        operation()
    samples = []
    start = perf_counter_ns()
    for _ in range(count):
        before = perf_counter_ns()
        operation()
        samples.append(perf_counter_ns() - before)
    elapsed = perf_counter_ns() - start
    samples.sort()
    # Nearest rank, converted from nanoseconds to microseconds.
    latencies = [samples[(p * count - 1) // 100] / 1000 for p in (50, 95, 99)]
    print(f"{name:<8} {count * 1e9 / elapsed:12.1f}", *(f"{v:10.2f}" for v in latencies))


def run(sock, stream, count, warmup):
    payload = b"x" * 64
    bulk = b"$%d\r\n%s\r\n" % (len(payload), payload)
    ping = frame(b"PING")
    put = frame(b"SET", b"key", payload)
    get = frame(b"GET", b"key")
    push = frame(b"QPUSH", b"jobs", payload)
    take = frame(b"QTAKE", b"jobs")

    def request(command, expected):
        sock.sendall(command)
        actual = stream.read(len(expected))
        if actual != expected:
            raise RuntimeError(f"expected {expected!r}, got {actual!r}")

    def positive_id():
        line = stream.readline(64)
        digits = line[1:-2]
        if not (line.startswith(b":") and line.endswith(b"\r\n")
                and digits.isdigit() and int(digits) > 0):
            raise RuntimeError(f"expected positive integer reply, got {line!r}")
        return digits

    def queue_cycle():
        sock.sendall(push)
        positive_id()
        request(take, b"*2\r\n")
        receipt = positive_id()
        if stream.read(len(bulk)) != bulk:
            raise RuntimeError("QTAKE payload mismatch")
        request(frame(b"QACK", b"jobs", receipt), b":1\r\n")

    print(f"iterations={count} warmup={warmup} payload={len(payload)} bytes")
    print(f"{'case':<8} {'ops/s':>12} {'p50 (us)':>10} {'p95 (us)':>10} {'p99 (us)':>10}")
    measure("PING", lambda: request(ping, b"+PONG\r\n"), count, warmup)
    measure("SET", lambda: request(put, b"+OK\r\n"), count, warmup)
    measure("GET", lambda: request(get, bulk), count, warmup)
    measure("QUEUE", queue_cycle, count, warmup)
    request(frame(b"QLEN", b"jobs"), b":0\r\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-n", "--iterations", type=int, default=10000,
                        help="measured operations per case (default: 10000)")
    parser.add_argument("--warmup", type=int, default=500,
                        help="untimed operations per case (default: 500)")
    parser.add_argument("--persistent", action="store_true", help="use a temporary data directory")
    parser.add_argument("--prefill-mib", type=int, default=0, help="resident KV payload before warmup")
    args = parser.parse_args()
    if args.iterations < 1 or args.warmup < 0:
        parser.error("iterations must be positive and warmup must be nonnegative")
    if args.prefill_mib < 0:
        parser.error("prefill must be nonnegative")
    with broker(args.persistent) as sock, sock.makefile("rb") as stream:
        print(f"persistent={args.persistent} prefill={args.prefill_mib} MiB")
        for i in range(2 * args.prefill_mib):
            sock.sendall(frame(b"SET", f"cache:{i}".encode(), b"x" * (512 * 1024)))
            if stream.readline() != b"+OK\r\n":
                raise RuntimeError("prefill failed")
        run(sock, stream, args.iterations, args.warmup)


if __name__ == "__main__":
    main()
