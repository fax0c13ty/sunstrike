import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def frame(*args):
    return b"*%d\r\n" % len(args) + b"".join(
        b"$%d\r\n" % len(arg) + arg + b"\r\n" for arg in args
    )


class Integration(unittest.TestCase):
    @contextmanager
    def isolated(self, *options):
        original = self.port
        with subprocess.Popen([SERVER, "--port", "0", *options], stdout=subprocess.PIPE,
                              text=True) as server:
            try:
                ready = server.stdout.readline().strip()
                self.assertTrue(ready.startswith("READY 127.0.0.1:"), ready)
                self.port = int(ready.split(":")[1])
                yield server
            finally:
                self.port = original
                if server.poll() is None:
                    server.terminate()
                    self.assertEqual(server.wait(3), 0)

    @classmethod
    def setUpClass(cls):
        server = subprocess.Popen([SERVER, "--port", "0"], stdout=subprocess.PIPE, text=True)
        cls.addClassCleanup(server.stdout.close)
        cls.addClassCleanup(server.wait, 3)
        cls.addClassCleanup(server.terminate)
        ready = server.stdout.readline().strip()
        if not ready.startswith("READY 127.0.0.1:"):
            raise RuntimeError(ready)
        cls.port = int(ready.split(":")[1])

    def cli(self, *args, stdin="", status=0):
        result = subprocess.run([CLI, "--port", str(self.port), *args], input=stdin,
                                capture_output=True, text=True, timeout=3)
        self.assertEqual(result.returncode, status, result.stderr)
        return result.stdout.splitlines()

    def connect(self):
        return socket.create_connection(("127.0.0.1", self.port), timeout=3)

    def test_cli(self):
        self.assertEqual(self.cli(stdin='set a "hello world"\nget a\nset a ""\nget a\nexit\n'),
                         ["OK", "hello world", "OK", ""])
        self.cli("SET", "a", "bad", "TTL", "0s", status=1)
        self.assertEqual(self.cli("GET", "a"), [""])
        self.assertEqual(self.cli("DEL", "a"), ["1"])

    def test_expiry(self):
        self.assertEqual(self.cli("SET", "k", "v", "NX", "EX", "60"), ["OK"])
        self.assertEqual(self.cli("SET", "k", "other", "NX"), ["(nil)"])
        self.assertEqual(self.cli("GET", "k"), ["v"])
        self.cli("SET", "k", "temp", "TTL", "20ms")
        time.sleep(0.04)
        self.assertEqual(self.cli("PTTL", "k"), ["-2"])

    def test_redelivery(self):
        self.cli("QPUSH", "tasks", "render image")
        old, payload = self.cli("QTAKE", "tasks", "LEASE", "30ms")
        time.sleep(0.06)
        new, retry = self.cli("QTAKE", "tasks")
        self.assertNotEqual(old, new)
        self.assertEqual(payload, "render image")
        self.assertEqual(payload, retry)
        self.assertEqual(self.cli("QACK", "tasks", old), ["0"])
        self.assertEqual(self.cli("QACK", "tasks", new), ["1"])
        self.assertEqual(self.cli("QLEN", "tasks"), ["0"])

    def test_pipeline(self):
        data = b"\0\r\n\xff" * 60000
        req = frame(b"SET", b"bin", data)
        with self.connect() as sock, sock.makefile("rb") as stream:
            sock.sendall(req[:10])
            self.assertEqual(self.cli("PING"), ["PONG"])
            sock.sendall(req[10:] + frame(b"GET", b"bin") + frame(b"PING") * 90)
            expected = b"+OK\r\n$240000\r\n" + data + b"\r\n" + b"+PONG\r\n" * 90
            self.assertTrue(stream.read(len(expected)) == expected)

    def test_malformed(self):
        for request in (b"*1\r\n$1048576\r\n", b"*1\r\n$4\r\nPINGxx"):
            with self.connect() as sock:
                sock.sendall(request)
                self.assertTrue(sock.recv(128).startswith(b"-ERR"))
        self.assertEqual(self.cli("PING"), ["PONG"])

    def test_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.isolated("--data-dir", directory) as server:
                self.cli("SET", "name", "sunstrike")
                self.cli("SAVE")
                self.cli("QPUSH", "jobs", "recover")
                receipt, _ = self.cli("QTAKE", "jobs")
                self.cli("QPUSH", "scheduled", "due", "DELAY", "50ms")
                self.cli("SET", "expire", "soon", "TTL", "50ms")
                server.kill()
                server.wait(3)
            time.sleep(0.08)
            with self.isolated("--data-dir", directory):
                self.assertEqual(self.cli("GET", "name"), ["sunstrike"])
                self.assertEqual(self.cli("GET", "expire"), ["(nil)"])
                self.assertEqual(self.cli("QTAKE", "scheduled")[1:], ["due"])
                new, data = self.cli("QTAKE", "jobs")
                self.assertEqual(data, "recover")
                self.assertNotEqual(new, receipt)
                self.assertEqual(self.cli("QACK", "jobs", receipt), ["0"])
                self.assertEqual(self.cli("QACK", "jobs", new), ["1"])
            with self.isolated("--data-dir", directory):
                self.assertEqual(self.cli("QLEN", "jobs"), ["0"])

    def test_restart_without_save(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.isolated("--data-dir", directory) as server:
                self.assertEqual(self.cli("SET", "live", "value", "TTL", "1h"), ["OK"])
                self.cli("QPUSH", "jobs", "later", "DELAY", "1h")
                for payload in ("done", "retry", "first", "second"):
                    self.cli("QPUSH", "jobs", payload)
                done, _ = self.cli("QTAKE", "jobs", "LEASE", "1h")
                stale, _ = self.cli("QTAKE", "jobs", "LEASE", "1h")
                # No later write or graceful checkpoint can mask a lost ACK.
                self.assertEqual(self.cli("QACK", "jobs", done), ["1"])
                server.kill()
                server.wait(3)

            with self.isolated("--data-dir", directory):
                self.assertEqual(self.cli("GET", "live"), ["value"])
                self.assertGreater(int(self.cli("PTTL", "live")[0]), 0)
                self.assertEqual(self.cli("QLEN", "jobs"), ["4"])
                for expected in ("first", "second", "retry"):
                    receipt, payload = self.cli("QTAKE", "jobs", "LEASE", "1h")
                    self.assertEqual(payload, expected)
                    self.assertEqual(self.cli("QACK", "jobs", stale), ["0"])
                    self.assertEqual(self.cli("QACK", "jobs", receipt), ["1"])
                self.assertEqual(self.cli("QLEN", "jobs"), ["1"])
                self.assertEqual(self.cli("QTAKE", "jobs"), ["(nil)"])

    def test_operation_recovery(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.isolated("--data-dir", directory) as server:
                self.cli("SET", "counter", "20", "TTL", "1h")
                self.cli("SET", "lock", "key")
                original = self.cli("QPUSH", "tasks", "broken", "DEDUP", "invoice")
                old, _ = self.cli("QTAKE", "tasks")
                self.cli("SAVE")
                self.assertEqual(self.cli("INCR", "counter"), ["21"])
                self.assertEqual(self.cli("SETIF", "lock", "key", "cached", "v", "TTL", "1h"), ["1"])
                self.assertEqual(self.cli("QRENEW", "tasks", old, "1h"), ["1"])
                self.assertEqual(self.cli("QFAIL", "tasks", old, "1", "1ms", "dead"), ["1"])
                time.sleep(0.01)
                self.cli("QPUSH", "tasks", "ok")
                server.kill()
                server.wait(3)
            with self.isolated("--data-dir", directory) as server:
                self.assertEqual(self.cli("GET", "counter"), ["21"])
                self.assertGreater(int(self.cli("PTTL", "counter")[0]), 0)
                self.assertEqual(self.cli("GET", "cached"), ["v"])
                self.assertEqual(self.cli("EXISTS", "lock"), ["0"])
                receipt, data = self.cli("QTAKE", "tasks")
                self.assertEqual(data, "broken")
                self.assertEqual(self.cli("QID", "tasks", receipt), original)
                self.assertEqual(self.cli("QPUSH", "tasks", "duplicate", "DEDUP", "invoice"), original)
                self.assertEqual(self.cli("QRENEW", "tasks", old, "1h"), ["0"])
                self.assertEqual(self.cli("QFAIL", "tasks", receipt, "1", "1ms", "dead"), ["2"])
                self.assertEqual(self.cli("QFAIL", "tasks", receipt, "1", "1ms", "dead"), ["0"])
                server.kill()
                server.wait(3)
            with self.isolated("--data-dir", directory):
                self.assertEqual(self.cli("QLEN", "tasks"), ["1"])
                self.assertEqual(self.cli("QTAKE", "tasks")[1], "ok")
                self.assertEqual(self.cli("QTAKE", "dead")[1], "broken")
                self.assertNotEqual(self.cli("QPUSH", "tasks", "new", "DEDUP", "invoice"), original)

    def test_configured_clients(self):
        with self.isolated("--max-clients", "160"):
            sockets = []
            try:
                for _ in range(140):
                    sock = self.connect()
                    sockets.append(sock)
                    sock.sendall(frame(b"PING"))
                    with sock.makefile("rb") as stream:
                        self.assertEqual(stream.readline(), b"+PONG\r\n")
            finally:
                for sock in sockets:
                    sock.close()

    def test_namespaces(self):
        with self.isolated():
            commands = ("USE a\nSET k v\nQPUSH q task\nUSE b\nGET k\nQLEN q\n"
                        "USE a\nKEYS\nQUEUES\nUSE /\nGET a/k\n")
            self.assertEqual(self.cli(stdin=commands),
                             ["OK", "OK", "1", "OK", "(nil)", "0", "OK", "k", "q", "OK", "v"])

    def test_capacity(self):
        with self.isolated("--max-bytes", "80"):
            self.cli("SET", "a", "1")
            self.cli("SET", "b", "2")
            self.cli("GET", "a")
            self.cli("QPUSH", "q", "x")
            self.assertEqual(self.cli("GET", "b"), ["(nil)"])
            self.cli("SET", "large", "x" * 60, status=1)
            self.assertEqual(self.cli("GET", "a"), ["1"])
            self.assertEqual(self.cli("QLEN", "q"), ["1"])

    @unittest.skipIf(sys.version_info < (3, 10), "Python SDK needs 3.10+")
    def test_python_sdk(self):
        subprocess.run([sys.executable, ROOT / "sdk/python/smoke.py", str(self.port)],
                       check=True, timeout=8)


if __name__ == "__main__":
    _, SERVER, CLI = sys.argv
    unittest.main(argv=sys.argv[:1])
