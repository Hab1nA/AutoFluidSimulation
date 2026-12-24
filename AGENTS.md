# AutoFluid Agent Guide

Use this file as the repository entry point. Keep it short; load the
language-specific instruction files before changing source code.

## Copilot CLI Workers

When Codex delegates work to Copilot CLI, use the installed
`copilot-orchestrator` workflow and the user wrapper:

```powershell
& "$HOME\.copilot\codex-worker.ps1" -Repo "<repo>" -Prompt "<task>" -Agent codex-investigator
```

Available local agents:

- `codex-investigator`: read-only investigation and code-path mapping.
- `codex-implementer`: scoped edits; use only with `-AllowWrite`.
- `codex-reviewer`: read-only diff or change review.

Use `login:true` for Codex shell calls that launch Copilot so the PowerShell
profile provides the active `mimo-v2.5-pro` provider settings. Do not pass
`--effort` directly for this model.

## Environment

Use the project virtual environment for Python:

`C:\Users\XKZ\Documents\VSCode Projects\AutoFluidSimulation\.venv\Scripts\python.exe`

Common commands:

- Tests: `.venv\Scripts\python.exe -m pytest`
- Pip: `.venv\Scripts\python.exe -m pip`
- Mypy: `.venv\Scripts\python.exe -m mypy`
- Ruff: `.venv\Scripts\python.exe -m ruff`

Avoid bare `python`; it may resolve to the wrong interpreter.

## Server File Policy

Tracked source changes are local-first. Edit tracked files in this Windows
checkout, then use the normal commit-triggered server sync.

Direct server edits are only for `.gitignore`-ignored runtime or environment
files such as local `.env`, secrets, logs, caches, and deployment state.

## Instruction Routing

- Python: `.github/instructions/python.instructions.md`
- Rust: `.github/instructions/rust.instructions.md`
- C#: `.github/instructions/csharp.instructions.md`
- Review prompts:
  - `.github/prompts/review-python.prompt.md`
  - `.github/prompts/review-rust.prompt.md`
  - `.github/prompts/review-csharp.prompt.md`

Load each relevant instruction file for the files being changed. For mixed
tasks, keep edits scoped by language and do not mix idioms or syntax across
Python, Rust, and C# files.

## Architecture Snapshot

Control-plane architecture (implemented in v4.0.0, single source of truth):
`docs/architecture-redesign.md`; deployment guide: `deploy/README.md`.

Main layers:

- Control plane (Python asyncio): `autofluid/` (`core/`, `store/`, `orchestrator/`,
  `api/`, `agent/`, `adapters/`, `cli.py`).
- Preserved domain adapters: `executor/sw_executor.py`, `engine/sc_process_pool.py`,
  `executor/spaceclaim_transit.py`, `executor/remote_scripts/`, `bridge/SpaceClaimBridge/`,
  `utils/excel_reader.py`, `utils/logger.py`.
- Rust TUI client (pure HTTP + SSE): `autofluid-tui/`.

Shared contracts:

- Daemon API: FastAPI under `/api/v1` (REST + SSE `/events` + `/blobs/{sha256}` +
  agent WebSocket `/agent/v1`); default listen `127.0.0.1:8787` (config `[daemon].listen`).
- `autofluid_config.toml` is the single config source, parsed only by
  `autofluid/core/config.py`; workers/agents receive paths/params via `register_ack`.
- `agent` auth uses per-worker tokens (`AUTOFLUID_AGENT_TOKEN_<ID>` or config); HTTP
  uses `Authorization: Bearer`.
- Job lifecycle: `pending/running/succeeded/failed/cancelled` with the transition table
  in `autofluid/core/models.py`; only `SQLiteStore`/:class:`Orchestrator` may write status.
- C# `ExitCode` changes must stay compatible with Python `SCProcessPool`.

## Quality Gates

Run the smallest relevant gate after changes:

- Python: `.venv\Scripts\python.exe -m ruff check .`,
  `.venv\Scripts\python.exe -m mypy .`,
  `.venv\Scripts\python.exe -m pytest tests/`
- Rust, from `autofluid-tui/`: `cargo check`,
  `cargo clippy -- -D warnings`, `cargo fmt --check`, `cargo test`
- C#, from `bridge/SpaceClaimBridge/`: `compile.bat` or `compile_noref.bat`

If a gate cannot be run, state why and run the best narrower check available.

## Reviews

When asked to review, use the matching review prompt, report findings first,
order by severity, and include file/line references. Report cross-language
contract issues explicitly.

## Commit Messages

Use Chinese commit messages:

`<type>: <description>`

Allowed types: `feat`, `fix`, `refactor`, `perf`, `docs`, `chore`, `test`,
`style`.

Keep the description concise and no longer than 72 characters.
