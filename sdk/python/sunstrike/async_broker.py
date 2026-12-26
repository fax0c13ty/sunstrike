"""Async, single-reply Sunstrike client for use on one event loop."""

from __future__ import annotations

import asyncio
import json
import math
import os
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, overload

from ._resp import BrokerError

if TYPE_CHECKING:
    from . import Job

_Payload: TypeAlias = str | int | float | bool | None | list[Any] | tuple[Any, ...] | dict[Any, Any]


def _encode(arg: bytes | str | int) -> bytes:
    if isinstance(arg, bytes):
        return arg
    if isinstance(arg, str):
        return arg.encode()
    if isinstance(arg, int):
        return str(int(arg)).encode()
    raise TypeError("Command arguments must be bytes, str or int")


async def _read(reader: asyncio.StreamReader, *, nested: bool = False):
    line = await reader.readuntil(b"\r\n")
    tag, value = line[:1], line[1:-2]
    if tag == b"+":
        return value
    if tag == b"-":
        error = BrokerError(value.decode(errors="replace"))
        if nested:
            raise error  # Unread elements may remain in the array.
        return error
    if tag == b":":
        return int(value)
    if tag not in (b"$", b"*"):
        raise ConnectionError("Unknown RESP reply type")
    size = int(value)
    if size == -1:
        return None
    if size < 0:
        raise ConnectionError("Invalid RESP length")
    if tag == b"*":
        return [await _read(reader, nested=True) for _ in range(size)]
    data = await reader.readexactly(size + 2)
    if not data.endswith(b"\r\n"):
        raise ConnectionError("Invalid RESP bulk terminator")
    return data[:-2]


