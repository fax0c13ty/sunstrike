"""Opt-in FastAPI acceleration for public, side-effect-free GET endpoints."""

import json
import logging
import time
from os import PathLike
from typing import Callable, Literal, TypeVar

from fastapi import FastAPI, Request
from starlette.background import BackgroundTask
from starlette.responses import Response

from .assets import Assets
from .async_broker import AsyncBroker, _Payload
from .cache import Cache, Policy

logger = logging.getLogger(__name__)
_Endpoint = TypeVar("_Endpoint", bound=Callable[..., object])
_skip_headers = {
    "authorization", "cookie", "proxy-authorization", "x-api-key", "range",
    "cache-control", "pragma", "if-none-match", "if-modified-since", "if-match",
    "if-unmodified-since", "if-range", "transfer-encoding",
}
_vary = ("host", "accept", "accept-language", "accept-encoding", "origin")
_stored_headers = {
    "content-type", "content-length", "content-language", "content-encoding",
    "etag", "last-modified", "cache-control", "vary",
}


def _encode(response):
    if (response.status_code != 200 or response.background is not None
            or not isinstance(getattr(response, "body", None), bytes)):
        return None
    if len(response.body) > 1024 * 1024:
        return None
    for name, value in response.headers.items():
        if name.lower() not in _stored_headers:
            return None
        if name.lower() == "cache-control" and any(
            flag in value.lower() for flag in ("no-cache", "no-store", "private", "max-age=0")
        ):
            return None
        if name.lower() == "vary" and any(v.strip().lower() not in _vary for v in value.split(",")):
            return None
    return json.dumps(list(response.headers.items())).encode() + b"\n" + response.body


def _decode(data):
    metadata, body = data.split(b"\n", 1)
    headers = json.loads(metadata)
    if not isinstance(headers, list):
        raise ValueError("Invalid cached headers")
    response = Response(body)
    response.raw_headers = []
    for pair in headers:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError("Invalid cached header pair")
        name, value = pair
        if name not in _stored_headers or not isinstance(value, str):
            raise ValueError("Invalid cached header")
        if name == "content-length" and int(value) != len(body):
            raise ValueError("Incomplete cached response")
        response.raw_headers.append((name.encode("latin1"), value.encode("latin1")))
    return response


class _Monitor:
    def __init__(self, app, sun):
        self.app, self.sun = app, sun

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            try:
                return await self.app(scope, receive, send)
            finally:
                if self.sun.owns_broker:
                    await self.sun.broker.close()
        if scope["type"] != "http" or not self.sun.monitor:
            return await self.app(scope, receive, send)

        started = time.monotonic_ns()
        status, size, completed = 500, 0, None

        async def observe(message):
            nonlocal status, size, completed
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                size += len(message.get("body", b""))
                if not message.get("more_body", False):
                    completed = time.monotonic_ns()
            await send(message)

        try:
            await self.app(scope, receive, observe)
        finally:
            elapsed = ((completed or time.monotonic_ns()) - started) // 1000
            route = getattr(scope.get("route"), "path", "<other>")
            try:
                await self.sun.broker.command("OBSERVE", f"{scope['method']} {route}",
                                              elapsed, status, size, scope.get("sunstrike", "bypass"))
            except Exception:
                logger.debug("Metrics unavailable", exc_info=True)


