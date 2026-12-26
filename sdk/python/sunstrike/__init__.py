"""Synchronous, UTF-8 Sunstrike client."""

import inspect
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from threading import Event, Lock
from typing import TYPE_CHECKING, Any, Callable, NamedTuple, TypeVar

from . import _worker
from ._resp import BrokerError, Connection
from .async_broker import AsyncBroker, _Payload

if TYPE_CHECKING:
    from .integration import Sunstrike as Sunstrike

_Handler = TypeVar("_Handler", bound=Callable[[Any], object])

__all__ = ["Broker", "BrokerError", "Job", "Subscription", "AsyncBroker"]


def __getattr__(name: str) -> "type[Sunstrike]":
    if name == "Sunstrike":
        from .integration import Sunstrike
        return Sunstrike
    raise AttributeError(name)


class Job(NamedTuple):
    """A leased payload and the receipt needed to acknowledge this delivery."""

    receipt: int
    payload: str


class Subscription(AbstractContextManager):
    """Iterate over message or key change events on a dedicated connection."""

    def __init__(self, connection: Connection, command: str, target: str) -> None:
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

    def __iter__(self) -> "Subscription":
        return self

    def __next__(self) -> list[str]:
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

    def close(self) -> None:
        """Stop reading events and disconnect."""
        if not self._closed:
            self._closed = True
            self._connection.close()

    def __exit__(self, *exc: object) -> None:
        self.close()


