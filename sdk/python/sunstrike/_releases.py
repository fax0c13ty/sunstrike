"""Switch an external proxy between already running local releases.

The caller serializes changes. Only the proxy hook changes traffic; these
helpers never start or stop applications or change the database.
"""

import http.client
import json
import os
import re
import stat
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path


_STATE = "release-state.json"
_HEALTH_TIMEOUT = 3
_HOOK_TIMEOUT = 15


def _directory(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        raise RuntimeError(f"Expected a directory, not a symlink: {path}")


def _read(path: Path, *, missing=None):
    try:
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return missing
        if not stat.S_ISREG(mode):
            raise RuntimeError(f"Expected a regular file, not a symlink: {path}")
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise RuntimeError(f"Cannot read {path}: {exc}") from exc


def _target(release, port) -> dict:
    if not isinstance(release, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", release):
        raise RuntimeError("Invalid release ID: use 1-128 letters, digits, dots, underscores or "
                           "hyphens, starting with a letter or digit")
    if type(port) is not int or not 1 <= port <= 65535:
        raise RuntimeError("Expected a candidate port from 1 to 65535")
    return {"release": release, "port": port}


def _revision(value) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip() and value.isprintable()


def _state(root: Path) -> dict:
    _directory(root)
    path = root / _STATE
    empty: dict = {"current": None, "previous": None, "history": []}
    state = _read(path, missing=empty)
    if state is empty:
        return empty
    # Never invoke the hook using unchecked state, even during compensation.
    try:
        events = state["history"]
        if not isinstance(events, list) or not events:
            raise ValueError("expected a nonempty history")
        previous = current = None
        for event in events:
            target = _target(event["release"], event["port"])
            if current and target["port"] == current["port"]:
                raise ValueError("same port on consecutive switches")
            if event["revision"] is not None and not _revision(event["revision"]):
                raise ValueError("invalid revision")
            if event["action"] == "rollback":
                if target != previous or event["revision"] is None:
                    raise ValueError("invalid rollback")
            elif event["action"] != "activate":
                raise ValueError("unknown action")
            datetime.fromisoformat(event["at"])
            previous, current = current, target
        if state["current"] != current or state["previous"] != previous:
            raise ValueError("current/previous disagree with history")
    except (KeyError, TypeError, ValueError, RuntimeError) as exc:
        raise RuntimeError(f"Invalid release state in {path}: {exc}") from exc
    return {"current": current, "previous": previous, "history": events}


def _save(root: Path, state: dict) -> None:
    path = root / _STATE
    temp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=root,
                                       prefix=f".{_STATE}.", delete=False)
    try:
        with temp:
            json.dump(state, temp, indent=2)
            temp.write("\n")
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, path)
    except BaseException:
        Path(temp.name).unlink(missing_ok=True)
        raise


def _check_release(root: Path, release: str, revision: str | None, action: str) -> None:
    directory = root / "releases" / release
    _directory(directory.parent)
    _directory(directory)
    path = directory / "release.json"
    manifest = _read(path)
    if not _revision(revision):
        raise RuntimeError(f"Provide the current schema revision to {action} {release}")
    accepted = manifest.get("accepted_revisions") if isinstance(manifest, dict) else None
    if not isinstance(accepted, list) or not accepted or not all(map(_revision, accepted)):
        raise RuntimeError(f"Expected a nonempty list of accepted_revisions strings in {path}")
    if revision not in accepted:
        raise RuntimeError(f"Release {release} does not accept schema revision {revision!r}; "
                           f"check {path}. No database changes were made.")


def _ready(port: int, path: str) -> None:
    if (not isinstance(path, str) or not path.startswith("/") or path.startswith("//")
            or "\\" in path or "#" in path
            or not all(33 <= ord(c) < 127 for c in path)):
        raise RuntimeError("Expected a local HTTP health path such as /health")
    # A direct connection neither follows redirects nor consults HTTP_PROXY.
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=_HEALTH_TIMEOUT)
    try:
        conn.request("GET", path, headers={"Connection": "close"})
        with conn.getresponse() as response:
            if not 200 <= response.status < 300:
                raise RuntimeError(f"HTTP {response.status}, expected 2xx")
    except (OSError, http.client.HTTPException, RuntimeError) as exc:
        raise RuntimeError(f"Readiness failed at http://127.0.0.1:{port}{path}: {exc}") from exc
    finally:
        conn.close()


def _run_hook(hook: Path, target: dict) -> None:
    try:
        subprocess.run([str(hook), target["release"], str(target["port"])],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       timeout=_HOOK_TIMEOUT, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Proxy hook {hook} failed for {target['release']} "
                           f"on port {target['port']}: {exc}") from exc


def check_schema(root: Path, release: str, revision: str) -> None:
    _check_release(root, release, revision, "migrate")


def preview(root, release, port, health_path, hook, revision):
    _preflight(root, _state(root), "activate", _target(release, port), health_path, hook, revision)


def _preflight(root: Path, state: dict, action: str, target: dict, health_path: str,
               hook: Path, revision: str | None) -> None:
    current = state["current"]
    if current and current["port"] == target["port"]:
        raise RuntimeError(f"Port {target['port']} is already active for {current['release']}; "
                           "start the candidate on a different port")
    release = target["release"]
    _check_release(root, release, revision, action)
    if (hook.is_symlink() or not hook.is_file() or not os.access(hook, os.X_OK)
            or (os.name == "nt" and hook.suffix.lower() != ".exe")):
        raise RuntimeError(f"Expected an executable proxy hook file, not a symlink: {hook}")
    _ready(target["port"], health_path)


def _switch(root: Path, state: dict, action: str, target: dict, health_path: str,
            hook: Path, revision: str | None) -> str:
    hook = hook.absolute()  # Never search PATH for a bare hook filename.
    _preflight(root, state, action, target, health_path, hook, revision)
    current = state["current"]
    release = target["release"]
    event = {**target, "action": action, "revision": revision,
             "at": datetime.now(timezone.utc).isoformat()}
    new_state = {"current": target, "previous": current, "history": [*state["history"], event]}
    try:
        _run_hook(hook, target)
        try:
            _save(root, new_state)
        except Exception as exc:
            raise RuntimeError(f"Cannot write {root / _STATE}: {exc}") from exc
    except RuntimeError as exc:
        # A nonzero exit or timeout doesn't mean the proxy was left untouched.
        if not current:
            raise RuntimeError(f"{exc}; no previous target, verify proxy traffic manually") from exc
        try:
            _run_hook(hook, current)
        except RuntimeError as restore:
            raise RuntimeError(f"{exc}; restore failed: {restore}; "
                               "verify proxy traffic manually") from exc
        raise RuntimeError(f"{exc}; restored traffic to {current['release']} "
                           f"on port {current['port']}") from exc
    return release


def activate(root: Path, release: str, port: int, health_path: str, hook: Path,
             revision: str | None) -> str:
    """Check a prepared candidate, switch traffic and return its release ID."""
    return _switch(root, _state(root), "activate", _target(release, port), health_path,
                   hook, revision)


def rollback(root: Path, health_path: str, hook: Path, revision: str | None) -> str:
    """Reactivate the previous target only if it accepts the live schema revision."""
    state = _state(root)
    if not state["previous"]:
        raise RuntimeError("No previous release to roll back to")
    return _switch(root, state, "rollback", state["previous"], health_path, hook, revision)


def history(root: Path) -> list[dict]:
    """Return committed switches, oldest first."""
    return _state(root)["history"]