class AsyncBroker:
    """Pool TCP or Unix socket connections on a single event loop."""

    def __init__(self, *, host: str = "127.0.0.1", port: int | None = None,
                 socket_path: str | bytes | os.PathLike[str] | None = None,
                 timeout: float = 0.5, pool_size: int = 8, namespace: str = "") -> None:
        if not isinstance(pool_size, int) or pool_size < 1:
            raise ValueError("pool_size must be a positive integer")
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be finite and positive")
        if port is None and socket_path is None:
            socket_path = os.getenv("SUNSTRIKE_SOCKET") or None
            if socket_path is None:
                port = int(os.getenv("SUNSTRIKE_PORT") or 6380)
        self._host = host
        self._port = port
        self._path = socket_path
        self._timeout = timeout
        self._prefix = namespace.rstrip("/") + "/" if namespace else ""
        self._slots = asyncio.Semaphore(pool_size)
        self._idle: list[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = []
        self._writers: set[asyncio.StreamWriter] = set()
        self._closed = False

    async def __aenter__(self) -> AsyncBroker:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        """Close idle and active connections and reject further requests."""
        self._closed = True
        writers, self._writers = self._writers, set()
        self._idle.clear()
        for writer in writers:
            writer.transport.abort()
        if writers:
            await asyncio.gather(*(w.wait_closed() for w in writers), return_exceptions=True)

    @overload
    async def command(self, cmd: Literal["GET"], key: bytes | str, /) -> bytes | None: ...

    @overload
    async def command(self, cmd: Literal["QTAKE"], /, *args: bytes | str | int) -> list | None: ...

    @overload
    async def command(self, cmd: Literal["DEL", "PTTL", "INCR", "INCRBY", "EXPIRE",
                                         "QPUSH", "QACK", "QLEN", "PUBLISH"], /,
                      *args: bytes | str | int) -> int: ...

    @overload
    async def command(self, *args: bytes | str | int) -> bytes | int | None | list: ...

    async def command(self, *args: bytes | str | int) -> bytes | int | None | list:
        """Send one unprefixed command. The timeout includes waiting for a slot."""
        if not args or _encode(args[0]).upper() in (b"USE", b"SUBSCRIBE", b"WATCH"):
            raise ValueError("Expected a stateless, single-reply command")
        frame = bytearray(b"*%d\r\n" % len(args))
        for arg in args:
            data = _encode(arg)
            frame.extend(b"$%d\r\n" % len(data))
            frame.extend(data)
            frame.extend(b"\r\n")
        return await asyncio.wait_for(self._request(frame), self._timeout)

    async def _request(self, frame):
        async with self._slots:
            if self._closed:
                raise ConnectionError("Broker is closed")
            while self._idle:
                reader, writer = self._idle.pop()
                if not (reader.at_eof() or reader.exception() or writer.is_closing()):
                    break
                self._writers.discard(writer)
                writer.transport.abort()
            else:
                if self._path is not None:
                    reader, writer = await asyncio.open_unix_connection(self._path)
                else:
                    reader, writer = await asyncio.open_connection(self._host, self._port)
                self._writers.add(writer)
            try:
                if self._closed:  # close() may have raced with connect.
                    raise ConnectionError("Broker is closed")
                writer.write(frame)
                await writer.drain()
                reply = await _read(reader)
            except BaseException:
                # A partial reply cannot be reused, and replay could duplicate a write.
                self._writers.discard(writer)
                writer.transport.abort()
                raise
            if not self._closed:
                self._idle.append((reader, writer))
            if isinstance(reply, BrokerError):
                raise reply
            return reply

    async def get(self, key: str) -> str | None:
        """Return the UTF-8 value or None if the key is missing."""
        value = await self.command("GET", self._prefix + key)
        return None if value is None else value.decode()

    async def set(self, key: str, value: str, ttl: str | None = None, nx: bool = False) -> bool:
        """Store a value, returning False if nx prevents an overwrite."""
        args = ["SET", self._prefix + key, value]
        if ttl is not None:
            args.extend(["TTL", ttl])
        if nx:
            args.append("NX")
        return await self.command(*args) == b"OK"

    async def delete(self, key: str) -> int:
        """Delete the key and return 1 if it existed, otherwise 0."""
        return await self.command("DEL", self._prefix + key)

    async def pttl(self, key: str) -> int:
        """Return milliseconds left, -1 for no expiry or -2 for a missing key."""
        return await self.command("PTTL", self._prefix + key)

    async def incr(self, key: str, amount: int = 1) -> int:
        """Add to a counter and return its new value, starting from zero."""
        if amount == 1:
            return await self.command("INCR", self._prefix + key)
        return await self.command("INCRBY", self._prefix + key, amount)

    async def expire(self, key: str, ttl: str | int) -> int:
        """Set a duration such as '500ms' or an integer number of seconds."""
        duration = f"{ttl}s" if isinstance(ttl, int) else ttl
        return await self.command("EXPIRE", self._prefix + key, duration)

    async def push(self, queue: str, payload: str, delay: str | None = None) -> int:
        """Queue a string with an optional delay and return the job ID."""
        options = [] if delay is None else ["DELAY", delay]
        return await self.command("QPUSH", self._prefix + queue, payload, *options)

    async def take(self, queue: str, lease: str | None = None) -> Job | None:
        """Lease a ready job or return None immediately."""
        from . import Job

        options = [] if lease is None else ["LEASE", lease]
        reply = await self.command("QTAKE", self._prefix + queue, *options)
        return None if reply is None else Job(reply[0], reply[1].decode())

    async def ack(self, queue: str, receipt: int) -> int:
        """Acknowledge a delivery and return 1 for a live receipt, otherwise 0."""
        return await self.command("QACK", self._prefix + queue, receipt)

    async def depth(self, queue: str) -> int:
        """Count ready, delayed and leased jobs."""
        return await self.command("QLEN", self._prefix + queue)

    async def enqueue(self, queue: str, payload: _Payload, delay: str | None = None) -> int:
        """Queue a JSON-encoded payload and return the job ID."""
        return await self.push(queue, json.dumps(payload, allow_nan=False), delay)

    async def publish(self, channel: str, message: str) -> int:
        """Publish to a literal channel and count subscribers accepting delivery."""
        return await self.command("PUBLISH", channel, message)