class Broker(AbstractContextManager):
    """Send synchronous commands over a shared connection opened on demand."""

    def __init__(self, host: str = "127.0.0.1", port: int = 6380, *,
                 namespace: str = "", timeout: float | None = None) -> None:
        self._address = (host, port)
        self._prefix = namespace.rstrip("/") + "/" if namespace else ""
        self._timeout = timeout
        self._connection = None
        self._lock = Lock()
        self._tasks: dict[str, Callable[[Any], object]] = {}

    def close(self) -> None:
        """Close the command connection without closing subscriptions."""
        with self._lock:
            if self._connection is not None:
                connection, self._connection = self._connection, None
                connection.close()

    def __exit__(self, *exc: object) -> None:
        self.close()

    def command(self, *args: str) -> str | int | None | list:
        """Send a raw, single-reply command. Names are not prefixed."""
        if not args or args[0].upper() in {"SUBSCRIBE", "WATCH", "USE"}:
            raise ValueError("Use a subscription or the namespace option instead")
        return self._request(*args)

    def _request(self, *args, raw=False):
        with self._lock:
            if self._connection is None:
                self._connection = Connection(self._address, self._timeout)
            try:
                return self._connection.request(*args, raw=raw)
            except BaseException:
                # A lost reply doesn't tell us whether the command committed.
                connection, self._connection = self._connection, None
                connection.close()
                raise

    def get(self, key: str) -> str | None:
        """Return the UTF-8 value or None if the key is missing."""
        return self._request("GET", self._prefix + key)

    def set(self, key: str, value: str, ttl: str | None = None, nx: bool = False) -> bool:
        """Store a value, returning False if nx prevents an overwrite."""
        args = ["SET", self._prefix + key, value]
        if ttl is not None:
            args.extend(["TTL", ttl])
        if nx:
            args.append("NX")
        return self._request(*args) == "OK"

    def delete(self, key: str) -> int:
        """Delete the key and return 1 if it existed, otherwise 0."""
        return self._request("DEL", self._prefix + key)

    def pttl(self, key: str) -> int:
        """Return milliseconds left, -1 for no expiry or -2 for a missing key."""
        return self._request("PTTL", self._prefix + key)

    def push(self, queue: str, payload: str, delay: str | None = None, *,
             deduplication_key: str | None = None) -> int:
        """Queue a string with an optional delay and return the job ID."""
        options = [] if delay is None else ["DELAY", delay]
        if deduplication_key is not None:
            options.extend(["DEDUP", deduplication_key])
        return self._request("QPUSH", self._prefix + queue, payload, *options)

    def take(self, queue: str, lease: str | None = None) -> Job | None:
        """Lease a ready job or return None immediately."""
        options = [] if lease is None else ["LEASE", lease]
        reply = self._request("QTAKE", self._prefix + queue, *options)
        return None if reply is None else Job(*reply)

    def ack(self, queue: str, receipt: int) -> int:
        """Acknowledge a delivery and return 1 for a live receipt, otherwise 0."""
        return self._request("QACK", self._prefix + queue, str(receipt))

    def job_id(self, queue: str, receipt: int) -> int | None:
        """Return the original push ID for a live receipt."""
        return self._request("QID", self._prefix + queue, str(receipt))

    def renew(self, queue: str, receipt: int, lease: str = "30s") -> int:
        """Renew a live lease from now; return 0 for a stale receipt."""
        return self._request("QRENEW", self._prefix + queue, str(receipt), lease)

    def fail(self, queue: str, receipt: int, *, retries: int = 3, retry_delay: str = "1s",
             dead_letter: str | None = None) -> int:
        """Return 1 for retry, 2 for dead-letter transfer or 0 for a stale receipt."""
        dead = queue + ":dead" if dead_letter is None else dead_letter
        return self._request("QFAIL", self._prefix + queue, str(receipt), str(retries),
                             retry_delay, self._prefix + dead)

    def depth(self, queue: str) -> int:
        """Count ready, delayed and leased jobs."""
        return self._request("QLEN", self._prefix + queue)

    def publish(self, channel: str, message: str) -> int:
        """Publish to a literal channel and count subscribers accepting delivery."""
        return self._request("PUBLISH", channel, message)

    def subscribe(self, channel: str) -> Subscription:
        """Stream [message, channel, payload] events for a literal channel."""
        return Subscription(Connection(self._address, self._timeout), "SUBSCRIBE", channel)

    def watch(self, prefix: str = "") -> Subscription:
        """Stream [change, key, action] events matching the namespaced prefix."""
        return Subscription(Connection(self._address, self._timeout), "WATCH", self._prefix + prefix)

    def enqueue(self, queue: str, payload: _Payload, delay: str | None = None, *,
                deduplication_key: str | None = None) -> int:
        """Queue a JSON-encoded payload and return the job ID."""
        return self.push(queue, json.dumps(payload, allow_nan=False), delay, deduplication_key=deduplication_key)

    def task(self, queue: str) -> Callable[[_Handler], _Handler]:
        """Register a synchronous handler for decoded JSON jobs on this queue."""
        def register(handler):
            if (inspect.iscoroutinefunction(handler) or inspect.isgeneratorfunction(handler)
                    or inspect.isasyncgenfunction(handler)):
                raise TypeError("Task handlers must be synchronous functions")
            self._tasks[queue] = handler
            return handler

        return register

    def worker(self, queue: str, *, once: bool = False, lease: str = "30s",
               poll_interval: float = 0.1, retries: int | None = None,
               retry_delay: str = "1s", dead_letter: str | None = None) -> bool:
        """Renew active leases and acknowledge on success; continuous workers retry failures."""
        handler = self._tasks[queue]
        interval, attempts, dead = _worker.policy(queue, once, lease, retries, retry_delay, dead_letter)

        def heartbeat(receipt, done, renew_at):
            while not done.wait(max(0, renew_at - time.monotonic())):
                renew_at = time.monotonic() + interval
                if not self.renew(queue, receipt, lease):
                    return

        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="sunstrike-lease") as pool:
            while True:
                # The broker starts the lease before we receive the reply or start the thread.
                renew_at = time.monotonic() + interval
                delivery = self._request("QTAKE", self._prefix + queue, "LEASE", lease, raw=True)
                if delivery is None:
                    if once:
                        return False
                    time.sleep(poll_interval)
                    continue
                receipt, payload = delivery
                if time.monotonic() >= renew_at:
                    renew_at = time.monotonic() + interval
                    if not self.renew(queue, receipt, lease):
                        _worker.lost_lease(queue, receipt, once)
                        continue
                done = Event()
                pulse = pool.submit(heartbeat, receipt, done, renew_at)
                failed = False
                try:
                    handler(json.loads(payload.decode()))
                except Exception:
                    if attempts is None:
                        raise
                    failed = True
                    _worker.logger.exception("Task failed on %s (receipt %s)", queue, receipt)
                finally:
                    done.set()
                    pulse.result()
                if failed and attempts is not None:
                    result = self.fail(queue, receipt, retries=attempts, retry_delay=retry_delay,
                                       dead_letter=dead)
                else:
                    result = self.ack(queue, receipt)
                if not result:
                    _worker.lost_lease(queue, receipt, once)
                if once:
                    return True
