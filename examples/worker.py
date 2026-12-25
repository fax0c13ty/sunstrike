"""Run with redis-py 5 and a local Sunstrike server."""
import sys
import time
from uuid import uuid4

from redis import Redis


def main(port):
    client = Redis(host="127.0.0.1", port=port, protocol=2, decode_responses=True,
                   socket_timeout=3)
    name = f"demo:{uuid4().hex}"
    queue = f"{name}:tasks"
    client.set(name, "queued", ex=60)
    client.execute_command("QPUSH", queue, "hello sunstrike")
    print(client.get(name))

    # Worker 1 stops before acknowledging the message.
    old, payload = client.execute_command("QTAKE", queue, "LEASE", "200ms")
    print(f"worker 1: {payload!r}, receipt {old} (no ACK)")
    time.sleep(0.3)

    # Worker 2 retries. Replacing the result is safe on repeated delivery.
    receipt, payload = client.execute_command("QTAKE", queue)
    client.set(name, payload.upper(), ex=60)
    if not client.execute_command("QACK", queue, receipt):
        raise RuntimeError("lease expired before ACK")
    print(f"worker 2: {client.get(name)!r}, receipt {receipt} acknowledged")
    print("outstanding:", client.execute_command("QLEN", queue))


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 6380)
