"""Run with python3 tests/async_sdk.py PORT UNIX_SOCKET against a running broker."""

import asyncio
import sys
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk" / "python"))
from sunstrike import AsyncBroker, BrokerError


async def smoke(**address):
    namespace = f"async-{uuid4().hex}"
    async with AsyncBroker(**address, namespace=namespace, pool_size=3, timeout=3) as db:
        assert await db.command(b"PING") == b"PONG"
        binary = bytes(range(256)) + b"\r\n\x00"
        key = f"{namespace}/blob".encode()
        assert await db.command("SET", key, binary) == b"OK"
        assert await db.command(b"GET", key) == binary
        assert await db.delete("blob") == 1

        async def roundtrip(i):
            text = f"{i}\r\n☀"
            assert await db.set(str(i), text, ttl="1m", nx=True)
            assert not await db.set(str(i), "other", nx=True)
            assert await db.get(str(i)) == text
            assert await db.delete(str(i)) == 1
            assert await db.get(str(i)) is None
            return await db.incr("counter")

        counts = await asyncio.gather(*(roundtrip(i) for i in range(30)))
        assert sorted(counts) == list(range(1, 31))
        assert await db.incr("counter", -2) == 28
        assert await db.expire("counter", "1m") == 1
        assert 0 < await db.pttl("counter") <= 60000
        assert await db.delete("counter") == 1

        assert await db.push("jobs", "text\r\n☀") > 0
        job = await db.take("jobs", lease="30s")
        assert job and job.payload == "text\r\n☀"
        assert await db.depth("jobs") == 1
        assert await db.ack("jobs", job.receipt) == 1
        assert await db.take("jobs") is None

        try:
            await db.command("NOT_A_COMMAND")
        except BrokerError:
            pass
        else:
            raise AssertionError("Expected a RESP error")
        assert await db.command("PING", 123) == b"123"
    await db.close()


async def cleanup():
    # Receive commands but withhold replies, observing disconnects from the peer.
    started = asyncio.Event()
    disconnected = asyncio.Event()
    attempts = 0

    async def stall(reader, writer):
        nonlocal attempts
        attempts += 1
        await reader.readuntil(b"PING\r\n")
        started.set()
        assert await reader.read() == b""
        writer.close()
        disconnected.set()

    async with await asyncio.start_server(stall, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with AsyncBroker(port=port, timeout=0.5, pool_size=1) as db:
            request = asyncio.create_task(db.command("PING"))
            await asyncio.wait_for(started.wait(), 2)
            request.cancel()
            try:
                await request
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("Command ignored cancellation")
            await asyncio.wait_for(disconnected.wait(), 2)
            disconnected.clear()
            try:
                await db.command("PING")
            except asyncio.TimeoutError:
                pass
            else:
                raise AssertionError("Expected timeout")
            await asyncio.wait_for(disconnected.wait(), 2)
            assert attempts == 2

    async with AsyncBroker(port=port) as db:
        try:
            await db.command("PING")
        except ConnectionRefusedError:
            pass
        else:
            raise AssertionError("Expected offline broker to fail immediately")


async def reconnect():
    attempts = 0

    async def peer(reader, writer):
        nonlocal attempts
        attempts += 1
        try:
            await reader.readuntil(b"PING\r\n")
            if attempts == 1:
                writer.write(b"+PONG\r\n")
            else:
                writer.write(b"-ERR temporary\r\n")
                await reader.readuntil(b"PING\r\n")
                writer.write(b"+PONG\r\n")
            await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()

    async with await asyncio.start_server(peer, "127.0.0.1", 0) as server:
        async with AsyncBroker(port=server.sockets[0].getsockname()[1], pool_size=1) as db:
            assert await db.command("PING") == b"PONG"
            # Wait for the idle connection's FIN, not a scheduling delay.
            await asyncio.wait_for(db._idle[0][0].read(), 2)
            try:
                await db.command("PING")
            except BrokerError:
                pass
            else:
                raise AssertionError("Expected broker error on new connection")
            assert await db.command("PING") == b"PONG"
            assert attempts == 2


async def main(port, path):
    await asyncio.gather(smoke(port=port), smoke(socket_path=path))
    await cleanup()
    await reconnect()
    print("Async Python SDK smoke passed")


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]), sys.argv[2]))