class Sunstrike:
    """Attach caching and optional monitoring before registering FastAPI routes.

    The namespace scopes cached results, not raw broker keys. Supply a broker
    to manage its lifetime yourself.
    """

    def __init__(self, app: FastAPI, *, profile: Literal["hackathon", "development"] = "hackathon",
                 namespace: str | None = None, broker: AsyncBroker | None = None,
                 monitor: bool = True, wait: float = 2.0, lease: str = "15s") -> None:
        if profile not in {"hackathon", "development"}:
            raise ValueError("Expected hackathon or development")
        if hasattr(app.state, "sunstrike"):
            raise ValueError("Sunstrike already configured")
        self.app = app
        self.monitor = monitor
        self.profile = profile
        self.owns_broker = broker is None
        self.broker = broker if broker is not None else AsyncBroker(timeout=0.25)
        self._cache = Cache(self.broker, namespace or [app.title, app.version], wait=wait, lease=lease)
        self.memoize = self._cache.memoize
        self.invalidate = self._cache.invalidate
        app.add_middleware(_Monitor, sun=self)
        app.state.sunstrike = self
        owner = self

        # Wrap FastAPI's validated Response rather than replacing the endpoint
        # signature or serializing a Pydantic object twice.
        class CachedRoute(app.router.route_class):  # type: ignore[name-defined]  # Dynamic user route class.
            def get_route_handler(route):
                handler = super().get_route_handler()
                policy = getattr(route.endpoint, "__sunstrike_policy__", None)
                if policy is None:
                    return handler
                dependant = route.dependant
                # A cache hit must never skip a permission check or dependency.
                if any(getattr(dependant, field, None) for field in (
                    "dependencies", "body_params", "header_params", "cookie_params",
                    "request_param_name", "http_connection_param_name", "background_tasks_param_name",
                    "response_param_name", "security_scopes_param_name",
                )):
                    return handler

                async def cached(request):
                    if not any(r is route for r in app.router.routes):
                        return await handler(request)
                    return await owner._serve(request, policy, handler)
                return cached

        self.route_class = CachedRoute
        app.router.route_class = CachedRoute

    async def get(self, key: str) -> str | None:
        """Return the UTF-8 value or None if the key is missing."""
        return await self.broker.get(key)

    async def set(self, key: str, value: str, ttl: str | None = None, *, nx: bool = False) -> bool:
        """Store a value, returning False if nx prevents an overwrite."""
        return await self.broker.set(key, value, ttl=ttl, nx=nx)

    async def delete(self, key: str) -> int:
        """Delete the key and return 1 if it existed, otherwise 0."""
        return await self.broker.delete(key)

    async def incr(self, key: str, amount: int = 1) -> int:
        """Add to a counter and return its new value, starting from zero."""
        return await self.broker.incr(key, amount)

    async def expire(self, key: str, ttl: str | int) -> int:
        """Set expiry as a duration or integer seconds and return 0 if absent."""
        return await self.broker.expire(key, ttl)

    async def enqueue(self, queue: str, payload: _Payload, delay: str | None = None, *,
                      deduplication_key: str | None = None) -> int:
        """Queue a JSON-encoded payload and return the job ID."""
        return await self.broker.enqueue(queue, payload, delay, deduplication_key=deduplication_key)

    async def publish(self, channel: str, message: str) -> int:
        """Publish to a literal channel and count subscribers accepting delivery."""
        return await self.broker.publish(channel, message)

    def cache(self, ttl: str = "1m", *, stale: str | None = None,
              tag: str | None = None) -> Callable[[_Endpoint], _Endpoint]:
        """Cache public, side-effect-free GET responses. Place below @app.get.

        Set stale to serve expired responses during refresh and tag to group
        entries for invalidation.
        """
        def decorate(fn):
            fn.__sunstrike_policy__ = Policy.create(
                ttl, stale, tag or f"{fn.__module__}.{fn.__qualname__}")
            return fn
        return decorate

    def static(self, path: str, *, directory: str | PathLike[str],
               cache_ttl: str | int | None = None, compress: bool = True) -> None:
        """Mount a public directory with optional compression and browser caching."""
        if cache_ttl is None:
            cache_ttl = "7d" if self.profile == "hackathon" else 0
        self.app.mount(path, Assets(directory=directory, cache_ttl=cache_ttl, compress=compress))

    async def _serve(self, request: Request, policy, handler):
        headers = request.headers
        if (request.method != "GET" or _skip_headers.intersection(headers)
                or headers.get("content-length", "0") != "0"):
            return await handler(request)
        identity = ["http", request.url.scheme, request.scope.get("root_path", ""),
                    request.url.path, request.scope["query_string"].hex(),
                    [headers.getlist(name) for name in _vary]]
        slot = await self._cache.lookup(policy, identity, _decode)
        if slot.state in ("HIT", "STALE"):
            response = slot.value
            if slot.token:
                # Run in this ASGI request after sending the stale body. Only
                # the lease owner refreshes, including across Uvicorn workers.
                async def refresh():
                    data = None
                    try:
                        data = _encode(await handler(request))
                    except Exception:
                        logger.warning("Sunstrike refresh failed", exc_info=True)
                    finally:
                        await self._cache.finish(slot, policy, data)
                response.background = BackgroundTask(refresh)
        else:
            data = None
            try:
                response = await handler(request)
                if slot.token:
                    data = _encode(response)
                    if data is None:
                        slot.state = "BYPASS"
            finally:
                await self._cache.finish(slot, policy, data)
        response.headers["X-Sunstrike-Cache"] = slot.state
        request.scope["sunstrike"] = slot.state.lower()
        return response
