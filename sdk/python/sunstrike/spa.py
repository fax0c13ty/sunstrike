"""Serve a built Vite frontend after FastAPI has finished routing."""

import re

from fastapi import FastAPI
from starlette._utils import get_route_path
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.types import Receive, Scope, Send

from .assets import Assets


# Vite's default Rollup hashes use a URL-safe alphabet, not just hex.
_VITE_BUNDLE = re.compile(r"(?:^|/)[^/]+-[\w-]{8}\.(?:js|css)$", re.ASCII)


def _html_navigation(scope: Scope) -> bool:
    headers = Headers(scope=scope)
    if headers.get("sec-fetch-mode", "navigate") != "navigate":
        return False
    if headers.get("sec-fetch-dest", "document") not in ("document", "iframe", "frame"):
        return False
    for line in headers.getlist("accept"):
        for item in line.lower().split(","):
            media, *params = item.split(";")
            if media.strip() not in ("text/html", "application/xhtml+xml"):
                continue
            for param in params:
                key, _, value = param.partition("=")
                if key.strip() == "q":
                    try:
                        if not 0 < float(value) <= 1:
                            break
                    except ValueError:
                        break
            else:
                return True
    return False


def attach_frontend(app: FastAPI, directory: str, api_prefix: str = "/api") -> None:
    """Attach dist files and an HTML navigation fallback to an existing app."""
    # Only fingerprinted files can be safely cached across deployments.
    assets = Assets(directory=directory, cache_ttl=0)
    prefix = api_prefix.rstrip("/")
    # A catch-all route would preempt partial matches (405) and slash redirects.
    # The router default only runs on misses, never on an endpoint's own 404.
    previous = app.router.default

    async def frontend(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in ("GET", "HEAD"):
            return await previous(scope, receive, send)

        path = get_route_path(scope)
        # Check the decoded route before any filesystem normalization. Reject
        # residual escapes too, so double-encoded paths never become SPA routes.
        if (path == prefix or path.startswith(prefix + "/")
                or not path.startswith("/") or "//" in path
                or re.search(r"[\\:%\x00-\x1f\x7f]", path)
                or any(part.startswith(".") for part in path.split("/"))):
            return await previous(scope, receive, send)

        file = path[1:]
        response = None
        if file and not file.endswith("/"):
            try:
                response = await assets.get_response(file, scope)
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise

        if response is None:
            root_request = not file and Headers(scope=scope).get("accept", "*/*").strip() == "*/*"
            if ("." in file or file.split("/", 1)[0] == "assets"
                    or not (root_request or _html_navigation(scope))):
                return await previous(scope, receive, send)
            file = "index.html"
            response = await assets.get_response(file, scope)
            response.headers.add_vary_header("Accept, Sec-Fetch-Mode, Sec-Fetch-Dest")

        if file.lower() == "index.html":
            response.headers["cache-control"] = "no-cache"
        elif response.status_code in (200, 304) and _VITE_BUNDLE.search(file):
            response.headers["cache-control"] = "public, max-age=31536000, immutable"
        await response(scope, receive, send)

    app.router.default = frontend
