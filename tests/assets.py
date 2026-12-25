"""Run with python tests/assets.py (FastAPI, httpx; optionally brotli)."""

import gzip
import os
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk" / "python"))
from sunstrike.assets import Assets, brotli


class AssetTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "public"
        self.root.mkdir()
        self.css = self.root / "site.css"
        self.data = b"body { color: green; }\n" * 100
        self.css.write_bytes(self.data)
        app = FastAPI()
        app.mount("/static", Assets(directory=self.root, cache_ttl="7d", compress=True))
        app.mount("/plain", Assets(directory=self.root, cache_ttl=30, compress=False))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def fetch(self, encoding="identity", method="GET", **headers):
        return self.client.request(method, "/static/site.css",
                                   headers={"Accept-Encoding": encoding, **headers})

    def test_cache_and_validators(self):
        response = self.fetch()
        self.assertEqual(response.content, self.data)
        self.assertEqual(response.headers["cache-control"], "public, max-age=604800")
        self.assertEqual(response.headers["vary"], "Accept-Encoding")
        date = response.headers["last-modified"]
        tag = response.headers["etag"]
        for condition in ({"If-Modified-Since": date}, {"If-None-Match": "*"},
                          {"If-None-Match": f'"other", W/{tag}'}):
            cached = self.fetch(**condition)
            self.assertEqual(cached.status_code, 304)
            self.assertFalse(cached.content)
            for key in ("etag", "cache-control", "vary"):
                self.assertEqual(cached.headers[key], response.headers[key])
        changed = self.fetch(**{"If-Modified-Since": date, "If-None-Match": '"old"'})
        self.assertEqual(changed.status_code, 200)

    def test_fingerprint_and_disabled_compression(self):
        (self.root / "app-abcdef12.js").write_bytes(self.data)
        response = self.client.get("/static/app-abcdef12.js")
        self.assertEqual(response.headers["cache-control"], "public, max-age=31536000, immutable")
        response = self.client.get("/plain/site.css", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(response.headers["cache-control"], "public, max-age=30")
        self.assertNotIn("content-encoding", response.headers)
        self.assertNotIn("vary", response.headers)

    def test_dynamic_and_head(self):
        plain_tag = self.fetch().headers["etag"]
        response = self.fetch("gzip", **{"If-None-Match": plain_tag})
        self.assertEqual(response.content, self.data)
        self.assertEqual(response.headers["content-encoding"], "gzip")
        self.assertLess(int(response.headers["content-length"]), len(self.data))
        tag = response.headers["etag"]
        self.assertNotEqual(tag, plain_tag)
        cached = self.fetch("gzip", **{"If-None-Match": tag})
        self.assertEqual(cached.status_code, 304)
        self.assertEqual(cached.headers["vary"], "Accept-Encoding")
        head = self.fetch("gzip", "HEAD")
        self.assertFalse(head.content)
        for key in ("etag", "content-length", "content-encoding", "content-type"):
            self.assertEqual(head.headers[key], response.headers[key])

    def test_negotiation(self):
        for encoding in ("br;q=0, gzip;q=0", "gzip;q=0.2, identity;q=1"):
            self.assertNotIn("content-encoding", self.fetch(encoding).headers)
        self.assertEqual(self.fetch("*;q=0").status_code, 406)
        response = self.fetch("br;q=0.3, GZIP;q=0.9")
        self.assertEqual(response.headers["content-encoding"], "gzip")
        self.css.write_bytes(b"a{}")
        self.assertNotIn("content-encoding", self.fetch("gzip").headers)

    def test_sidecar_and_range(self):
        packed = gzip.compress(self.data, compresslevel=0)
        sibling = self.root / "site.css.gz"
        sibling.write_bytes(packed)
        response = self.fetch("gzip")
        self.assertEqual(response.content, self.data)
        self.assertEqual(response.headers["content-encoding"], "gzip")
        self.assertTrue(response.headers["content-type"].startswith("text/css"))
        self.assertEqual(int(response.headers["content-length"]), len(packed))
        part = self.fetch("gzip", Range="bytes=3-9")
        self.assertEqual(part.status_code, 206)
        self.assertNotIn("content-encoding", part.headers)
        self.assertEqual(part.content, self.data[3:10])
        self.assertEqual(part.headers["content-range"], f"bytes 3-9/{len(self.data)}")
        self.css.write_bytes(b"changed!\n" * 200)
        os.utime(sibling, (1, 1))
        self.assertEqual(self.fetch("gzip").content, self.css.read_bytes())

    @unittest.skipIf(brotli is None, "install brotli for Brotli decoding")
    def test_brotli(self):
        dynamic = self.fetch("br")
        self.assertEqual(dynamic.headers["content-encoding"], "br")
        self.assertEqual(dynamic.content, self.data)
        (self.root / "site.css.br").write_bytes(brotli.compress(self.data))
        packed = self.fetch("br")
        self.assertEqual(packed.content, self.data)
        self.assertEqual(packed.headers["content-encoding"], "br")
        self.assertNotEqual(packed.headers["etag"], dynamic.headers["etag"])

    def test_staticfiles_boundaries(self):
        outside = self.root.parent / "secret"
        outside.write_bytes(gzip.compress(b"private"))
        self.assertEqual(self.client.get("/static/%2e%2e/secret").status_code, 404)
        self.assertEqual(self.client.post("/static/site.css").status_code, 405)
        self.assertEqual(self.client.get("/static/missing").status_code, 404)
        try:
            (self.root / "site.css.gz").symlink_to(outside)
        except OSError:
            self.skipTest("symlinks unavailable")
        self.assertEqual(self.fetch("gzip").content, self.data)


if __name__ == "__main__":
    unittest.main()
