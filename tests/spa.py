"""Run with python tests/spa.py (FastAPI and httpx)."""

import sys
import tempfile
import unittest
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk" / "python"))
from sunstrike.spa import attach_frontend


INDEX = b"index sentinel"
ASSET = "/assets/index-Dx7kP2_a.js"
BUNDLE = b"bundle sentinel\n" * 512
HTML = {"Accept": "text/html", "Accept-Encoding": "identity"}


class FrontendTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dist = Path(tmp.name) / "dist"
        (self.dist / "assets").mkdir(parents=True)
        (self.dist / "index.html").write_bytes(INDEX)
        (self.dist / ASSET.lstrip("/")).write_bytes(BUNDLE)
        self.app = FastAPI()

        @self.app.get("/health")
        async def health():
            return {"ok": True}

        @self.app.get("/api/items/{item}")
        async def item(item: str):
            raise HTTPException(404, detail=f"Missing item {item}")

        @self.app.post("/api/jobs")
        async def create_job():
            return {"created": True}

        @self.app.websocket("/events")
        async def events(socket: WebSocket):
            await socket.accept()
            await socket.send_text(await socket.receive_text())
            await socket.close()

    def client(self, **options):
        self.assertIsNone(attach_frontend(self.app, str(self.dist), **options))
        client = TestClient(self.app)
        self.addCleanup(client.close)
        return client

    def test_navigation_and_head(self):
        client = self.client()
        for path in ("/", "/projects/42/settings", "/apiary"):
            with self.subTest(path=path):
                response = client.get(path, headers=HTML)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, INDEX)
                self.assertTrue(response.headers["content-type"].startswith("text/html"))
                self.assertNotIn("immutable", response.headers["cache-control"])
                head = client.head(path, headers=HTML)
                self.assertEqual(head.status_code, 200)
                self.assertEqual(head.headers["content-length"], str(len(INDEX)))
                self.assertEqual(head.content, b"")

    def test_unknown_api_paths(self):
        client = self.client()
        for path in ("/api", "/api/", "/api/unknown/path"):
            with self.subTest(path=path):
                self.assertEqual(client.get(path, headers=HTML).status_code, 404)

    def test_custom_api_prefix(self):
        client = self.client(api_prefix="/backend/v1")
        for path in ("/backend/v1", "/backend/v1/missing"):
            self.assertEqual(client.get(path, headers=HTML).status_code, 404)
        for path in ("/backend/v10", "/api/unknown"):
            self.assertEqual(client.get(path, headers=HTML).content, INDEX)

    def test_existing_routes_and_errors(self):
        client = self.client()
        self.assertEqual(client.get("/health", headers=HTML).json(), {"ok": True})
        self.assertEqual(client.post("/api/jobs").json(), {"created": True})
        missing = client.get("/api/items/42", headers=HTML)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json(), {"detail": "Missing item 42"})
        wrong_method = client.get("/api/jobs", headers=HTML)
        self.assertEqual(wrong_method.status_code, 405)
        self.assertIn("POST", wrong_method.headers["allow"])

    def test_fastapi_docs(self):
        client = self.client()
        docs = client.get("/docs", headers=HTML)
        self.assertEqual(docs.status_code, 200)
        self.assertIn("/openapi.json", docs.text)
        schema = client.get("/openapi.json", headers=HTML)
        self.assertEqual(schema.status_code, 200)
        self.assertIn("/health", schema.json()["paths"])

    def test_no_fallback_for_non_html_or_missing_files(self):
        client = self.client()
        for path, accept in (("/projects/42", "application/json"),
                             ("/missing.js", "text/html"),
                             ("/assets/missing.js", "text/html")):
            with self.subTest(path=path):
                response = client.get(path, headers={"Accept": accept})
                self.assertEqual(response.status_code, 404)

    def test_hashed_asset_cache_and_revalidation(self):
        client = self.client()
        headers = {"Accept-Encoding": "identity"}
        response = client.get(ASSET, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, BUNDLE)
        directives = {part.strip() for part in response.headers["cache-control"].split(",")}
        self.assertTrue({"public", "max-age=31536000", "immutable"} <= directives)
        for condition in ({"If-None-Match": response.headers["etag"]},
                          {"If-Modified-Since": response.headers["last-modified"]}):
            with self.subTest(condition=condition):
                cached = client.get(ASSET, headers={**headers, **condition})
                self.assertEqual(cached.status_code, 304)
                self.assertEqual(cached.content, b"")

    def test_gzip_asset(self):
        response = self.client().get(ASSET, headers={"Accept-Encoding": "gzip"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-encoding"], "gzip")
        self.assertIn("accept-encoding", response.headers["vary"].lower())
        self.assertEqual(response.content, BUNDLE)  # TestClient decodes gzip.

    def test_websocket(self):
        with self.client().websocket_connect("/events") as socket:
            socket.send_text("ping")
            self.assertEqual(socket.receive_text(), "ping")


if __name__ == "__main__":
    unittest.main()
