# Working on Sunstrike

Sunstrike is a local broker and FastAPI stack for trusted environments. Keep the
broker and Studio private. Neither provides authentication or TLS.

## Using Sunstrike

Install the team's wheel in a virtual environment, or run `python -m pip install .`
from this checkout. Use `sunstrike docs` for the installed manual and
`sunstrike docs api --json` to check signatures before proposing an integration.
Preview project setup with `sunstrike init --ai --dry-run` before writing files.

- Run `sunstrike dev` from the application root. For an explicit app and Vite
  project use `sunstrike dev main:app --frontend frontend`. For a built SPA,
  run `sunstrike serve main:app --frontend frontend/dist`.
- Attach `Sunstrike(app)` before registering routes. Cache only public, read-only
  GETs. Repeat the same request and inspect `X-Sunstrike-Cache` and Studio.
- Run queue consumers separately. `--workers` scales Uvicorn, not job handlers.
  Jobs can repeat. Default broker state disappears on shutdown.

## Changing this repository

- Follow requests through `src/protocol.cpp`, `src/commands.cpp` and
  `src/broker.cpp`. Check `include/sunstrike/` for the public C++ contract and
  `src/journal.cpp` for recovery implications.
- Python clients, FastAPI and CLI live in `sdk/python/sunstrike/`. Check
  `sdk/typescript/` for Node consumers and `dashboard/` for Studio. For command
  changes, compare wire replies, client behaviour, tests and `docs/commands.md`.
- Update affected manual topics and examples alongside behaviour changes.
  Edit the source skill in `skills/sunstrike/SKILL.md`, not a packaged copy.
- Run `python docs/generate.py` with Python 3.12 after changing public APIs,
  versions, the skill, `docs/commands.md` or `sdk/python/sunstrike/manual/`.
  Do not hand-edit generated indexes, `llms-full.txt`, `api.md`, `api.json`
  or the packaged copies of `SKILL.md` and `commands.md`.
- Check `python docs/generate.py --check`, `python tests/ai_init.py` and
  `python tests/manual.py`. The last test needs the native build and test
  extras below. `tests/installed.py` requires a fresh full wheel installation.

Build and test the native broker and clients from the repository root:

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --parallel
ctest --test-dir build --output-on-failure
```

For Python development, activate a virtual environment and run
`python -m pip install -e 'sdk/python[fastapi,test]'`. Run the relevant scripts
with Python: `tests/fastapi_integration.py`, `tests/dev_stack.py`,
`tests/assets.py` or `tests/spa.py`. For `tests/fullstack.py`, first install
and build `examples/frontend` with `npm ci` and `npm run build` there.
For Node SDK changes, build and run `npm test` in `sdk/typescript` with the
native broker built.
