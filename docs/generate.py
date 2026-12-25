"""Generate the checked-in agent reference. Run with Python 3.12 from any directory."""

import argparse
import ast
import json
from pathlib import Path
import sys
import tomllib

ROOT = Path(__file__).resolve().parents[1]
SDK = ROOT / "sdk/python"
sys.path.insert(0, str(SDK))
from sunstrike._docs import MANUAL, TOPICS, full_text


def methods(module, owner):
    source = (MANUAL.parent / f"{module}.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    body = tree.body
    if owner:
        body = next(n.body for n in tree.body if isinstance(n, ast.ClassDef) and n.name == owner)
    return {n.name: n for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def api_reference():
    # Parse the SDK without loading optional dependencies or evaluating annotations.
    signatures = {}
    lines = [
        "# Python API signatures", "",
        "Call these methods on instances. `await` marks coroutine calls. `Sunstrike`",
        "exposes `memoize` and `invalidate` on the instance, not the class.",
        "`_Payload` means JSON-compatible data. `_Endpoint`, `_AsyncFunction`",
        "and `_Handler` preserve the decorated callable's type. These are type",
        "variables or aliases, not imports required by applications.", "",
        "Import `Sunstrike`, `Broker`, `AsyncBroker`, `Job`, `Subscription` and",
        "`BrokerError` from `sunstrike`. A Job has `receipt: int` and `payload: str`.",
        "Use `subscribe` or `watch` to obtain a Subscription. Import `Assets` from",
        "`sunstrike.assets` and `attach_frontend` from `sunstrike.spa`.",
    ]
    for module, owner in (("integration", "Sunstrike"), ("async_broker", "AsyncBroker"),
                          ("__init__", "Broker"), ("__init__", "Subscription"),
                          ("assets", "Assets"), ("spa", None)):
        lines.extend(["", f"## {owner or 'SPA routing'}", ""])
        members = methods(module, owner)
        if owner == "Sunstrike":
            cache = methods("cache", "Cache")
            for name in ("memoize", "invalidate"):
                members[name] = cache[name]
        for name, node in members.items():
            constructor = name == "__init__" and owner != "Subscription"
            if name.startswith("_") and not constructor:
                continue
            if owner:
                node.args.args.pop(0)  # self
            key = f"{owner}.{name}" if owner else name
            if constructor:
                key = owner
            signature = f"({ast.unparse(node.args)})"
            if node.returns and not constructor:
                signature += " -> " + ast.unparse(node.returns)
            awaited = isinstance(node, ast.AsyncFunctionDef)
            summary = (ast.get_docstring(node) or "").split("\n")[0]
            signatures[key] = {"signature": signature, "async": awaited, "summary": summary}
            lines.append(f"- `{'await ' if awaited else ''}{key}{signature}`" + (f" {summary}" if summary else ""))
    return signatures, "\n".join(lines) + "\n"


def index(version, pages, prefix):
    text = (f"# Sunstrike {version}\n\n"
            "> Local FastAPI infrastructure for trusted environments. Use the team's private wheel.\n\n"
            "Only cache public read-only GETs. Run queue consumers separately. Jobs may repeat.\n"
            "No built-in authentication, TLS or replication. Check the installed API with "
            "`sunstrike docs --json`.\n\n## Reference\n\n")
    for topic, page in pages.items():
        title = page.splitlines()[0].removeprefix("# ")
        text += f"- [{title}]({prefix}{topic}.md): `sunstrike docs {topic}`\n"
    return text + f"\n## Agent integration\n\n- [Sunstrike skill]({prefix}SKILL.md)\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="fail on drift instead of updating")
    args = parser.parse_args()
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    if (version != tomllib.loads((SDK / "pyproject.toml").read_text())["project"]["version"]
            or f"project(sunstrike VERSION {version} " not in (ROOT / "CMakeLists.txt").read_text()):
        sys.exit("Version mismatch between native project, wheel and SDK")
    signatures, reference = api_reference()
    outputs = {
        MANUAL / "api.md": reference,
        MANUAL / "api.json": json.dumps({"version": version, "signatures": signatures}, indent=2) + "\n",
        MANUAL / "commands.md": (ROOT / "docs/commands.md").read_text(encoding="utf-8"),
        MANUAL / "SKILL.md": (ROOT / "skills/sunstrike/SKILL.md").read_text(encoding="utf-8"),
    }
    pages = {}
    for topic in TOPICS:
        path = MANUAL / f"{topic}.md"
        pages[topic] = (outputs[path] if path in outputs else path.read_text(encoding="utf-8")).strip()
    outputs[MANUAL / "llms.txt"] = index(version, pages, "")
    outputs[ROOT / "llms.txt"] = (index(version, pages, "sdk/python/sunstrike/manual/")
                                  + "- [Complete manual](llms-full.txt): `sunstrike docs --all`\n")
    outputs[ROOT / "llms-full.txt"] = full_text(version, pages)
    stale = []
    for path, text in outputs.items():
        if path.exists() and path.read_text(encoding="utf-8") == text:
            continue
        stale.append(str(path.relative_to(ROOT)))
        if not args.check:
            path.write_text(text, encoding="utf-8", newline="\n")
    if stale and args.check:
        sys.exit("Run python docs/generate.py to refresh: " + ", ".join(stale))
    print(f"Sunstrike {version}: {len(pages)} topics, {len(signatures)} Python signatures")


if __name__ == "__main__":
    main()
