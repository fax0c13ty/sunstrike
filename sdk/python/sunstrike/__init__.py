"""Synchronous, UTF-8 Sunstrike client."""

import inspect
import json
import time
from contextlib import AbstractContextManager
from threading import Lock
from typing import NamedTuple

from ._resp import BrokerError, Connection
from .async_broker import AsyncBroker

__all__ = ["Broker", "BrokerError", "Job", "Subscription", "AsyncBroker"]


def __getattr__(name):
    if name == "Sunstrike":
        from .integration import Sunstrike
        return Sunstrike
    raise AttributeError(name)


class Job(NamedTuple):
    receipt: int
    payload: str


class Subscription(AbstractContextManager):
    def __init__(self, connection, command, target):
        self._connection = connection
        self._closed = False
        self._kind = "message" if command == "SUBSCRIBE" else "change"
        try:
            ack = connection.request(command, target)
            if ack != [command.lower(), target, 1]:
                raise ConnectionError(f"Unexpected subscription reply: {ack!r}")
        except BaseException:
            self.close()
            raise

    def __iter__(self):
        return self

    def __next__(self):
        if self._closed:
            raise StopIteration
        try:
            event = self._connection.read()
            if not isinstance(event, list) or len(event) != 3 or event[0] != self._kind:
                raise ConnectionError(f"Unexpected event: {event!r}")
            return event
        except BaseException:
            self.close()
            raise

    def close(self):
        if not self._closed:
            self._closed = True
            self._connection.close()

    def __exit__(self, *exc):
        self.close()


class Broker(AbstractContextManager):
    def __init__(self, host="127.0.0.1", port=6380, *, namespace="", timeout=None):
        self._address = (host, port)
        self._prefix = namespace.rstrip("/") + "/" if namespace else ""
        self._timeout = timeout
        self._connection = None
        self._lock = Lock()
        self._tasks = {}

    def close(self):
        with self._lock:
            if self._connection is not None:
                connection, self._connection = self._connection, None
                connection.close()

    def __exit__(self, *exc):
        self.close()

    def command(self, *args: str):
        """Send a raw, single-reply command. Names are not prefixed."""
        if not args or args[0].upper() in {"SUBSCRIBE", "WATCH", "USE"}:
            raise ValueError("Use a subscription or the namespace option instead")
        return self._request(*args)

    def _request(self, *args):
        with self._lock:
            if self._connection is None:
                self._connection = Connection(self._address, self._timeout)
            try:
                return self._connection.request(*args)
            except BaseException:
                # A lost reply doesn't tell us whether the command committed.
                connection, self._connection = self._connection, None
                connection.close()
                raise

    def get(self, key: str) -> str | None:
        return self._request("GET", self._prefix + key)

    def set(self, key: str, value: str, ttl: str | None = None, nx=False) -> bool:
        args = ["SET", self._prefix + key, value]
        if ttl is not None:
            args.extend(["TTL", ttl])
        if nx:
            args.append("NX")
        return self._request(*args) == "OK"

    def delete(self, key: str) -> int:
        return self._request("DEL", self._prefix + key)

    def pttl(self, key: str) -> int:
        return self._request("PTTL", self._prefix + key)

    def push(self, queue: str, payload: str, delay: str | None = None) -> int:
        options = [] if delay is None else ["DELAY", delay]
        return self._request("QPUSH", self._prefix + queue, payload, *options)

    def take(self, queue: str, lease: str | None = None) -> Job | None:
        options = [] if lease is None else ["LEASE", lease]
        reply = self._request("QTAKE", self._prefix + queue, *options)
        return None if reply is None else Job(*reply)

    def ack(self, queue: str, receipt: int) -> int:
        return self._request("QACK", self._prefix + queue, str(receipt))

    def depth(self, queue: str) -> int:
        return self._request("QLEN", self._prefix + queue)

    def publish(self, channel: str, message: str) -> int:
        return self._request("PUBLISH", channel, message)

    def subscribe(self, channel: str) -> Subscription:
        return Subscription(Connection(self._address, self._timeout), "SUBSCRIBE", channel)

    def watch(self, prefix: str = "") -> Subscription:
        return Subscription(Connection(self._address, self._timeout), "WATCH", self._prefix + prefix)

    def enqueue(self, queue: str, payload, delay: str | None = None) -> int:
        return self.push(queue, json.dumps(payload, allow_nan=False), delay)

    def task(self, queue: str):
        def register(handler):
            if (inspect.iscoroutinefunction(handler) or inspect.isgeneratorfunction(handler)
                    or inspect.isasyncgenfunction(handler)):
                raise TypeError("Task handlers must be synchronous functions")
            self._tasks[queue] = handler
            return handler

        return register

    def worker(self, queue: str, *, once=False, lease="30s", poll_interval=0.1):
        """Run until interrupted, or poll once and return whether a job ran."""
        handler = self._tasks[queue]
        while True:
            job = self.take(queue, lease)
            if job is not None:
                handler(json.loads(job.payload))
                if not self.ack(queue, job.receipt):
                    raise BrokerError("Task receipt no longer valid")
            if once:
                return job is not None
            if job is None:
                time.sleep(poll_interval)
