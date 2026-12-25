from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from agent_bridge.diagnostics import redact_diagnostic
from agent_bridge.processes import resolve_command

log = logging.getLogger(__name__)

REQUIRED_EXEC_FLAGS = (
    "--json",
    "--ignore-user-config",
    "--approve-for-me",
    "--skip-git-repo-check",
    "--thread-source",
)
AUTH_STORE_OVERRIDE = 'cli_auth_credentials_store="auto"'
THREAD_SOURCE = "subagent"
_HELP_TIMEOUT_SEC = 15.0
_capability_cache: dict[tuple[str, int, int], str | None] = {}


def default_codex_home(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    raw = str(source.get("CODEX_HOME", "")).strip()
    if raw:
        return Path(raw)
    return Path.home() / ".codex"


def local_app_data(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    raw = str(source.get("LOCALAPPDATA", "")).strip()
    if raw:
        return Path(raw)
    return Path.home() / "AppData" / "Local"


def _walk_cli_path(value: Any) -> str | None:
    if isinstance(value, dict):
        for key, nested in value.items():
            if key == "CODEX_CLI_PATH" and isinstance(nested, str) and nested.strip():
                return nested.strip()
            found = _walk_cli_path(nested)
            if found:
                return found
    return None


def read_codex_cli_path(home: Path | None = None, env: Mapping[str, str] | None = None) -> str | None:
    source = os.environ if env is None else env
    explicit = str(source.get("CODEX_CLI_PATH", "")).strip()
    if explicit:
        return explicit
    config = (home or default_codex_home(source)) / "config.toml"
    try:
        raw = tomllib.loads(config.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return _walk_cli_path(raw)


def _codex_exe_name() -> str:
    return "codex.exe" if os.name == "nt" else "codex"


def desktop_codex_binaries(env: Mapping[str, str] | None = None) -> list[Path]:
    root = local_app_data(env) / "OpenAI" / "Codex" / "bin"
    if not root.is_dir():
        return []
    found: list[Path] = []
    exe_name = _codex_exe_name()
    try:
        children = list(root.iterdir())
    except OSError:
        return []
    for child in children:
        try:
            if child.is_dir():
                candidate = child / exe_name
                if candidate.is_file():
                    found.append(candidate)
        except OSError:
            continue
    root_exe = root / exe_name
    try:
        if root_exe.is_file():
            found.append(root_exe)
    except OSError:
        pass
    found.sort(key=lambda path: path.stat().st_mtime if path.exists() else 0, reverse=True)
    return found


def _run_text(args: list[str], timeout: float = _HELP_TIMEOUT_SEC) -> str:
    try:
        completed = subprocess.run(
            args,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    out = (completed.stdout or b"").decode("utf-8", errors="replace")
    err = (completed.stderr or b"").decode("utf-8", errors="replace")
    return (out or err).strip()


def looks_like_codex_version(text: str) -> bool:
    return "codex" in text.lower()


def _identity(path: Path) -> tuple[str, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (str(path), int(stat.st_mtime_ns), int(stat.st_size))


def exec_help_problem(help_text: str) -> str | None:
    missing = [flag for flag in REQUIRED_EXEC_FLAGS if flag not in help_text]
    if missing:
        return "exec lacks " + ", ".join(missing)
    return None


_exec_flags: dict[tuple[str, int, int], frozenset[str]] = {}


def exec_supports(command: list[str], flag: str) -> bool:
    key = _identity(Path(command[0]))
    return key is not None and flag in _exec_flags.get(key, frozenset())


def codex_command_problem(command: list[str]) -> str | None:
    if not command:
        return "empty command"
    exe = Path(command[0])
    key = _identity(exe)
    if key and key in _capability_cache:
        return _capability_cache[key]
    version = _run_text([command[0], "--version"])
    if not looks_like_codex_version(version):
        problem = f"{command[0]} is not a Codex CLI"
        if key:
            _capability_cache[key] = problem
        return problem
    help_text = _run_text([command[0], "exec", "--help"])
    if key:
        _exec_flags[key] = frozenset(re.findall(r"--[a-z][a-z-]+", help_text))
    help_problem = exec_help_problem(help_text)
    if help_problem:
        help_problem = f"{command[0]} {help_problem}"
    if key:
        _capability_cache[key] = help_problem
    return help_problem


def discovered_codex_commands(env: Mapping[str, str] | None = None) -> list[list[str]]:
    found: list[list[str]] = []
    seen: set[str] = set()

    def add(raw: str | Path | None) -> None:
        if not raw:
            return
        path = Path(raw)
        try:
            if not path.is_file():
                return
            resolved = str(path.resolve())
        except OSError:
            return
        if resolved in seen:
            return
        seen.add(resolved)
        found.append([resolved])

    add(read_codex_cli_path(env=env))
    for binary in desktop_codex_binaries(env):
        add(binary)
    return found


def resolve_codex_command(
    command: list[str],
    fallbacks: list[list[str]] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    extra: Sequence[list[str]] | None = None,
) -> list[str]:
    discovered = list(extra) if extra is not None else discovered_codex_commands(env)
    pinned: list[list[str]] = []
    if command and Path(command[0]).is_file():
        pinned.append(list(command))
    return resolve_command(
        command or ["codex"],
        fallbacks,
        extra=[*pinned, *discovered],
        validate=codex_command_problem,
    )


def codex_effort(effort: str | None) -> str | None:
    if effort in {None, "low", "medium", "high", "xhigh", "max"}:
        return effort
    if effort == "off":
        return "none"
    return None


def yolo_requested(session_meta: Mapping[str, Any] | None) -> bool:
    if not session_meta:
        return False
    value = session_meta.get("yolo")
    return value is True or value == "true" or value == 1


def gateway_overrides(path: Path | None = None, env: Mapping[str, str] | None = None) -> list[str]:
    """Copy only the three supported, non-authentication TOML values."""
    path = path or default_codex_home(env) / "opencodex.config.toml"
    if not path.is_absolute():
        raise ValueError("codex_gateway_path must be absolute")
    try:
        with path.open("rb") as stream:
            source = tomllib.load(stream)
    except (OSError, ValueError):
        raise ValueError("cannot read Codex gateway settings") from None
    result = []
    for key in ("openai_base_url", "model_catalog_json", "service_tier"):
        if key not in source:
            continue
        value = source[key]
        if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
            raise ValueError(f"invalid gateway field: {key}")
        if key == "openai_base_url":
            try:
                url = urlsplit(value)
                _ = url.port
                valid = (
                    url.scheme in {"http", "https"}
                    and url.hostname
                    and url.username is None
                    and not (url.query or url.fragment)
                )
            except ValueError:
                valid = False
            if not valid:
                raise ValueError("invalid gateway URL")
        if key == "model_catalog_json":
            value = str((path.parent / value).resolve())
        if key == "service_tier" and not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", value):
            raise ValueError("invalid gateway service tier")
        result.append(f"{key}={json.dumps(value, ensure_ascii=False)}")
    return result


def _codex_thread_key(value: object) -> str | None:
    # Match uuid::Uuid::parse_str. Python's UUID also accepts misplaced hyphens
    # and braces, which Codex treats as a title lookup (and may start afresh).
    if not isinstance(value, str):
        return None
    if re.fullmatch("[0-9a-fA-F]{32}", value):
        return value.lower()
    value = value[1:-1] if value.startswith("{") and value.endswith("}") else value.removeprefix("urn:uuid:")
    if re.fullmatch("[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value):
        return value.replace("-", "").lower()
    return None


def build_codex_exec_argv(
    command: list[str],
    *,
    cwd: str,
    model: str | None = None,
    effort: str | None = None,
    resume_id: str | None = None,
    yolo: bool = False,
    config_overrides: Sequence[str] = (),
    readonly: bool = False,
    no_subagents: bool = False,
) -> list[str]:
    cmd = [
        *command,
        "exec",
        "--json",
        "--ignore-user-config",
        "-c",
        AUTH_STORE_OVERRIDE,
    ]
    if resume_id is not None:
        if _codex_thread_key(resume_id) is None:
            raise ValueError("invalid Codex resume ID: a thread UUID is required")
        if any(arg.split("=", 1)[0] in {"--subagents", "--no-subagents"} for arg in command[1:]):
            raise ValueError("Codex resume does not accept fresh-only subagent flags in the launcher")
    elif no_subagents:
        cmd.append("--no-subagents")
    if readonly:
        if any(
            arg.split("=", 1)[0]
            in {
                "--yolo",
                "--dangerously-bypass-approvals-and-sandbox",
                "--approve-for-me",
                "-c",
                "--config",
                "--sandbox",
                "-s",
            }
            for arg in command[1:]
        ):
            raise ValueError("readonly does not allow permission overrides in the launcher")
        cmd += ["--sandbox", "read-only"]
    elif yolo:
        cmd.append("--yolo")
    else:
        cmd.append("--approve-for-me")
    cmd += [
        "--skip-git-repo-check",
        "--thread-source",
        THREAD_SOURCE,
        "-C",
        cwd,
    ]
    for item in config_overrides:
        if readonly:
            # Do not let arbitrary TOML (including quoted/dotted keys) select
            # another permissions profile, review policy or sandbox on resume.
            try:
                parsed = tomllib.loads(item)
            except ValueError:
                raise ValueError("invalid Codex override in readonly mode") from None
            if len(parsed) != 1 or not set(parsed) <= {
                "openai_base_url",
                "model_catalog_json",
                "service_tier",
                "model_provider",
                "model_providers",
                "model_reasoning_effort",
                "model_reasoning_summary",
                "model_verbosity",
            }:
                raise ValueError("unsupported config override in readonly mode")
        # Earlier than the task's -m / effort -c so per-dispatch values win.
        cmd += ["-c", item]
    if model:
        cmd += ["-m", model]
    mapped = codex_effort(effort)
    if mapped:
        cmd += ["-c", f'model_reasoning_effort="{mapped}"']
    if no_subagents:
        # The launch flag maps to agents.enabled but is illegal on resume.
        # Pin its equivalent even for older threads. V2 takes precedence over
        # both forms, so turn it off after the caller's overrides on every turn.
        if resume_id is not None:
            cmd += ["-c", "agents.enabled=false"]
        cmd += ["-c", "features.multi_agent_v2=false"]
    if readonly:
        # resume inherits the parent exec options. Reassert the same policy
        # after all -c arguments so it also wins over the session defaults.
        cmd += ["-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"']
        if os.name == "nt":
            cmd += ["-c", 'windows.sandbox="mxc"']
    if resume_id is not None:
        cmd += ["resume", resume_id]
    cmd.append("-")
    return cmd


class CodexTurnState:
    def __init__(self) -> None:
        self.thread_id: str | None = None
        self.thread_conflict = False
        self.agent_messages: list[str] = []
        self.files: set[str] = set()
        self.usage: dict[str, Any] = {}
        self.turn_completed = False
        self.turn_failed = False
        self.errors: list[str] = []
        self.pending_commands: set[str] = set()
        self.finished_commands: set[str] = set()
        self.failed_commands = 0
        self.last_exit: int | None = None
        self.output_clipped = False
        self.issues: set[str] = set()

    def command_event(self, event_type: str, item: dict[str, Any]) -> None:
        """Only protocol evidence, never command strings, tool output or agent prose."""
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id.strip():
            self.issues.add("command missing item id")
            return
        if item_id in self.finished_commands:
            self.issues.add("command event after completion")
            return
        if event_type == "item.started":
            if item.get("exit_code") is not None or item.get("status") not in (None, "in_progress"):
                self.issues.add("command began with a terminal outcome")
            if item_id in self.pending_commands:
                self.issues.add("repeated command start")
            self.pending_commands.add(item_id)
            return
        # Some CLI streams only contain the completion. It cannot close any
        # *other* command that was observed starting.
        self.pending_commands.discard(item_id)
        self.finished_commands.add(item_id)
        code = item.get("exit_code")
        self.last_exit = code if type(code) is int else None
        status = item.get("status")
        if (
            self.last_exit is None
            or self.last_exit == -1
            or item.get("error")
            or status in ("error", "declined", "denied")
        ):
            self.issues.add("command launch or execution not confirmed")
        elif status not in (None, "completed", "failed") or (
            status is not None and (status == "failed") != (self.last_exit != 0)
        ):
            self.issues.add("inconsistent command completion")
        if self.last_exit != 0 or status == "failed" or item.get("error"):
            self.failed_commands += 1
        if item.get("output_truncated") is True or item.get("truncated") is True:
            self.output_clipped = True

    @property
    def text(self) -> str:
        return self.agent_messages[-1] if self.agent_messages else ""

    @property
    def error(self) -> str | None:
        return self.errors[-1] if self.errors else None


def finalize_codex_turn(
    state: CodexTurnState,
    *,
    cancelled: bool = False,
    returncode: int | None = 0,
    stderr: str | None = None,
    loop_error: str | None = None,
    stderr_clipped: bool = False,
) -> tuple[str, str | None, list[str]]:
    """Map Codex JSONL plus process status onto Bridge stop_reason.

    Codex can emit a top-level ``error`` event and keep running
    (``will_retry``). ``turn.failed`` is the hard failure; ``turn.completed``
    wins even if an ``error`` arrived earlier.
    """
    if cancelled:
        return "cancelled", None, []
    warnings: list[str] = []
    # The inbox shows the last three warnings. Keep retry history in the
    # full receipt, ahead of the command summary, clipping and partial body.
    if returncode not in (0, None) and not loop_error:
        warnings.append(f"codex exited with code {returncode}")
    if state.turn_completed and not state.turn_failed:
        warnings.extend(redact_diagnostic(err) for err in state.errors)
    if state.pending_commands:
        warnings.append("Codex command execution did not close")
    if state.turn_completed and state.turn_failed:
        warnings.append("Conflicting Codex turn outcomes")
    warnings.extend(sorted(state.issues))
    if stderr_clipped and not state.output_clipped:
        warnings.append("Codex stderr was clipped or interrupted")
    if state.finished_commands or state.pending_commands:
        warnings.append(
            f"Codex commands: total={len(state.finished_commands) + len(state.pending_commands)}, "
            f"failed={state.failed_commands}, pending={len(state.pending_commands)}, "
            f"last_exit={state.last_exit if state.last_exit is not None else 'unknown'}"
        )
    if state.output_clipped:
        clipped = "Codex reported truncated command output; check the deliverable independently"
        if stderr_clipped:
            clipped += ". Codex stderr was clipped or interrupted"
        warnings.append(clipped)
    if state.thread_conflict:
        return "needs_verification", "Codex thread identity mismatch; verify before retrying", warnings
    if loop_error:
        return "tool_loop_aborted", loop_error, warnings
    if state.turn_failed:
        return "error", redact_diagnostic(state.error or "codex turn failed"), warnings
    if state.turn_completed:
        if state.issues or state.pending_commands or returncode != 0:
            return "needs_verification", "Codex completion is inconsistent; verify the result before retrying", warnings
        # File-only handoffs and tool-only turns can legitimately have no prose.
        if not state.text.strip():
            warnings.append("Codex completed without a final agent message")
        return "end_turn", None, warnings
    if state.errors:
        return "error", redact_diagnostic(state.error or "codex turn failed"), warnings
    if state.issues or state.pending_commands:
        return "needs_verification", "Codex stream incomplete; verify the result before retrying", warnings
    # Codex stderr is raw worker output (may echo env secrets it read);
    # sanitize before it becomes the task's error text.
    stderr_error = redact_diagnostic((stderr or "").strip())
    if stderr_error:
        return "error", stderr_error, warnings
    error = (
        f"codex exit {returncode}"
        if returncode not in (0, None)
        else "codex produced no turn.completed"
    )
    return "error", error, warnings


def _error_message(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    if isinstance(value, dict):
        message = value.get("message")
        if isinstance(message, str) and message.strip():
            return message
    return None


def apply_codex_event(state: CodexTurnState, obj: Mapping[str, Any]) -> None:
    if state.thread_conflict:
        return
    event_type = str(obj.get("type") or "")
    if event_type == "thread.started":
        thread_id = obj.get("thread_id")
        if state.thread_id is None:
            # Keep the original spelling, including opaque IDs from legacy
            # workers. Only UUIDs can be used for a subsequent native resume.
            if isinstance(thread_id, str) and thread_id.strip():
                state.thread_id = thread_id
        else:
            echoed = _codex_thread_key(thread_id)
            if echoed is None or echoed != _codex_thread_key(state.thread_id):
                state.thread_conflict = True
        return
    if (state.turn_completed or state.turn_failed) and event_type in {
        "turn.started",
        "turn.completed",
        "turn.failed",
        "item.started",
        "item.completed",
        "error",
    }:
        state.issues.add("Codex event after terminal turn")
    if event_type in {"item.started", "item.completed"}:
        item = obj.get("item")
        if not isinstance(item, dict):
            state.issues.add("invalid Codex item frame")
            return
        item_type = str(item.get("type") or "")
        if item_type == "command_execution":
            state.command_event(event_type, item)
            return
        if event_type == "item.started":
            return
        if item_type == "agent_message":
            text = item.get("text")
            if isinstance(text, str):
                state.agent_messages.append(text)
            else:
                state.issues.add("invalid Codex agent message")
            return
        if item_type == "file_change":
            for change in item.get("changes") or []:
                if isinstance(change, dict):
                    path = change.get("path")
                    if isinstance(path, str) and path:
                        state.files.add(path)
        return
    if event_type == "turn.completed":
        state.turn_completed = True
        usage = obj.get("usage")
        if isinstance(usage, dict):
            state.usage = dict(usage)
        return
    if event_type == "turn.failed":
        state.turn_failed = True
        failed_message = _error_message(obj.get("error")) or "turn.failed"
        state.errors.append(failed_message)
        return
    if event_type == "error":
        message = _error_message(obj.get("message")) or _error_message(obj.get("error"))
        if message:
            state.errors.append(message)
