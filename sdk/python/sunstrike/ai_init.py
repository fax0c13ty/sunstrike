"""Install project-local Sunstrike instructions for coding assistants."""

import re
import stat
import tempfile
from pathlib import Path


_SKILL = Path(__file__).with_name("manual") / "SKILL.md"
_START = b"<!-- sunstrike:start -->"
_END = b"<!-- sunstrike:end -->"
_GUIDE = b"""## Sunstrike

- Check `sunstrike docs` before coding. Use `sunstrike docs --json` for structured
  output or `sunstrike docs --all` for the full manual. Do not invent APIs.
- Read `sunstrike docs cache` before enabling caching. Never put private or
  user-specific responses in a shared cache.
- Run job workers in separate processes from the web application."""


def _merge(path: Path, data: bytes) -> bytes:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError(f"Expected UTF-8 instructions in {path}; file left unchanged") from exc
    if b"\0" in data:
        raise RuntimeError(f"Not a text file: {path}")
    ending = re.search(rb"\r\n?|\n", data)
    newline = ending.group() if ending else b"\n"
    block = b"\n".join((_START, _GUIDE, _END)).replace(b"\n", newline)
    markers = [line for line in data.splitlines() if re.search(rb"<!--\s*sunstrike\s*:", line, re.I)]
    if not markers:
        if data:
            data += newline if data.endswith((b"\r", b"\n")) else newline * 2
        return data + block + newline
    if markers != [_START, _END]:
        raise RuntimeError(f"Malformed Sunstrike markers in {path}; repair them before retrying")
    return data.partition(_START)[0] + block + data.partition(_END)[2]


def init_ai(root: Path, *, dry_run: bool = False) -> None:
    """Print the plan and, unless previewing, install instructions in root."""
    if root.is_symlink():
        raise RuntimeError(f"Refusing symlink: {root}")
    if not root.is_dir():
        raise RuntimeError(f"Not a project directory: {root}")

    targets = {
        "AGENTS.md": None,
        "CLAUDE.md": None,
        ".github/copilot-instructions.md": None,
        ".cursor/rules/sunstrike.mdc": b"---\nalwaysApply: true\n---\n\n" + _GUIDE + b"\n",
        ".agents/skills/sunstrike/SKILL.md": _SKILL.read_bytes(),
    }
    changes = []
    for name, template in targets.items():
        path = root / name
        candidate = root
        for part in Path(name).parts:
            candidate /= part
            if candidate.is_symlink() or (hasattr(candidate, "is_junction") and candidate.is_junction()):
                raise RuntimeError(f"Refusing symlink: {candidate}")
            if candidate != path and candidate.exists() and not candidate.is_dir():
                raise RuntimeError(f"Not a directory: {candidate}")
        old = None
        if path.exists():
            if not path.is_file():
                raise RuntimeError(f"Not a regular file: {path}")
            old = path.read_bytes()
        new = _merge(path, old or b"") if template is None else template
        if old == new:
            action = "unchanged"
        elif old is not None and template is not None:
            action = "skip existing"
        else:
            action = "create" if old is None else "update"
            changes.append((path, old, new))
        print(f"{'dry-run: ' if dry_run else ''}{action} {name}")

    if dry_run:
        return
    for path, old, new in changes:
        path.parent.mkdir(parents=True, exist_ok=True)
        if old is None:
            with path.open("xb") as stream:
                stream.write(new)
            continue
        # Never truncate a shared instructions file, even on a failed write.
        with tempfile.TemporaryDirectory(dir=path.parent) as staging:
            candidate_path = Path(staging) / path.name
            candidate_path.write_bytes(new)
            candidate_path.chmod(stat.S_IMODE(path.stat().st_mode))
            if path.is_symlink() or path.read_bytes() != old:
                raise RuntimeError(f"{path} changed during setup; review it and retry")
            candidate_path.replace(path)
