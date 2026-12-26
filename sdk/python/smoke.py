"""Run with python smoke.py PORT against a running Sunstrike broker."""

import sys
import time
from uuid import uuid4

from sunstrike import Broker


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

        @db.task("long")
        def process(_):
            time.sleep(0.4)
            assert db.take("long") is None

        db.enqueue("long", payload)
        assert db.worker("long", once=True, lease="200ms")
        assert db.depth("long") == 0
        db.push("render", "not JSON")
        assert db.worker("render", once=True, retries=0)
        dead = db.take("render:dead")
        assert dead and dead.payload == "not JSON"
        assert db.ack("render:dead", dead.receipt)
    print("Python SDK smoke passed")


if __name__ == "__main__":
    smoke(int(sys.argv[1]))
