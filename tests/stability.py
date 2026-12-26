"""Functional endurance check: python tests/stability.py [--seconds 60]."""

import argparse
import asyncio
import re
from pathlib import Path

from sunstrike import AsyncBroker

BROKER = Path(__file__).resolve().parents[1] / "build" / "sunstrike"
BATCH = 16


async def run_batch(db, workers, start):
    # One permit per completed push: no empty-queue polling or sentinel jobs.
    ready = asyncio.Semaphore(0)
    remaining = {f"job-{i}" for i in range(start, start + BATCH)}
    counts = []

    async def produce(offset):
        for i in range(start + offset, start + BATCH, 2):
            if await db.push("jobs", f"job-{i}") <= 0:
                raise AssertionError(f"Invalid job ID for job-{i}")
            ready.release()

    async def consume():
        for _ in range(BATCH // 2):
            await ready.acquire()
            job = await workers.take("jobs", lease="30s")
            if job is None or job.payload not in remaining:
                raise AssertionError(f"Missing, unexpected or duplicate delivery: {job!r}")
            remaining.remove(job.payload)
            if await workers.ack("jobs", job.receipt) != 1:
                raise AssertionError(f"Failed to acknowledge {job!r}")
            counts.append(await workers.incr("completed"))

    tasks = [asyncio.create_task(coro) for coro in
             (produce(0), produce(1), consume(), consume())]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    if remaining or await db.depth("jobs") != 0:
        raise AssertionError(f"Batch {start} did not drain; missing: {sorted(remaining)}")
    if sorted(counts) != list(range(start + 1, start + BATCH + 1)):
        raise AssertionError(f"Incorrect increments at {start}: {counts}")


async def exercise(port, seconds):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    total = 0
    async with AsyncBroker(port=port, pool_size=2, timeout=2) as db:
        while loop.time() < deadline:
            # Reuse the producers' pool but reconnect both workers each round.
            async with AsyncBroker(port=port, pool_size=2, timeout=2) as workers:
                await asyncio.wait_for(run_batch(db, workers, total), 4)
            total += BATCH
            await asyncio.sleep(0.05)

    async with AsyncBroker(port=port, timeout=2) as observer:
        value = await observer.get("completed")
        if value != str(total) or await observer.delete("completed") != 1:
            raise AssertionError(f"Expected {total} completions, got {value!r}")
        # Allow the broker to process the last pool's disconnects.
        for _ in range(50):
            reply = await observer.command("STATS")
            stats = dict(zip(reply[::2], reply[1::2], strict=True))
            if stats[b"clients"] == 1:
                break
            await asyncio.sleep(0.01)
        if stats[b"clients"] != 1 or any(stats[k] for k in
                                         (b"keys", b"queues", b"bytes", b"persistence")):
            raise AssertionError(f"Unexpected final STATS: {stats}")
    print(f"Stability OK: {total} jobs acknowledged; final STATS: {stats}")


async def main(seconds):
    server = await asyncio.create_subprocess_exec(
        str(BROKER), "--port", "0", stdout=asyncio.subprocess.PIPE)
    try:
        line = await asyncio.wait_for(server.stdout.readline(), 5)
        match = re.fullmatch(rb"READY 127\.0\.0\.1:(\d+)\r?\n", line)
        if not match or not 0 < int(match[1]) <= 65535:
            raise RuntimeError(f"Unexpected broker startup: {line!r}")
        await asyncio.wait_for(exercise(int(match[1]), seconds), seconds + 8)
    finally:
        if server.returncode is None:
            server.terminate()
            try:
                await asyncio.wait_for(server.wait(), 3)
            except asyncio.TimeoutError:
                server.kill()
                await server.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=1)
    args = parser.parse_args()
    if args.seconds < 1:
        parser.error("--seconds must be positive")
    asyncio.run(main(args.seconds))
