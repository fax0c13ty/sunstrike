"""Run with python tests/releases.py. No broker or external proxy required."""

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk" / "python"))
from sunstrike import _releases as releases


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.paths.append(self.path)
        if self.path == "/slow":
            time.sleep(0.3)
            return
        self.send_response({"/ready": 204, "/redirect": 302}.get(self.path, 503))
        if self.path == "/redirect":
            self.send_header("Location", "/ready")
        self.end_headers()

    def log_message(self, *args):
        pass


# Record traffic before exiting, even when simulating a failed reload.
HOOK = """\
import sys
import time
from pathlib import Path
root = Path(__file__).parent
release, port = sys.argv[1:]
with (root / "calls").open("a") as calls:
    print(release, port, file=calls)
if (root / ("fail-" + release)).exists():
    sys.exit(7)
if (root / ("hang-" + release)).exists():
    time.sleep(30)
"""


def health_server(case):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Health)
    server.paths = []
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    case.addCleanup(server.server_close)
    case.addCleanup(thread.join)
    case.addCleanup(server.shutdown)
    return server


@unittest.skipIf(os.name == "nt", "test proxy hook needs a shebang")
class ReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "release-state.json"
        self.hook = self.root / "proxy hook"
        self.hook.write_text(f"#!{sys.executable}\n" + HOOK, encoding="utf-8")
        self.hook.chmod(0o700)
        self.blue = health_server(self)
        self.green = health_server(self)
        self.ports = {"blue": self.blue.server_port, "green": self.green.server_port}
        for name in self.ports:
            directory = self.root / "releases" / name
            directory.mkdir(parents=True)
            (directory / "release.json").write_text(
                '{"accepted_revisions":["old","live"]}', encoding="utf-8")

    def activate(self, name, revision="live", path="/ready"):
        return releases.activate(self.root, name, self.ports[name], path, self.hook, revision)

    def rollback(self, revision="live", path="/ready"):
        return releases.rollback(self.root, path, self.hook, revision)

    def assertCalls(self, *names):
        calls = self.root / "calls"
        lines = calls.read_text().splitlines() if calls.exists() else []
        self.assertEqual(lines, [f"{name} {self.ports[name]}" for name in names])

    def test_switch_and_code_only_rollback(self):
        self.assertEqual(releases.history(self.root), [])
        self.assertFalse(self.state.exists())
        self.assertEqual(self.activate("blue", "old"), "blue")
        self.assertIsNone(json.loads(self.state.read_text())["previous"])
        with self.assertRaisesRegex(RuntimeError, "No previous"):
            self.rollback()
        self.assertEqual(self.activate("green"), "green")
        self.assertEqual(self.rollback(), "blue")
        state = json.loads(self.state.read_text())
        self.assertEqual(state["current"], {"release": "blue", "port": self.ports["blue"]})
        self.assertEqual(state["previous"], {"release": "green", "port": self.ports["green"]})
        events = releases.history(self.root)
        self.assertEqual([(e["action"], e["release"], e["revision"]) for e in events],
                         [("activate", "blue", "old"), ("activate", "green", "live"),
                          ("rollback", "blue", "live")])
        self.assertEqual(self.rollback(), "green")
        self.assertCalls("blue", "green", "blue", "green")
        self.assertEqual(self.blue.paths, ["/ready", "/ready"])
        self.assertEqual(self.green.paths, ["/ready", "/ready"])

    def test_rollback_requires_explicit_compatibility_and_readiness(self):
        self.activate("blue", "old")
        self.activate("green")
        original = self.state.read_bytes()
        for revision in (None, "", "future"):
            with self.subTest(revision=revision), self.assertRaisesRegex(RuntimeError, "revision"):
                self.rollback(revision)
        with self.assertRaisesRegex(RuntimeError, "503"):
            self.rollback(path="/unready")
        self.assertEqual(self.blue.paths, ["/ready", "/unready"])
        self.assertEqual(self.state.read_bytes(), original)
        self.assertCalls("blue", "green")

    def test_missing_or_malformed_manifest(self):
        manifest = self.root / "releases" / "blue" / "release.json"
        with self.assertRaisesRegex(RuntimeError, "revision"):
            self.activate("blue", None)
        for data in ("{", "null", "{}", '{"accepted_revisions":"live"}',
                     '{"accepted_revisions":["live",1]}'):
            manifest.write_text(data)
            with self.subTest(data=data), self.assertRaisesRegex(RuntimeError, "release.json"):
                self.activate("blue")
        manifest.unlink()
        with self.assertRaisesRegex(RuntimeError, "release.json"):
            self.activate("blue")
        with self.assertRaisesRegex(RuntimeError, "revision"):
            self.activate("blue", None)
        self.assertCalls()

    def test_readiness_refuses_redirect_error_and_timeout(self):
        with patch.object(releases, "_HEALTH_TIMEOUT", 0.1):
            for path, error in [("/redirect", "302"), ("/error", "503"), ("/slow", "timed out")]:
                with self.subTest(path=path), self.assertRaisesRegex(RuntimeError, error):
                    self.activate("blue", path=path)
        self.assertEqual(self.blue.paths, ["/redirect", "/error", "/slow"])
        self.assertCalls()
        self.assertFalse(self.state.exists())

    def test_bad_arguments_and_same_port_do_not_probe_or_switch(self):
        for name in ("", "missing", ".", "..", "../blue", "/blue", "a\\b", "-option", "a;b"):
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                releases.activate(self.root, name, self.ports["blue"], "/ready", self.hook, "live")
        for port in (-1, 0, 65536, True, 3.5):
            with self.subTest(port=port), self.assertRaisesRegex(RuntimeError, "port"):
                releases.activate(self.root, "blue", port, "/ready", self.hook, "live")
        for path in ("", "http://host", "//host", "/a\r\nX: bad", "/a#fragment", "/\\host"):
            with self.subTest(path=path), self.assertRaisesRegex(RuntimeError, "path"):
                self.activate("blue", path=path)
        with self.assertRaisesRegex(RuntimeError, "executable"):
            releases.activate(self.root, "blue", self.ports["blue"], "/ready",
                              Path(f"{self.hook} --extra"), "live")
        self.hook.chmod(0o600)
        with self.assertRaisesRegex(RuntimeError, "executable"):
            self.activate("blue")
        self.hook.chmod(0o700)
        self.activate("blue")
        with self.assertRaisesRegex(RuntimeError, "different port"):
            releases.activate(self.root, "green", self.ports["blue"], "/ready", self.hook, "live")
        self.assertEqual(self.blue.paths, ["/ready"])
        self.assertCalls("blue")

    def test_symlinks_and_corrupt_state_fail_closed(self):
        directory = self.root / "releases" / "blue"
        for path in (directory / "release.json", directory, directory.parent, self.hook):
            original = path.rename(path.with_name("original"))
            path.symlink_to(original)
            with self.subTest(path=path), self.assertRaisesRegex(RuntimeError, "symlink"):
                self.activate("blue")
            path.unlink()
            original.rename(path)
        self.state.symlink_to(self.root / "missing")
        with self.assertRaisesRegex(RuntimeError, "symlink"):
            self.activate("blue")
        self.state.unlink()
        self.activate("blue")
        state = json.loads(self.state.read_text())
        state["current"]["release"] = "../other"
        for data in ("{", "null", "{}", json.dumps(state)):
            self.state.write_text(data)
            with self.subTest(data=data), self.assertRaises(RuntimeError):
                self.activate("green")
            self.assertEqual(self.state.read_text(), data)
        self.assertCalls("blue")

    def test_hook_failure_and_failed_recovery(self):
        (self.root / "fail-green").touch()
        with self.assertRaisesRegex(RuntimeError, "no previous target"):
            self.activate("green")
        self.assertFalse(self.state.exists())
        self.activate("blue")
        original = self.state.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "restored traffic to blue"):
            self.activate("green")
        (self.root / "fail-blue").touch()
        with self.assertRaisesRegex(RuntimeError, "restore failed.*manually"):
            self.activate("green")
        self.assertCalls("green", "blue", "green", "blue", "green", "blue")
        self.assertEqual(self.state.read_bytes(), original)

    def test_hook_timeout_restores_current(self):
        self.activate("blue")
        (self.root / "hang-green").touch()
        with patch.object(releases, "_HOOK_TIMEOUT", 1):
            with self.assertRaisesRegex(RuntimeError, "timed out.*restored traffic to blue"):
                self.activate("green")
        self.assertCalls("blue", "green", "blue")
        self.assertEqual(len(releases.history(self.root)), 1)

    def test_failed_atomic_replace_on_rollback_restores_current(self):
        self.activate("blue")
        self.activate("green")
        original = self.state.read_bytes()
        files = set(self.root.iterdir())
        with patch.object(releases.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(RuntimeError, "disk full.*restored traffic to green"):
                self.rollback()
        self.assertCalls("blue", "green", "blue", "green")
        self.assertEqual(self.state.read_bytes(), original)
        self.assertEqual(set(self.root.iterdir()), files)


if __name__ == "__main__":
    unittest.main()
