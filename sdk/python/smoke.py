"""Run with python smoke.py PORT against a running Sunstrike broker."""

import sys
import time
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from sunstrike import Broker, BrokerError


def smoke(port):
    namespace = f"smoke-{uuid4().hex}"
    with Broker(port=port, namespace=namespace, timeout=5) as db:
        text = "hello\r\n☀"
        with db.watch("kv/") as events:
            assert db.set("kv/x", text, ttl="1m", nx=True)
            kind, key, action = next(events)
            assert (kind, key, action.lower()) == ("change", namespace + "/kv/x", "set")
        assert not db.set("kv/x", "other", nx=True)
        assert db.get("kv/x") == text
        assert 0 < db.pttl("kv/x") <= 60000
        assert db.delete("kv/x") == 1
        assert db.get("kv/x") is None and db.pttl("kv/x") == -2

        assert db.push("jobs", text) > 0
        job = db.take("jobs", lease="10s")
        assert job and job.payload == text and db.depth("jobs") == 1
        assert db.ack("jobs", job.receipt) == 1
        assert db.ack("jobs", job.receipt) == 0
        assert db.depth("jobs") == 0 and db.take("jobs") is None

        with db.subscribe(namespace) as messages:
            assert db.publish(namespace, text) == 1
            assert next(messages) == ["message", namespace, text]

        attempts = []

        @db.task("render")
        def render(data):
            attempts.append(data)
            if len(attempts) == 1:
                raise ValueError("failed first attempt")

        payload = {"file": "poster.png"}
        db.enqueue("render", payload)
        try:
            db.worker("render", once=True, lease="50ms")
        except ValueError as exc:
            assert str(exc) == "failed first attempt"
        else:
            raise AssertionError("Expected handler failure")
        assert db.depth("render") == 1
        time.sleep(0.1)
        assert db.worker("render", once=True)
        assert attempts == [payload, payload] and db.depth("render") == 0

        # A delayed QTAKE reply must not start a handler on an expired receipt.
        request = db._request

        def delayed_take(*args, **kwargs):
            reply = request(*args, **kwargs)
            if args[0] == "QTAKE":
                time.sleep(0.1)
            return reply

        @db.task("long")
        def expired(_):
            raise AssertionError("Ran the handler after the lease expired in transit")

        db.enqueue("long", payload)
        with patch.object(db, "_request", delayed_take):
            try:
                db.worker("long", once=True, lease="50ms")
            except BrokerError as exc:
                assert "receipt no longer valid" in str(exc)
            else:
                raise AssertionError("Expected an expired receipt")

        renewed = Event()
        renew = db.renew

        def observe_renewal(*args):
            result = renew(*args)
            if result and time.monotonic() >= original_deadline:
                renewed.set()
            return result

        @db.task("long")
        def process(data):
            assert data == payload
            assert renewed.wait(5), "No successful renewal past the original lease"
            with Broker(port=port, namespace=namespace, timeout=2) as other:
                assert other.take("long") is None

        # Wait for the broker's acknowledgement, not a particular thread wakeup.
        with patch.object(db, "renew", observe_renewal):
            original_deadline = time.monotonic() + 1
            assert db.worker("long", once=True, lease="1s")
        assert db.depth("long") == 0
        db.push("render", "not JSON")
        assert db.worker("render", once=True, retries=0)
        dead = db.take("render:dead")
        assert dead and dead.payload == "not JSON"
        assert db.ack("render:dead", dead.receipt)
    print("Python SDK smoke passed")


if __name__ == "__main__":
    smoke(int(sys.argv[1]))
