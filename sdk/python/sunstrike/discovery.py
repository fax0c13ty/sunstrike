"""Resolve conventional project layouts without importing application code."""

import ast
import json
from pathlib import Path
import sys
import tokenize

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


def _configured():
    manifest = Path("pyproject.toml")
    if not manifest.is_file():
        return None
    try:
        with manifest.open("rb") as stream:
            config = tomllib.load(stream)
        entry = config.get("tool", {}).get("fastapi", {}).get("entrypoint")
    except (ValueError, AttributeError) as exc:
        raise RuntimeError(f"Cannot read FastAPI settings in {manifest}: {exc}") from exc
    if entry is not None and not isinstance(entry, str):
        raise RuntimeError("[tool.fastapi].entrypoint must be a string such as 'app.main:app'")
    return entry


def _app_names(path):
    try:
        with tokenize.open(path) as stream:
            body = ast.parse(stream.read(), filename=str(path)).body
    except (SyntaxError, UnicodeError) as exc:
        raise RuntimeError(f"Cannot parse {path}: {exc}") from exc
    names = []
    aliases = {"FastAPI"}
    for node in body:
        if isinstance(node, ast.ImportFrom) and node.module == "fastapi":
            aliases.update(a.asname or a.name for a in node.names if a.name == "FastAPI")
        if not isinstance(node, (ast.Assign, ast.AnnAssign)) or not isinstance(node.value, ast.Call):
            continue
        target = node.targets[0] if isinstance(node, ast.Assign) else node.target
        if not isinstance(target, ast.Name):
            continue
        fn = node.value.func
        name = getattr(fn, "id", getattr(fn, "attr", None))
        if name in aliases or (target.id == "app" and name == "create_app"):
            names.append(target.id)
    return names


def discover_app(mode, checkout):
    configured = _configured()
    if configured:
        return configured, None
    candidates = []
    for base in (Path("."), Path("backend"), Path("src"), Path("backend/src")):
        for source in ("main.py", "app.py", "app/main.py", "api.py", "api/main.py"):
            path = base / source
            if path.is_file():
                module = ".".join(Path(source).with_suffix("").parts)
                candidates.extend((f"{module}:{name}", base) for name in _app_names(path))
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        choices = " or ".join(f"sunstrike {mode} {entry} --app-dir {base}" for entry, base in candidates)
        raise RuntimeError(f"Multiple FastAPI apps found. Choose one: {choices}")
    if checkout == Path.cwd() and Path("examples/api.py").is_file():
        return "examples.api:app", None
    raise RuntimeError(
        f"No FastAPI app found in {Path.cwd()}. Run from your project root or specify "
        f"'sunstrike {mode} app.main:app' (app/main.py, variable app)."
    )


def discover_frontend(mode, demo=False):
    projects = []
    folders = ("examples/frontend",) if demo else ("frontend", "web", "client", ".")
    for folder in folders:
        path = Path(folder)
        manifest = path / "package.json"
        if not manifest.is_file():
            continue
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise RuntimeError(f"Cannot parse {manifest}: {exc}") from exc
        if isinstance(data, dict) and any(
            isinstance(data.get(section), dict) and "vite" in data[section]
            for section in ("devDependencies", "dependencies")
        ):
            projects.append(path)
    if len(projects) > 1:
        choices = ", ".join(map(str, projects))
        raise RuntimeError(f"Multiple Vite projects found: {choices}. Specify --frontend PATH.")
    if not projects:
        return None
    project = projects[0]
    if mode == "serve":
        return project / "dist"
    if demo and not (project / "node_modules/vite").is_dir():
        print("Backend demo only. To add React, run: npm --prefix examples/frontend ci", flush=True)
        return None
    return project
