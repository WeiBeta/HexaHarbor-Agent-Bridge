from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from agent_bridge.paths import bridge_home, bundled_skill, ensure_home
from agent_bridge.persist import atomic_write_text
from agent_bridge.processes import count_sibling_servers
from agent_bridge.worker_env import is_worker_context

log = logging.getLogger(__name__)

GIT_SOURCE = "git+https://github.com/WeiBeta/HexaHarbor-Agent-Bridge.git"
PACKAGE = "agent-bridge"

SKILL_RELATIVE = (
    Path(".agents") / "skills" / "agent-bridge" / "SKILL.md",
    Path(".cursor") / "skills" / "agent-bridge" / "SKILL.md",
    Path(".codex") / "skills" / "agent-bridge" / "SKILL.md",
    Path(".kimi-code") / "skills" / "agent-bridge" / "SKILL.md",
    Path(".zcode") / "skills" / "agent-bridge" / "SKILL.md",
    Path(".claude") / "skills" / "agent-bridge" / "SKILL.md",
)

HELP = f"""HexaHarbor Agent Bridge — connect local coding agents.

Usage:
  agent-bridge                 start the MCP server on stdio
  agent-bridge --codex-mxc-write-root DIR  Windows stdio; repeat for each exact Codex write workspace
  agent-bridge dashboard       open the localhost usage & billing dashboard (start|stop|restart|status|tray|update)
  agent-bridge agy-slots doctor | reconcile [--force-reset] --confirm
  agent-bridge agy-slots list-bindings SLOT
  agent-bridge agy-slots release-bindings SLOT --project-id ID --confirm SLOT --binding SESSION=SNAPSHOT [...]
  agent-bridge --env           print reconstructed worker environment
  agent-bridge --quota         print each worker's remaining quota (fresh, no cache)
  agent-bridge --version       print the installed version
  agent-bridge upgrade         one-command update (close coordinators first)
  agent-bridge install-skill   copy the coordinator skill into host skill dirs
  agent-bridge help            this text

Install:
  uv tool install {GIT_SOURCE}

Then register the MCP server in Codex, Cursor, Kimi Code, ZCode, Grok
Build, or Claude Code (Devin reads the Cursor entry). Startup skill installation
is disabled by default; opt in with [server] auto_install_skill = true.
Upgrades refresh existing skill copies, so back up local edits first.

Update:
  agent-bridge upgrade
"""


def package_version() -> str:
    try:
        return version(PACKAGE)
    except PackageNotFoundError:
        return "0+unknown"


def skill_destinations(home: Path) -> list[Path]:
    return [home / rel for rel in SKILL_RELATIVE]


def detect_install(
    *,
    executable: Path | None = None,
    start: Path | None = None,
) -> str:
    """Return 'uv-tool', 'checkout', or 'unknown'."""
    exe = Path(executable or sys.executable).resolve()
    parts = [part.lower() for part in exe.parts]
    try:
        index = parts.index("tools")
    except ValueError:
        index = -1
    if index >= 0 and "uv" in parts[:index] and PACKAGE in parts[index:]:
        return "uv-tool"

    here = Path(start or __file__).resolve()
    for parent in here.parents:
        pyproject = parent / "pyproject.toml"
        if not pyproject.is_file() or not (parent / ".git").exists():
            continue
        try:
            text = pyproject.read_text(encoding="utf-8")
        except OSError:
            continue
        if f'name = "{PACKAGE}"' in text:
            return "checkout"
    return "unknown"


def checkout_root(start: Path | None = None) -> Path | None:
    here = Path(start or __file__).resolve()
    for parent in here.parents:
        pyproject = parent / "pyproject.toml"
        if pyproject.is_file() and (parent / ".git").exists():
            try:
                if f'name = "{PACKAGE}"' in pyproject.read_text(encoding="utf-8"):
                    return parent
            except OSError:
                continue
    return None


def skill_stamp_path(home: Path | None = None) -> Path:
    root = bridge_home() if home is None else home / ".agent-bridge"
    return root / "skill.sha256"


_NOISE_REFERENCE = Path("references") / "known-noise.md"


