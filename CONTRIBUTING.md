# Contributing

[中文](CONTRIBUTING.zh-CN.md)

## Setup

This is the source checkout. End users install with `uv tool install git+https://github.com/WeiBeta/HexaHarbor-Agent-Bridge.git` and do not need this repo.

```powershell
uv sync --locked --extra dev
uv run --no-sync ruff check .
uv run --no-sync mypy
uv run --no-sync pytest
```

CI runs each command in its own step on Windows and Ubuntu so the first failed command identifies the failing check.

The Windows tray lifecycle tests in `tests/test_dashboard_service.py` use temporary homes and simulated processes. `dashboard tray` exits with 0 for a confirmed state, 3 when a start or stop times out or remains unconfirmed, and 1 for failure. A service settings PUT acknowledges the saved preferences with `ok`. Its `tray` result reports the outcome of the requested runtime change. A timeout can be followed by a later state change. The service status sets `tray_pid_check_failed` if Bridge encounters an error checking the recorded tray PID.

Live coordinator drills use a local `lab/` folder (not in git). Run `uv run --no-sync python scripts/setup_lab.py`, then open that folder in the host — not the repo root and not `tests/`.

## Adding a worker

Connecting a new agent CLI has its own process: [skills/add-worker/SKILL.md](skills/add-worker/SKILL.md). A plain ACP CLI usually needs no code at all — just a block in `~/.agent-bridge/agents.toml`. Read it before opening a PR that touches the adapters.

## Adding a coordinator

Proving a new host can drive existing workers over MCP is a different process: [skills/add-coordinator/SKILL.md](skills/add-coordinator/SKILL.md). That skill does not add adapters or worker entries. Read it before claiming Codex, Cursor, Kimi Code, ZCode, Grok Build, or Claude Code support is complete.

## Pull requests

- Keep changes focused.
- Add or update tests when behavior changes.
- Do not commit secrets, `.env`, machine-local `~/.agent-bridge/agents.toml`, or personal paths.
- Do not put API keys in issues or commit messages.

## License

By contributing you agree the work is released under the [AGPL-3.0-only license](LICENSE), retaining applicable upstream notices in [NOTICE.md](NOTICE.md).
