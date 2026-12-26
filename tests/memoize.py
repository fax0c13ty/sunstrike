"""Run with python tests/memoize.py after building build/sunstrike."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk/python"))
from sunstrike import AsyncBroker
from sunstrike.cache import Cache, Policy


async def check(cache):
    calls = 0

    @cache.memoize(tag="ordered")
    async def ordered(value, **kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return [value, list(kwargs)]

    value = {"x": [None, True, 1, 2.5, "\u2600"]}
    name = f"{ordered.__module__}.{ordered.__qualname__}"
    policy = Policy.create("1m", None, "ordered")
    legacy = await cache.lookup(policy, ["fn", name, (value,), [("a", 1), ("b", 2)]], json.loads)
    assert legacy.token
    await cache.finish(legacy, policy, b'"legacy"')
    results = await asyncio.gather(*(ordered(value, a=1, b=2) for _ in range(8)))
    assert results == [[value, ["a", "b"]]] * 8
    assert calls == 1
    assert await ordered(value, b=2, a=1) == [value, ["b", "a"]]
    assert await ordered(value, a=1, b=2) == [value, ["a", "b"]]
    assert calls == 2

    class Number(int):
        pass

    cycle = []
    cycle.append(cycle)
    unsupported = [(1,), [{"nested": (1,)}], [{1: "one"}], Number(1), cycle,
                   [float("nan")], float("inf"), float("-inf"), object()]

    @cache.memoize(tag="inputs")
    async def accept(arg):
        nonlocal calls
        calls += 1
        return calls

    @cache.memoize()
    async def produce(index):
        nonlocal calls
        calls += 1
        return unsupported[index]

    for i, item in enumerate(unsupported):
        before = calls
        for _ in range(2):
            await accept(item)
            await accept(arg=item)
            assert await produce(i) is item
        assert calls == before + 6
    assert await cache.broker.command("GET", cache.generation("inputs")) is None


async def main():
    with subprocess.Popen([ROOT / "build/sunstrike", "--port", "0"],
                          stdout=subprocess.PIPE, text=True) as server:
        try:
            port = int(server.stdout.readline().strip().split(":")[1])
            async with AsyncBroker(port=port) as broker:
                await check(Cache(broker, "memoize"))
        finally:
            server.terminate()
            server.wait(5)


if __name__ == "__main__":
    asyncio.run(main())