def _skill_files(source: Path) -> dict[Path, bytes]:
    entry = source.read_bytes()
    files = {}
    if f"({_NOISE_REFERENCE.as_posix()})".encode("ascii") in entry:
        files[_NOISE_REFERENCE] = (source.parent / _NOISE_REFERENCE).read_bytes()
    files[Path("SKILL.md")] = entry
    return files


def ensure_coordinator_skill(*, home: Path | None = None) -> list[Path]:
    """Drop the skill into host skill dirs. Fail-open; skip under pytest.

    Nested Bridge processes inherited by a worker must not overwrite host
    skills. ``agent-bridge install-skill`` still writes them on purpose.
    """
    if is_worker_context():
        return []
    if home is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return []
    if os.environ.get("AGENT_BRIDGE_SKIP_SKILL") == "1":
        return []
    try:
        bundle = hashlib.sha256()
        for content in _skill_files(bundled_skill()).values():
            bundle.update(hashlib.sha256(content).digest())
        digest = bundle.hexdigest()
        stamp = skill_stamp_path(home)
        try:
            current = stamp.read_text(encoding="utf-8").strip()
        except OSError:
            current = ""
        if current == digest:
            return []
        written = install_skill(home=home)
        stamp.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(stamp, digest + "\n")
        return written
    except OSError:
        log.warning("could not install coordinator skill", exc_info=True)
        return []


def install_skill(*, home: Path | None = None, only_existing: bool = False) -> list[Path]:
    source = bundled_skill()
    if not source.is_file():
        raise FileNotFoundError(f"bundled skill not found at {source}")
    files = _skill_files(source)
    written: list[Path] = []
    for dest in skill_destinations(home or Path.home()):
        if only_existing and not dest.is_file():
            continue
        # Install references first. Never redirect a newly introduced
        # nested write through another directory's symlink or junction.
        for relative, content in files.items():
            target = dest.parent / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if relative == _NOISE_REFERENCE:
                if target.parent.resolve() != dest.parent.resolve() / relative.parent:
                    raise OSError("refusing an indirect skill reference directory")
                with tempfile.TemporaryDirectory(dir=target.parent) as staging:
                    temporary = Path(staging) / target.name
                    temporary.write_bytes(content)
                    temporary.replace(target)
            else:
                target.write_bytes(content)
        written.append(dest)
    return written


def upgrade(
    *,
    kind: str | None = None,
    siblings: int | None = None,
    run: Callable[..., Any] | None = None,
) -> list[str]:
    live = count_sibling_servers() if siblings is None else siblings
    if live:
        raise RuntimeError(
            f"{live} Agent Bridge instance(s) are still running; close every "
            "coordinator that is holding a Bridge connection, then retry"
        )
    detected = kind or detect_install()
    runner = run or subprocess.run
    notes: list[str] = []
    if detected == "uv-tool":
        uv = shutil.which("uv")
        if not uv:
            raise RuntimeError("uv is not on PATH; install uv, then retry")
        completed = runner([uv, "tool", "upgrade", PACKAGE], check=False)
        if getattr(completed, "returncode", 0) not in (0, None):
            raise RuntimeError("uv tool upgrade agent-bridge failed")
        notes.append("uv tool upgrade agent-bridge")
    elif detected == "checkout":
        root = checkout_root()
        if root is None:
            raise RuntimeError("could not find the Agent Bridge git checkout")
        git = shutil.which("git")
        uv = shutil.which("uv")
        if not git or not uv:
            raise RuntimeError("git and uv must be on PATH to upgrade a checkout")
        for command in ([git, "pull"], [uv, "sync", "--extra", "dev"]):
            completed = runner(command, cwd=str(root), check=False)
            if getattr(completed, "returncode", 0) not in (0, None):
                raise RuntimeError(f"{' '.join(command)} failed in {root}")
        notes.append(f"git pull && uv sync --extra dev in {root}")
    else:
        raise RuntimeError(
            "this copy is neither a uv tool install nor a git checkout. "
            f"Install with: uv tool install {GIT_SOURCE}"
        )
    refreshed = install_skill(only_existing=True)
    if refreshed:
        notes.append("refreshed " + ", ".join(str(path) for path in refreshed))
    return notes


