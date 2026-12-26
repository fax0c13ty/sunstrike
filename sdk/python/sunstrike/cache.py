"""Shared cache coordination. Never retry an origin call after a broker failure."""

import asyncio
import hashlib
import inspect
import json
import math
import secrets
import time
from dataclasses import dataclass
from functools import wraps
from typing import Any, Callable, Coroutine, Literal, TypeVar

from .async_broker import AsyncBroker, _Payload
from ._worker import milliseconds

_AsyncFunction = TypeVar("_AsyncFunction", bound=Callable[..., Coroutine[Any, Any, Any]])


def digest(parts: _Payload) -> str:
    """Hash a JSON-serialisable cache identity."""
    data = json.dumps(parts, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Policy:
    """Fresh and stale lifetimes in milliseconds plus an invalidation tag."""

    ttl: int
    stale: int
    tag: str

    @classmethod
    def create(cls, ttl: str, stale: str | None, tag: str) -> "Policy":
        """Parse both durations and validate the combined lifetime."""
        policy = cls(milliseconds(ttl), milliseconds(stale) if stale is not None else 0, tag)
        if policy.ttl + policy.stale > 365 * 86400000:
            raise ValueError("TTL plus stale window exceeds 365 days")
        return policy


@dataclass
class Lookup:
    """Cache result with an optional lease token for the refresh owner."""

    state: Literal["HIT", "MISS", "STALE", "BYPASS"]
    value: Any = None
    key: str = ""
    token: str = ""


class Cache:
    """Coordinate cached results and refresh leases across workers."""

    def __init__(self, broker: AsyncBroker, namespace: _Payload, *,
                 wait: float = 2.0, lease: str = "15s") -> None:
        self.broker = broker
        self.prefix = "__sun:" + digest(namespace) + ":"
        self.wait = wait
        self.lease = f"{milliseconds(lease)}ms"

    def generation(self, tag: str) -> str:
        """Return the broker key holding the tag's current generation."""
        return self.prefix + "tag:" + digest(tag)

    async def invalidate(self, tag: str) -> None:
        """Rotate the tag so concurrent older computations cannot repopulate it."""
        await self.broker.command("SET", self.generation(tag), secrets.token_hex(16))

    async def lookup(self, policy: Policy, identity: _Payload, decode: Callable[[bytes], Any]) -> Lookup:
        """Look up a value and try to lease a missing or stale entry."""
        command = self.broker.command
        try:
            tag = self.generation(policy.tag)
            generation = await command("GET", tag)
            if generation is None:
                # A random generation prevents eviction of a tag reviving old results.
                await command("SET", tag, secrets.token_hex(16), "NX")
                generation = await command("GET", tag)
                if not generation:
                    return Lookup("BYPASS")
            key = self.prefix + digest([generation.decode(), policy.ttl, policy.stale, identity])
            token = secrets.token_hex(16)
            deadline = time.monotonic() + self.wait
            pause = 0.01
            repaired = False
            while True:
                value = await command("GET", key)
                if value is not None:
                    try:
                        if len(value) < 8:
                            raise ValueError("Incomplete cache timestamp")
                        decoded = decode(value[8:])
                    except (ValueError, TypeError, RecursionError):
                        # Compare the exact entry: another worker may already have
                        # repaired it. Re-enter normal coalescing at most once.
                        if repaired:
                            return Lookup("BYPASS")
                        repaired = True
                        await command("DELIF", key, value)
                        continue
                    if not policy.stale or int.from_bytes(value[:8], "big") > time.time_ns():
                        return Lookup("HIT", decoded)
                try:
                    acquired = await command("SET", key + ":lock", token, "NX", "TTL", self.lease)
                    if acquired:
                        # A preceding owner may have committed between GET and SET NX.
                        current = await command("GET", key)
                except BaseException:
                    # SET may have reached the broker even if its reply was lost.
                    await self.finish(Lookup("BYPASS", key=key, token=token), policy)
                    raise
                if acquired:
                    if current != value:
                        await command("DELIF", key + ":lock", token)
                        if time.monotonic() >= deadline:
                            return Lookup("BYPASS")
                        continue
                    if value is None:
                        return Lookup("MISS", key=key, token=token)
                    return Lookup("STALE", decoded, key, token)
                if value is not None:
                    return Lookup("STALE", decoded)
                # Follow one owner only. Never queue all waiters behind successive
                # handlers when the first returned an error or an uncacheable body.
                owner = await command("GET", key + ":lock")
                while owner is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return Lookup("BYPASS")
                    await asyncio.sleep(min(pause, remaining))
                    if await command("GET", key + ":lock") != owner:
                        break
                    pause = min(0.1, pause * 2)
                current = await command("GET", key)
                if current is None:
                    return Lookup("BYPASS")
                if len(current) < 8:
                    return Lookup("BYPASS")
                stale = policy.stale and int.from_bytes(current[:8], "big") <= time.time_ns()
                return Lookup("STALE" if stale else "HIT", decode(current[8:]))
        except Exception:
            return Lookup("BYPASS")

    async def finish(self, slot: Lookup, policy: Policy, data: bytes | None = None) -> None:
        """Store eligible data and release the lease if still owned."""
        if not slot.token:
            return
        lock = slot.key + ":lock"
        release = True
        try:
            if data is not None and len(data) <= 1024 * 1024 - 1024:
                fresh_until = time.time_ns() + policy.ttl * 1_000_000
                stored = await self.broker.command("SETIF", lock, slot.token, slot.key,
                                                   fresh_until.to_bytes(8, "big") + data,
                                                   "TTL", f"{policy.ttl + policy.stale}ms")
                release = False  # Success consumed the lease, or it is no longer ours.
                if stored:
                    return
        except Exception:
            pass
        finally:
            if release:
                try:
                    await self.broker.command("DELIF", lock, slot.token)
                except Exception:
                    pass  # The lease still expires if the broker is unreachable.
        if slot.state == "MISS":
            slot.state = "BYPASS"

    def memoize(self, ttl: str = "1m", *, tag: str | None = None) -> Callable[[_AsyncFunction], _AsyncFunction]:
        """Cache a pure async function with JSON-native arguments and results."""
        def decorate(fn):
            if not inspect.iscoroutinefunction(fn):
                raise TypeError("memoize requires an async function")
            name = f"{fn.__module__}.{fn.__qualname__}"
            policy = Policy.create(ttl, None, tag or name)

            @wraps(fn)
            async def wrapped(*args, **kwargs):
                try:
                    native = all(map(_json_native, args)) and _json_native(kwargs)
                except RecursionError:  # Circular or excessively nested input.
                    native = False
                if not native:
                    return await fn(*args, **kwargs)
                slot = await self.lookup(policy, ["fn:v2", name, args, kwargs], json.loads)
                if slot.state == "HIT":
                    return slot.value
                data = None
                try:
                    result = await fn(*args, **kwargs)
                    if slot.token:
                        try:
                            if _json_native(result):
                                data = json.dumps(result, allow_nan=False).encode()
                        except (TypeError, ValueError, RecursionError):
                            pass
                    return result
                finally:
                    await self.finish(slot, policy, data)
            return wrapped
        return decorate


def _json_native(value: Any) -> bool:
    """Reject types that JSON would silently coerce on a round trip."""
    kind = type(value)
    if kind is list:
        return all(map(_json_native, value))
    if kind is dict:
        return all(type(k) is str and _json_native(v) for k, v in value.items())
    if kind is float:
        return math.isfinite(value)
    return value is None or kind is str or kind is int or kind is bool
