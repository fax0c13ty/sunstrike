"""Cacheable static assets for Starlette and FastAPI."""

import gzip
import os
import re
import stat
from email.utils import mktime_tz, parsedate_tz

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import FileResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

try:
    import brotli
except ImportError:
    brotli = None


_FINGERPRINT = re.compile(r"(?:^|[._-])[0-9a-f]{8,64}(?=\.)", re.I)
_MAX_DYNAMIC = 2 * 1024 * 1024
_COMPRESSIBLE = {
    "application/javascript", "application/json", "application/manifest+json",
    "application/wasm", "application/xml", "image/svg+xml",
}


def _seconds(ttl: str | int) -> int:
    match = re.fullmatch(r"([0-9]+)([smhd]?)", str(ttl))
    if not match:
        raise ValueError("cache_ttl must be nonnegative seconds or a duration like '7d'")
    return int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]


def _encodings(headers: Headers) -> list[str]:
    weights = {}
    for line in headers.getlist("accept-encoding"):
        for item in line.lower().split(","):
            coding, sep, parameter = item.partition(";")
            weight = 1.0
            if sep:
                q = re.fullmatch(r"\s*q\s*=\s*(0(?:\.\d{0,3})?|1(?:\.0{0,3})?)\s*", parameter)
                weight = float(q[1]) if q else 0
            weights[coding.strip()] = weight

    # Implicit identity is a fallback, unless explicitly excluded by '*;q=0'.
    wildcard = weights.get("*", 0)
    choices = {name: weights.get(name, wildcard) for name in ("br", "gzip")}
    choices["identity"] = weights.get("identity", 0)
    ranked = sorted(choices, key=choices.__getitem__, reverse=True)
    accepted = [name for name in ranked if choices[name]]
    if "identity" not in weights and weights.get("*") != 0:
        accepted.append("identity")
    return accepted


def _not_modified(request: Headers, response: Headers) -> bool:
    if "if-none-match" in request:
        return any(
            tag.strip().removeprefix("W/") in ("*", response["etag"])
            for line in request.getlist("if-none-match")
            for tag in line.split(",")
        )
    if "if-modified-since" in request:
        try:
            since = parsedate_tz(request["if-modified-since"])
            modified = parsedate_tz(response["last-modified"])
            return bool(since and modified and mktime_tz(since) >= mktime_tz(modified))
        except (ValueError, OverflowError, OSError):
            pass
    return False


class Assets(StaticFiles):
    """Mount a directory; cache_ttl accepts seconds or an s/m/h/d duration.

    With compress=True, prefer fresh .br/.gz siblings, then compress small
    text-like files on demand. Only dynamic Brotli needs the brotli package.
    """

    def __init__(self, directory: str | os.PathLike[str], *, cache_ttl: str | int = "7d",
                 compress: bool = True) -> None:
        super().__init__(directory=directory)
        self.cache_ttl = _seconds(cache_ttl)
        self.compress = compress

    async def get_response(self, path: str, scope: Scope) -> Response:
        """Serve the negotiated representation with cache headers and validators."""
        request = Headers(scope=scope)
        # Let StaticFiles resolve and validate the source, but defer validators
        # until we know which representation the client will receive.
        unconditional = [
            (key, value) for key, value in scope["headers"]
            if key not in (b"if-none-match", b"if-modified-since")
        ]
        response = await super().get_response(path, {**scope, "headers": unconditional})
        if not isinstance(response, FileResponse):
            return response

        if self.compress:
            choices = _encodings(request)
            # Keep offsets and If-Range validators relative to the original.
            if "range" in request and "identity" in choices:
                choices = ["identity"]
            if not choices or choices[0] != "identity":
                response = await run_in_threadpool(self._select, path, response, choices)
            response.headers.add_vary_header("Accept-Encoding")
            if response.status_code == 406:
                return response

        if _FINGERPRINT.search(os.path.basename(path)):
            cache = f"public, max-age={max(self.cache_ttl, 31536000)}, immutable"
        else:
            cache = f"public, max-age={self.cache_ttl}"
        response.headers["cache-control"] = cache
        if _not_modified(request, response.headers):
            return Response(status_code=304, headers={
                key: value for key, value in response.headers.items()
                if key in ("cache-control", "vary", "etag", "last-modified")
            })
        if scope["method"] == "HEAD" and not isinstance(response, FileResponse):
            return Response(headers=response.headers)
        return response

    def _select(self, path: str, source: FileResponse, choices: list[str]) -> Response:
        """Run all sidecar filesystem work and compression in a worker thread."""
        info = source.stat_result
        assert info is not None  # Starlette StaticFiles supplies the resolved stat.
        mime = source.headers["content-type"].split(";")[0]
        dynamic = (512 <= info.st_size <= _MAX_DYNAMIC and
                   (mime.startswith("text/") or mime in _COMPRESSIBLE))
        data = None
        for coding in choices:
            if coding == "identity":
                return source
            suffix = ".br" if coding == "br" else ".gz"
            try:
                sibling, meta = self.lookup_path(path + suffix)
            except OSError:
                meta = None
            if (meta and stat.S_ISREG(meta.st_mode) and meta.st_size
                    and meta.st_mtime_ns >= info.st_mtime_ns):
                selected = FileResponse(sibling, stat_result=meta, headers={
                    "content-type": source.headers["content-type"],
                })
                selected.headers["etag"] = selected.headers["etag"][:-1] + f'-{coding}"'
                selected.headers["content-encoding"] = coding
                return selected

            if not dynamic or (coding == "br" and brotli is None):
                continue
            if data is None:
                with open(source.path, "rb") as stream:
                    data = stream.read(_MAX_DYNAMIC + 1)
                if len(data) != info.st_size:
                    break
            body = (brotli.compress(data, quality=4) if coding == "br"
                    else gzip.compress(data, compresslevel=5, mtime=0))
            if len(body) < len(data):
                return Response(body, headers={
                    "content-type": source.headers["content-type"],
                    "content-encoding": coding,
                    "last-modified": source.headers["last-modified"],
                    "etag": source.headers["etag"][:-1] + f'-dynamic-{coding}"',
                })
        return Response(status_code=406)
