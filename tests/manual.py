"""Check offline reference links, live API and examples against an isolated broker."""

import ast
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from functools import partial
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from sunstrike import AsyncBroker, Broker, Subscription, Sunstrike
from sunstrike._docs import MANUAL, TOPICS, read_topic
from sunstrike.assets import Assets
from sunstrike.spa import attach_frontend


ROOT = Path(__file__).resolve().parents[1]


def verify_links():
    files = [ROOT / name for name in ("README.md", "README.ru.md", "llms.txt", "AGENTS.md", "CLAUDE.md")]
    files.extend([MANUAL / "llms.txt", *MANUAL.glob("*.md"), *ROOT.glob("docs/*.md")])
    for path in files:
        text = path.read_text(encoding="utf-8")
        for link in re.findall(r"\]\(([^)]+)\)", text):
            if "://" in link:
                continue
            name, _, anchor = link.partition("#")
            target = path.parent / name if name else path
            assert target.exists(), (path, link)
            if anchor:
                headings = re.findall(r"^#+ (.+)$", target.read_text(encoding="utf-8"), re.M)
                assert anchor in {re.sub(r"[^\w -]", "", h.lower()).replace(" ", "-")
                                  for h in headings}, (path, link)
        for topic in re.findall(r"`sunstrike docs ([a-z]+)\b", text):
            assert topic in TOPICS, (path, topic)
        for code in re.findall(r"```python\n(.*?)\n```", text, re.S):
            compile(code, str(path), "exec")
    skill = (MANUAL / "SKILL.md").read_text(encoding="utf-8")
    assert re.match(r"^---\nname: sunstrike\ndescription: [^\n]+\n---\n", skill)
    assert (ROOT / "CLAUDE.md").read_text().strip() == "@AGENTS.md"


def verify_api():
    api = json.loads((MANUAL / "api.json").read_text())
    sun = Sunstrike(FastAPI())
    types = {"Sunstrike": Sunstrike, "Broker": Broker, "AsyncBroker": AsyncBroker,
             "Subscription": Subscription, "Assets": Assets, "attach_frontend": attach_frontend}
    for name, spec in api["signatures"].items():
        owner, dot, method = name.partition(".")
        if dot:
            fn = getattr(sun if owner == "Sunstrike" else types[owner], method)
        else:
            fn = types[name]
        assert callable(fn) and inspect.iscoroutinefunction(fn) == spec["async"], name
        params = ast.parse(f"def example{spec['signature']}: pass").body[0].args
        actual = list(inspect.signature(fn).parameters)
        expected = [arg.arg for arg in params.args]
        if params.vararg:
            expected.append(params.vararg.arg)
        expected.extend(arg.arg for arg in params.kwonlyargs)
        assert expected == [arg for arg in actual if arg != "self"], name
    assert {"Sunstrike.memoize", "Sunstrike.invalidate"} <= api["signatures"].keys()
    for mode in ("dev", "serve", "worker", "stop", "status", "ps", "logs", "restart", "init", "docs"):
        help_text = subprocess.check_output([sys.executable, "-m", "sunstrike.dev", mode, "--help"],
                                            text=True)
        for flag in set(re.findall(r"--[a-z][a-z-]+", help_text)) - {"--help"}:
            assert flag in read_topic("cli"), (mode, flag)


def examples(topic):
    return re.findall(r"```python\n(.*?)\n```", read_topic(topic), re.S)


def run_example(code):
    context = {"__name__": "manual_example"}
    exec(code, context)
    return context


def verify_examples(port):
    # Redirect only the default address. Both SDKs still use real TCP connections.
    os.environ.pop("SUNSTRIKE_SOCKET", None)
    os.environ["SUNSTRIKE_PORT"] = str(port)
    with Broker(port=port, timeout=5) as db, patch("sunstrike.Broker", partial(Broker, port=port)):
        for line in db.command("HELP").splitlines():
            if not line.startswith("Duration:"):
                assert f"`{line.split()[0]}" in read_topic("commands"), line
        app, worker = examples("start")
        with TestClient(run_example(app)["app"]) as client:
            for outcome in ("MISS", "HIT"):
                assert client.get("/api/templates").headers["x-sunstrike-cache"] == outcome
            assert client.post("/api/render/42").status_code == 202
            run_example(worker)
            assert db.get("posters/42") == "ready"
        price_app = run_example(examples("recipes")[1])
        with TestClient(price_app["app"]) as client:
            assert client.get("/api/price?sku=poster").json() == {"price": None}
            assert client.put("/api/price?sku=poster&cents=500").status_code == 200
            assert client.get("/api/price?sku=poster").json() == {"price": "500"}
        for topic in ("storage", "queues", "events", "monitoring", "fastapi", "cache"):
            for code in examples(topic):
                run_example(code)
        assert db.get("demo/total:a7") == "420"


if __name__ == "__main__":
    verify_links()
    verify_api()
    with subprocess.Popen([ROOT / "build/sunstrike", "--port", "0"],
                          stdout=subprocess.PIPE, text=True) as broker:
        try:
            verify_examples(int(broker.stdout.readline().split(":")[1]))
        finally:
            broker.terminate()
    print("Manual, skill, API and live examples passed.")
