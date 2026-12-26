# CLI, discovery and configuration

The Python `sunstrike` executable manages a local stack. The native server
of the same name in a CMake build accepts broker flags, not subcommands.
`sunstrike-cli` is the separate client in the full wheel. If PATH is
ambiguous use `python -m sunstrike.dev` in the selected environment.

```sh
sunstrike dev
sunstrike dev --reload --no-frontend
sunstrike dev app.main:app --app-dir backend --frontend web --workers 2
npm --prefix web run build
sunstrike serve app.main:app --app-dir backend --frontend web/dist
```

Stop a running stack before starting another on its ports. `dev` starts
Uvicorn, the broker, Studio and optionally project-local Vite. `serve`
mounts a built public SPA through FastAPI. Node is needed for Vite or a
frontend build, not for serving dist. Neither command deploys a public site.

## Discovery

Without a positional `module:attribute`, Sunstrike reads
`[tool.fastapi].entrypoint` in the current `pyproject.toml`, then if unset
looks under `.`, `backend`, `src` and `backend/src` for `main.py`, `app.py`,
`app/main.py`, `api.py` or `api/main.py`. It parses top-level assignments
without importing the project. It recognises conventional FastAPI instances
and `app = create_app()`, not arbitrary factories or re-exports. Multiple
matches require an explicit choice. The repository demo is a fallback.

Frontend discovery only runs with no positional app. It checks `frontend`,
`web`, `client` and the current directory for a package.json declaring
Vite in dependencies or devDependencies. In `serve` it uses that project's
`dist`. Specify both app and frontend when overriding detection.
In dev, Vite proxy rules such as `/api`, `/api/` and `^/api/` follow the
selected backend port and keep their rewrite options. Put more specific
rules before the general proxy. Serve does not run Vite rewrites.

## Options

| Option | Meaning |
| --- | --- |
| `--app-dir DIR` | Import root for an explicit app, not a change of working directory. |
| `--port N` | FastAPI on 127.0.0.1:8000 by default. |
| `--broker-port N` | Loopback TCP, default 6380. |
| `--dashboard-port N`, `--no-dashboard` | Studio on 8080 or disabled. |
| `--workers N` | Positive Uvicorn process count, default 1. Not queue workers. |
| `--startup-timeout SECONDS` | Positive integer, default 30 per phase: broker READY, then HTTP listeners. Also bounds each replacement. |
| `--restart-limit N` | Attempts per managed service after startup, default 5. Set 0 to disable. |
| `--binary PATH` | Native broker executable. Overrides `SUNSTRIKE_BINARY`. |
| `--data-dir DIR` | Dedicated persistence directory, one process at a time. Off by default. |
| `--max-bytes N` | Logical budget, 0 for unlimited. LRU can evict KV, not queued jobs. Not an RSS cap. |
| `--frontend DIR` | Vite project in dev, built public directory with index.html in serve. |
| `--api-prefix PATH` | Default `/api`. Vite proxy boundary or SPA fallback exclusion. Requires a frontend. Does not rename routes. |
| `--reload` | Dev only. One HTTP worker, Python reload. |
| `--no-frontend` | Dev only. Disable Vite; incompatible with `--frontend`. |
| `--frontend-port N` | Dev only. Vite port, default 5173. |

Use distinct ports or `0` for automatic allocation; read the printed addresses.
FastAPI workers get `SUNSTRIKE_PORT` and, on Unix, a private temporary
`SUNSTRIKE_SOCKET` preferred by AsyncBroker. External workers must be told
the actual TCP port. `SUNSTRIKE_DASHBOARD` overrides the Studio server script.
The launcher sets `SUNSTRIKE_ASGI_APP`, `SUNSTRIKE_DIST` and
`SUNSTRIKE_API_PREFIX` internally for serve. Only use trusted project code,
executables and frontend builds.

```sh
sunstrike-cli --port 6380 PING
sunstrike-cli STATS
sunstrike-cli HELP
```

No arguments opens an interactive session. `sunstrike docs commands` covers
wire replies, persistence, memory and protocol limits.

## Recovery and readiness

```sh
sunstrike dev --data-dir ./sunstrike-data --workers 2
# In a second terminal:
sunstrike doctor
sunstrike doctor --health-path /health --json
```

After initial readiness, a managed broker, Uvicorn, Studio or Vite process
that exits is restarted independently on its original address. Backoff starts
at 1 second, doubles to a maximum of 30 seconds and resets after 60 seconds
of continuous readiness. Initial startup errors and intentional shutdown do
not trigger retries. Restarting Uvicorn runs application startup again.
External job workers and the supervisor itself need separate supervision.

After retries run out, Uvicorn failure stops the stack with a nonzero status.
Other exhausted services remain offline until you restart the stack. With
`--restart-limit 0` any non-broker exit stops the stack. An unavailable
broker bypasses caching, not direct storage or queue calls. A new in-memory
broker starts **empty**. Use a dedicated `--data-dir` from the first launch
for journal recovery. Fix missing storage or restore a backup rather than
switching to a fresh directory. Clients must reconnect after disconnects;
do not blindly retry writes. There is no cross-host failover.

`doctor` checks only loopback, in parallel with a two-second deadline per
service. Pass the printed `--port`, `--broker-port`, `--dashboard-port`
if non-default, or `--no-dashboard` to omit Studio. Add `--frontend-port 5173`
to include Vite. Broker PING and STATS report connectivity and persistence.
The default app check accepts HTTP 2xx through 4xx on HEAD / (including
404 and 405); it tests responsiveness, not business readiness. For a strict
check, supply a read-only `--health-path` returning 2xx on GET. Studio and
Vite must return 2xx on GET /. No redirects are followed. Exit status is 0
when all selected checks pass, 1 on failure. JSON includes `ok` and `checks`.
Diagnostics do not terminate a live but slow process.

## Offline docs and project instructions

`sunstrike docs` lists topics. `sunstrike docs queues` prints one topic.
`sunstrike docs --all` gives a single Markdown manual. `--json` returns
`name`, `version` and `topics` (slug to title). When `api` is in the
selection, `signatures` maps qualified names to the signature, `async`
flag and short summary. With a topic or `--all`, `content` maps slugs
to Markdown. `--path` prints the local manual directory
or a JSON object with `path` if combined with `--json`.

From the intended project root:

```sh
sunstrike init --ai --dry-run
sunstrike init --ai
```

The first command previews paths without creating anything. The second
adds a marked Sunstrike section to AGENTS.md, CLAUDE.md and
.github/copilot-instructions.md. Only edit your own instructions outside
that section. Existing .cursor/rules/sunstrike.mdc and
.agents/skills/sunstrike/SKILL.md are not replaced. Review the diff and
check your tool's support for local instructions. Installation alone
never edits your project. No agent, cloud service or MCP server is started.
Use UTF-8 for shared instructions. If a target is a symlink or the
Sunstrike markers are malformed, review the file before retrying.