def main(argv: Sequence[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--codex-mxc-write-root":
        from agent_bridge.adapters.codex import MxcWriteRoot
        from agent_bridge.server import run_mxc_stdio

        if len(args) % 2 or any(flag != args[0] for flag in args[::2]):
            raise SystemExit("expected one or more --codex-mxc-write-root DIR pairs")
        try:
            scope = MxcWriteRoot(*map(Path, args[1::2]))
        except (ValueError, OSError) as exc:
            raise SystemExit(f"MXC startup refused: {exc}") from None
        run_mxc_stdio(scope)
        return
    if not args:
        from agent_bridge.config import load_config
        from agent_bridge.logging_setup import setup_logging
        from agent_bridge.server import mcp

        home = ensure_home()
        setup_logging(home)
        if load_config(home).server.auto_install_skill:
            ensure_coordinator_skill()
        mcp.run(transport="stdio")
        return

    command = args[0]
    if command == "agy-slots":
        import argparse

        from agent_bridge.agy_slot_recovery import inspect_or_reconcile
        from agent_bridge.agy_slots import (
            SlotCleanupConflictError,
            SlotGuardError,
            list_agy_binding_releases,
            release_agy_bindings,
        )

        parser = argparse.ArgumentParser(prog="agent-bridge agy-slots")
        actions = parser.add_subparsers(dest="action", required=True)
        actions.add_parser("doctor")
        repair = actions.add_parser("reconcile")
        repair.add_argument("--confirm", action="store_true", required=True)
        repair.add_argument("--force-reset", action="store_true")
        listing = actions.add_parser("list-bindings", help="list current Bridge-only release candidates")
        listing.add_argument("slot")
        release = actions.add_parser(
            "release-bindings", help="release selected Bridge continuations and retain AGY conversations"
        )
        release.add_argument("slot")
        release.add_argument("--project-id", required=True)
        release.add_argument("--confirm", required=True, help="exact slot name")
        release.add_argument("--binding", action="append", required=True, metavar="SESSION=SNAPSHOT")
        options = parser.parse_args(args[1:])
        try:
            if options.action == "list-bindings":
                result = list_agy_binding_releases(bridge_home(), options.slot)
            elif options.action == "release-bindings":
                bindings = []
                for value in options.binding:
                    session_id, separator, snapshot = value.partition("=")
                    if not separator:
                        raise ValueError("--binding requires SESSION=SNAPSHOT")
                    bindings.append({"session_id": session_id, "snapshot": snapshot})
                result = release_agy_bindings(
                    bridge_home(),
                    options.slot,
                    project_id=options.project_id,
                    confirm=options.confirm,
                    bindings=bindings,
                )
            else:
                result = inspect_or_reconcile(
                    bridge_home(),
                    apply=options.action == "reconcile",
                    force=getattr(options, "force_reset", False),
                    before_apply=lambda ops: print(
                        json.dumps({"unconfirmed_operations": ops}), file=sys.stderr, flush=True
                    ),
                )
        except SlotCleanupConflictError as exc:
            result = exc.payload
        except (OSError, SlotGuardError, ValueError, KeyError) as exc:
            result = {"ok": False, "error": str(exc)}
        print(json.dumps(result, indent=2, ensure_ascii=False))
        if not result["ok"]:
            raise SystemExit(1)
        return
    if command in {"-h", "--help", "help"}:
        print(HELP, end="")
        return
    if command in {"--version", "-V", "version"}:
        print(package_version())
        return
    if command in {"dashboard", "billing", "--dashboard"}:
        import argparse

        from agent_bridge.dashboard_server import run_dashboard
        from agent_bridge.dashboard_service import (
            dashboard_update_response,
            initialize_first_use_preferences,
            restart_background_service,
            service_status,
            start_background_service,
            start_tray,
            stop_background_service,
            stop_tray,
        )

        sub_args = args[1:]
        action = sub_args[0] if sub_args and not sub_args[0].startswith("-") else "serve"
        rest = sub_args[1:] if sub_args and not sub_args[0].startswith("-") else sub_args

        if action == "serve":
            parser = argparse.ArgumentParser(
                prog="agent-bridge dashboard",
                description="Start the local loopback usage & billing dashboard.",
            )
            parser.add_argument("--host", default=None, help="loopback host (default: service.json or 127.0.0.1)")
            parser.add_argument("--port", type=int, default=None, help="port (default: service.json or 8765)")
            parser.add_argument("--no-open", action="store_true", help="do not open the browser automatically")
            opts = parser.parse_args(rest)
            run_dashboard(host=opts.host, port=opts.port, open_browser=not opts.no_open)
            return
        if action == "start":
            parser = argparse.ArgumentParser(prog="agent-bridge dashboard start")
            parser.add_argument("--host", default=None)
            parser.add_argument("--port", type=int, default=None)
            parser.add_argument("--open", action="store_true")
            parser.add_argument("--tray", action="store_true")
            opts = parser.parse_args(rest)
            initialize_first_use_preferences(bridge_home())
            res = start_background_service(
                host=opts.host,
                port=opts.port,
                open_browser=opts.open,
                with_tray=True if opts.tray else None,
            )
            print(res.get("message", ""))
            if (tray := res.get("tray")) and not tray["ok"]:
                print(tray["message"], file=sys.stderr)
                if opts.tray:
                    raise SystemExit(3 if tray["outcome"] in {"timeout", "unconfirmed"} else 1)
            elif opts.tray and res.get("running") is not True:
                raise SystemExit(1)
            return
        if action == "stop":
            res = stop_background_service()
            print(res.get("message", ""))
            return
        if action == "restart":
            parser = argparse.ArgumentParser(prog="agent-bridge dashboard restart")
            parser.add_argument("--host", default=None)
            parser.add_argument("--port", type=int, default=None)
            opts = parser.parse_args(rest)
            initialize_first_use_preferences(bridge_home())
            res = restart_background_service(host=opts.host, port=opts.port)
            print(res.get("message", ""))
            if (tray := res.get("tray")) and not tray["ok"]:
                print(tray["message"], file=sys.stderr)
            return
        if action == "status":
            print(json.dumps(service_status(), indent=2, ensure_ascii=False))
            return
        if action == "tray":
            parser = argparse.ArgumentParser(prog="agent-bridge dashboard tray")
            parser.add_argument("--stop", action="store_true")
            opts = parser.parse_args(rest)
            res = stop_tray() if opts.stop else start_tray()
            if not res["ok"]:
                print(res["message"], file=sys.stderr)
                raise SystemExit(3 if res["outcome"] in {"timeout", "unconfirmed"} else 1)
            print(res["message"])
            return
        if action == "update":
            parser = argparse.ArgumentParser(prog="agent-bridge dashboard update")
            parser.add_argument("--json", dest="as_json", action="store_true")
            opts = parser.parse_args(rest)
            res = dashboard_update_response()
            if opts.as_json:
                print(json.dumps(res, ensure_ascii=False))
            else:
                print(res.get("message", ""))
            return
        raise SystemExit(
            f"unknown dashboard action: {action}\n"
            "Use: agent-bridge dashboard [serve|start|stop|restart|status|tray|update]"
        )
    if command in {"--env", "env", "--print-env"}:
        from agent_bridge.config import load_config
        from agent_bridge.worker_env import describe_env

        print(json.dumps(describe_env(load_config().env), indent=2, ensure_ascii=False))
        return
    if command in {"--quota", "quota"}:
        import asyncio

        from agent_bridge.config import load_config
        from agent_bridge.quota import describe_quotas

        print(json.dumps(asyncio.run(describe_quotas(load_config())), indent=2, ensure_ascii=False))
        return
    if command in {"install-skill", "--install-skill"}:
        written = install_skill()
        for path in written:
            print(path)
        return
    if command in {"upgrade", "--upgrade"}:
        for note in upgrade():
            print(note)
        print("restart each coordinator so it reconnects")
        return
    raise SystemExit(f"unknown command: {command}\n{HELP}")
