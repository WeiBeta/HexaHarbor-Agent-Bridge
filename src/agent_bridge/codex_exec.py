from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from agent_bridge.codex_store import StoreCodex
from agent_bridge.diagnostics import mxc_drives_candidate, pwsh_launch, redact_diagnostic
from agent_bridge.models import CodexCommandIssue, CodexCommandSummary, CodexFinalAnswer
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
_HELP_REAP_TIMEOUT_SEC = 2.0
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


def _store_probe(binding: StoreCodex, *args: str) -> str:
    exe = binding.executable
    with binding.guard(exe):
        try:
            child = subprocess.Popen(
                [exe, *args],
                executable=exe,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            raise FileNotFoundError(f"Codex Store capability probe failed: {exc}; reload Bridge") from exc
    try:
        out, err = child.communicate(timeout=_HELP_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        log.warning("Codex Store capability probe timed out before collecting output")
        with contextlib.suppress(OSError):
            child.kill()
        try:
            child.communicate(timeout=_HELP_REAP_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            log.warning("Codex Store capability probe output pipes did not close after termination")
            # On Windows communicate's daemon readers own the pipes until EOF.
            # Closing their file objects from this thread can itself block on
            # a descendant that inherited the write ends.
            if sys.platform != "win32":
                for stream in (child.stdout, child.stderr):
                    if stream is not None:
                        stream.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=_HELP_REAP_TIMEOUT_SEC)
        return ""
    return (out or err or b"").decode("utf-8", errors="replace").strip() if child.returncode == 0 else ""


def store_command(binding: StoreCodex) -> list[str]:
    """Resolve only the pinned image, never the ordinary path/mtime caches."""
    if binding.flags is not None:
        binding.verify()
    else:
        if not looks_like_codex_version(_store_probe(binding, "--version")):
            raise FileNotFoundError("Codex Store CLI version unavailable")
        help_text = _store_probe(binding, "exec", "--help")
        if problem := exec_help_problem(help_text):
            raise FileNotFoundError(f"Codex Store {problem}")
        binding.flags = frozenset(re.findall(r"--[a-z][a-z-]+", help_text))
    return [binding.executable]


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


def gateway_overrides(
    path: Path | None = None, env: Mapping[str, str] | None = None, *, loopback_only: bool = False
) -> list[str]:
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
                    and (not loopback_only or ipaddress.ip_address(url.hostname).is_loopback)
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
    if loopback_only and "openai_base_url" not in source:
        raise ValueError("MXC requires an explicit loopback gateway")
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
    mxc_write: bool = False,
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
    if mxc_write:
        if os.name != "nt" or readonly or yolo or len(command) != 1 or not no_subagents:
            raise ValueError("MXC trial requires a Windows-only, single executable restricted launcher")
        if model and model.startswith("-"):
            raise ValueError("invalid MXC trial model")
        cmd += ["--sandbox", "workspace-write", "--web-search", "disabled"]
    elif readonly:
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
    projected: set[str] = set()
    for item in config_overrides:
        if readonly or mxc_write:
            mode = "MXC workspace-write" if mxc_write else "readonly"
            # Do not let arbitrary TOML (including quoted/dotted keys) select
            # another permissions profile, review policy or sandbox on resume.
            try:
                parsed = tomllib.loads(item)
            except ValueError:
                raise ValueError(f"invalid Codex override in {mode} mode") from None
            if mxc_write:
                if len(parsed) != 1 or not set(parsed) <= {"openai_base_url", "model_catalog_json", "service_tier"}:
                    raise ValueError("MXC accepts only gateway overrides")
                if projected.intersection(parsed) or any(type(value) is not str for value in parsed.values()):
                    raise ValueError("invalid or duplicate MXC gateway setting")
                projected.update(parsed)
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
                raise ValueError(f"unsupported config override in {mode} mode")
        # Earlier than the task's -m / effort -c so per-dispatch values win.
        cmd += ["-c", item]
    if mxc_write and "openai_base_url" not in projected:
        raise ValueError("MXC requires an explicit gateway")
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
    if mxc_write:
        # exec/resume accept the legacy sandbox mode, not sandbox's :workspace profile.
        # The launcher owns ticket-specific temporary storage inside cwd.
        cmd += [
            "-c",
            'sandbox_mode="workspace-write"',
            "-c",
            'approval_policy="never"',
            "-c",
            'windows.sandbox="mxc"',
            "-c",
            "sandbox_workspace_write.writable_roots=[]",
            "-c",
            "sandbox_workspace_write.network_access=false",
            "-c",
            "sandbox_workspace_write.exclude_tmpdir_env_var=true",
            "-c",
            "sandbox_workspace_write.exclude_slash_tmp=true",
        ]
    elif readonly:
        # resume inherits the parent exec options. Reassert the same policy
        # after all -c arguments so it also wins over the session defaults.
        cmd += ["-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"']
        if os.name == "nt":
            cmd += ["-c", 'windows.sandbox="mxc"']
    if resume_id is not None:
        cmd += ["resume", resume_id]
    cmd.append("-")
    return cmd


_SOURCE_ITEM_BUDGET = 4096


def _safe_exit(value: object) -> int | None:
    return value if type(value) is int and -(2**31) <= value < 2**32 else None


def _clipped(frame: Mapping[str, Any]) -> bool:
    return bool(
        frame.get("truncated")
        or frame.get("text_truncated")
        or frame.get("output_truncated")
        or frame.get("status") == "truncated"
        or frame.get("finish_reason") in ("length", "max_tokens", "max_output_tokens")
    )


def _unfinished(frame: Mapping[str, Any]) -> bool:
    return bool(
        frame.get("incomplete")
        or frame.get("complete") is False
        or frame.get("completed") is False
        or frame.get("status") in ("interrupted", "incomplete", "cancelled")
    )


def _clean_noise_item(event: str, frame: Mapping[str, Any], item: dict[str, Any]) -> bool:
    """A successful turn can still contain failed tools. Inspect protocol evidence only."""
    kind = item.get("type")
    statuses = ("completed",) if event == "item.completed" else ("started", "in_progress")
    if kind in ("file_change", "mcp_tool_call", "collab_tool_call") and item.get("status") not in statuses:
        return False
    if any(
        layer.get("error") is not None
        or layer.get("status") not in (None, *statuses)
        or _clipped(layer)
        or _unfinished(layer)
        for layer in (frame, item)
    ):
        return False
    if kind == "collab_tool_call":
        agents = item.get("agents_states", {})
        return isinstance(agents, dict) and all(
            isinstance(agent, dict) and agent.get("status") in ("pending_init", "running", "completed", "shutdown")
            for agent in agents.values()
        )
    return kind != "error" and not (kind == "sub_agent_activity" and item.get("kind") == "interrupted")


def _matches_item(frame: Mapping[str, Any], item: dict[str, Any]) -> bool:
    return all(
        layer.get("item_id", item.get("id")) == item.get("id")
        and layer.get("item_type", item.get("type")) == item.get("type")
        for layer in (frame, item)
    )


def _message_consistent(event: str, frame: Mapping[str, Any], item: dict[str, Any]) -> bool:
    """An inner completion can never override contrary evidence in its envelope."""
    if frame.get("phase", item.get("phase")) != item.get("phase"):
        return False
    statuses = (None, "completed") if event == "item.completed" else (None, "started", "in_progress")
    return all(
        not _clipped(layer)
        and not _unfinished(layer)
        and not layer.get("error")
        and layer.get("role") in (None, "assistant")
        and layer.get("status") in statuses
        for layer in (frame, item)
    )


def _command_consistent(frame: Mapping[str, Any], item: dict[str, Any]) -> bool:
    # A clipped command's output is distinct from an interrupted completion.
    # Never merge the two layers to invent an exit or a deciding authority.
    if frame.get("status", item.get("status")) != item.get("status"):
        return False
    if "exit_code" in frame and (
        type(frame["exit_code"]) is not type(item.get("exit_code")) or frame["exit_code"] != item.get("exit_code")
    ):
        return False
    return not frame.get("error") and not any(
        _unfinished(row) or row.get("truncated") or row.get("text_truncated") for row in (frame, item)
    )


def _command_issue(item: dict[str, Any], event_index: int) -> CodexCommandIssue:
    """Distinguish only what the command completion itself reports."""
    code = _safe_exit(item.get("exit_code"))
    status = item.get("status")
    if item.get("exit_code") is not None and code is None:
        return CodexCommandIssue(event_index=event_index, kind="unknown", exit_code=None)
    if status in ("declined", "denied") and code in (None, -1):
        return CodexCommandIssue(event_index=event_index, kind="reported_denial", exit_code=code)
    if code not in (None, -1) and not item.get("error"):
        if code != 0 and status in (None, "failed"):
            return CodexCommandIssue(event_index=event_index, kind="nonzero_exit", exit_code=code)
        if status in ("failed", "completed", "declined", "denied"):
            return CodexCommandIssue(event_index=event_index, kind="inconsistent", exit_code=code)
    return CodexCommandIssue(event_index=event_index, kind="unknown", exit_code=code)


# Only this complete CLI frame sequence can contribute empty-turn evidence.
# Even this sequence does not identify a provider status or prove no side effects.
_EMPTY_FAILURE_FRAMES = ("thread.started", "turn.started", "turn.failed")


class CodexTurnState:
    def __init__(self) -> None:
        self.thread_id: str | None = None
        self.thread_conflict = False
        self.event_index = 0
        self.empty_failure_shape = True
        self.thread_started = False
        self.turn_started = False
        self.turn_id: str | None = None
        self.multiple_turns = False
        self.frame_loss = False
        self.duplicate_keys = False
        self.source_incomplete = False
        self.open_items: dict[str, tuple[str, str | None]] = {}
        self.closed_ids: set[str] = set()
        self.final_item: tuple[int, str, int] | None = None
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
        # One issue per tracked item, plus the first anonymous frame. A later
        # collision can withdraw evidence without losing independent failures.
        self.command_issues: dict[str, CodexCommandIssue] = {}
        self.command_incomplete = False
        # Alias conflicts can precede an otherwise ordinary command completion.
        self.disputed_ids: set[str] | None = set()
        # Only tracked, unresolved starts need an attribution flag.
        self.unbound_starts: set[str] = set()
        self.command_clipped = False
        self.noise_disqualified = False
        self.drive_noise_candidates = 0
        self.noise_launches: dict[str, bytes | None] = {}
        self.last_exit_id: str | None = None

    @property
    def clean_completion(self) -> bool:
        """Narrow evidence gate for telemetry, never a substitute for finalize_codex_turn."""
        return bool(
            self.turn_completed
            and not self.turn_failed
            and not self.noise_disqualified
            and not self.thread_conflict
            and not self.issues
            and not self.errors
            and self.thread_started
            and self.turn_started
            and not self.multiple_turns
            and not self.frame_loss
            and not self.source_incomplete
            and not self.open_items
            and not self.command_incomplete
            and not self.failed_commands
            and not self.command_clipped
            and not self.output_clipped
            and not self.duplicate_keys
            and not self.command_issues
        )

    @property
    def in_turn(self) -> bool:
        return bool(
            self.turn_started
            and self.thread_started
            and self.thread_id
            and not self.turn_completed
            and not self.turn_failed
        )

    def empty_failure_exit(self, returncode: int | None) -> int | None:
        if (
            self.empty_failure_shape
            and self.event_index == len(_EMPTY_FAILURE_FRAMES)
            and self.turn_failed
            and not self.thread_conflict
            and not self.multiple_turns
            and not self.duplicate_keys
            and not self.source_incomplete
            and not self.frame_loss
            and not self.issues
            and _codex_thread_key(self.thread_id) is not None
            and type(returncode) is int
            and returncode > 0
        ):
            return returncode
        return None

    def matches_thread(self, echoed: object) -> bool:
        if not self.thread_id:
            return False
        key = _codex_thread_key(echoed)
        return (key is not None and key == _codex_thread_key(self.thread_id)) or echoed == self.thread_id

    def decode_object(self, pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        # Keep the existing JSON parser's last-key semantics for the legacy
        # aggregate, but don't certify a source through a duplicate JSON key.
        frame = dict(pairs)
        if len(pairs) != len(frame):
            self.duplicate_keys = True
            self.frame_loss = True
        return frame

    def _withdraw_command(self, key: str) -> None:
        if key in self.finished_commands or key in self.pending_commands:
            self.command_incomplete = True
            self.command_issues.pop(key, None)
            if self.last_exit_id == key:
                self.last_exit_id = None

    def dispute_item(self, frame: Mapping[str, Any], item: dict[str, Any]) -> None:
        """Reject all conflicting aliases without redefining the legacy item or its outcome."""
        if "command_execution" in (item.get("type"), item.get("item_type"), frame.get("item_type")):
            self.command_incomplete = True
        for key in (item.get("id"), item.get("item_id"), frame.get("item_id")):
            if not isinstance(key, str) or not key.strip() or len(key) > 64:
                continue
            self._withdraw_command(key)
            if self.disputed_ids is not None:
                self.disputed_ids.add(key)
                if len(self.disputed_ids) > _SOURCE_ITEM_BUDGET:
                    self.disputed_ids = None  # Fail closed for new evidence, not for independent past observations.

    def observe_item(self, event: str, item: dict[str, Any]) -> bool:
        """Track ownership per ticket even when the final-answer locator is already lost."""
        key = item.get("id")
        # Only these two kinds produce locators or command diagnostics.
        kind = item.get("type")
        if kind not in ("agent_message", "command_execution"):
            kind = "other"
        is_message = kind == "agent_message"
        if not isinstance(key, str) or not key.strip() or len(key) > 64:
            if is_message:
                self.source_incomplete = True
            return False
        start = self.open_items.pop(key, None)
        tracked = len(self.closed_ids) + len(self.open_items)
        if start is None and key not in self.closed_ids and tracked >= _SOURCE_ITEM_BUDGET:
            self.source_incomplete = True
            return False
        phase = item.get("phase") if is_message else None
        if event == "item.started":
            compatible = start is None and phase in (None, "commentary", "final_answer")
        else:
            compatible = start is None or (start[0] == kind and start[1] in (None, phase))
        if key in self.closed_ids or not compatible:
            self.source_incomplete = True
            self.closed_ids.add(key)
            self._withdraw_command(key)
            return False
        if event == "item.started":
            self.open_items[key] = (kind, phase)
        else:
            self.closed_ids.add(key)
        return True

    def observe_message(self, item: dict[str, Any], text: str) -> None:
        if not self.in_turn or item.get("phase") not in ("commentary", "final_answer"):
            self.source_incomplete = True
        if item.get("phase") != "final_answer":
            return
        key = item.get("id")
        if (
            self.final_item is not None
            or not isinstance(key, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key)
            or redact_diagnostic(key) != key
            or not text.strip()
        ):
            self.source_incomplete = True
            return
        self.final_item = self.event_index, key, len(self.agent_messages)

    def final_source(self, task_id: str, session_id: str, aggregate: str) -> CodexFinalAnswer | None:
        """Address an explicit completed frame in this task's aggregate, without copying its body."""
        if (
            not self.final_item
            or self.thread_conflict
            or self.frame_loss
            or self.source_incomplete
            or any(kind == "agent_message" for kind, _ in self.open_items.values())
        ):
            return None
        event, item_id, index = self.final_item
        start = sum(len(self.agent_messages[i]) + 2 for i in range(index))
        size = len(self.agent_messages[index])
        if not aggregate.startswith(self.agent_messages[index], start):
            return None
        return CodexFinalAnswer(
            task_id=task_id,
            session_id=session_id,
            event_index=event,
            item_id=item_id,
            result_offset=start,
            chars=size,
            result_sha256=CodexFinalAnswer.digest(aggregate),
            sha256=CodexFinalAnswer.digest(aggregate, start, start + size),
        )

    def command_summary(self, task_id: str, session_id: str) -> CodexCommandSummary | None:
        if self.thread_conflict or self.multiple_turns or self.duplicate_keys:
            return None
        if not (self.finished_commands or self.pending_commands or self.command_incomplete):
            return None
        # Derive observations after item ownership has settled: a repeated ID
        # can invalidate an earlier completion, including the first denial.
        issues = self.command_issues.values()
        incomplete = self.command_incomplete or self.frame_loss or bool(self.pending_commands)
        denials = [issue.event_index for issue in issues if issue.kind == "reported_denial"]
        return CodexCommandSummary(
            task_id=task_id,
            session_id=session_id,
            total=len(self.finished_commands) + len(self.pending_commands),
            failed=self.failed_commands,
            pending=len(self.pending_commands),
            last_exit=_safe_exit(self.last_exit) if self.last_exit_id is not None else None,
            first_failure=next(iter(self.command_issues.values()), None),
            first_identified=next((issue for issue in self.command_issues.values() if issue.kind != "unknown"), None),
            incomplete=incomplete,
            nonzero_exit=None if incomplete else sum(issue.kind == "nonzero_exit" for issue in issues),
            reported_denial=None if incomplete else len(denials),
            first_denial_event=denials[0] if denials else None,
            pre_launch_error="unknown",
            output_truncated=self.command_clipped,
        )

    def _invalid_command(self, reason: str, *, key: str | None = None) -> None:
        self.issues.add(reason)
        self.command_incomplete = True
        if key is not None:
            issue = CodexCommandIssue(event_index=self.event_index, kind="unknown", exit_code=None)
            self.command_issues.setdefault(key, issue)

    def command_event(
        self, event_type: str, frame: Mapping[str, Any], item: dict[str, Any], *, bound: bool, owns_id: bool
    ) -> None:
        """Only protocol evidence, never command strings, tool output or agent prose."""
        self.command_clipped |= _clipped(frame) or _clipped(item)
        bound = bound and _command_consistent(frame, item)
        if event_type == "item.completed":
            self.last_exit_id = None
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id.strip():
            self._invalid_command("command missing item id", key="" if bound else None)
            return
        bound = bound and owns_id and self.disputed_ids is not None and item_id not in self.disputed_ids
        if not bound:
            self.command_incomplete = True
        if item_id in self.finished_commands:
            self._invalid_command("command event after completion")
            return
        if event_type == "item.started":
            if item.get("exit_code") is not None or item.get("status") not in (None, "in_progress"):
                self._invalid_command("command began with a terminal outcome", key=item_id if bound else None)
                bound = False
            if item_id in self.pending_commands:
                self._invalid_command("repeated command start")
                bound = False
            if not bound and item_id in self.open_items:
                self.unbound_starts.add(item_id)
            if item_id in self.open_items:
                self.noise_launches[item_id] = pwsh_launch(item.get("command"))
            self.pending_commands.add(item_id)
            return
        # Some CLI streams only contain the completion. It cannot close any
        # *other* command that was observed starting.
        self.pending_commands.discard(item_id)
        self.finished_commands.add(item_id)
        if bound and item_id not in self.unbound_starts:
            self.last_exit_id = item_id
        self.unbound_starts.discard(item_id)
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
        if (
            self.last_exit_id
            and self.last_exit == 0
            and frame.get("command", item.get("command")) == item.get("command")
            and frame.get("aggregated_output", item.get("aggregated_output")) == item.get("aggregated_output")
            and status == "completed"
            and not any(
                _clipped(layer) or layer.get("output_clipped") or layer.get("stderr") or layer.get("error")
                for layer in (frame, item)
            )
            and mxc_drives_candidate(item.get("command"), item.get("aggregated_output"))
            and (item_id not in self.noise_launches or self.noise_launches[item_id] == pwsh_launch(item.get("command")))
        ):
            self.drive_noise_candidates += 1
        self.noise_launches.pop(item_id, None)
        if self.last_exit_id and (self.last_exit != 0 or status not in (None, "completed") or item.get("error")):
            issue = _command_issue(item, self.event_index)
            if issue.kind in ("unknown", "inconsistent"):
                self.command_incomplete = True
            self.command_issues[item_id] = issue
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


def apply_codex_event(
    state: CodexTurnState,
    obj: Mapping[str, Any],
    *,
    task_id: str | None = None,
    session_id: str | None = None,
) -> None:
    if state.thread_conflict:
        return
    state.event_index += 1
    event_type = str(obj.get("type") or "")
    if state.empty_failure_shape:
        index = state.event_index - 1
        error = obj.get("error")
        state.empty_failure_shape = (
            index < len(_EMPTY_FAILURE_FRAMES)
            and event_type == _EMPTY_FAILURE_FRAMES[index]
            and not _clipped(obj)
            and not _unfinished(obj)
            and (
                isinstance(error, dict)
                and set(error) == {"message"}
                and isinstance(error["message"], str)
                and bool(error["message"].strip())
                if event_type == "turn.failed"
                else error is None
            )
            and set(obj) <= {"type", "task_id", "turn_id", "thread_id", "error"}
        )
    if not event_type:
        state.frame_loss = True
    if "task_id" in obj and obj["task_id"] != task_id:
        state.thread_conflict = True
        return
    if event_type == "thread.started":
        if "turn_id" in obj:
            if state.turn_id and obj["turn_id"] != state.turn_id:
                state.thread_conflict = True
                return
            state.source_incomplete = True
        if state.thread_started or state.turn_started or state.agent_messages:
            state.multiple_turns = True
            state.source_incomplete = True
        state.thread_started = True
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
    expected_turn = state.turn_id
    if event_type == "turn.started":
        turn_id = obj.get("turn_id")
        # A turn ID is write-once for this exec. Anonymous legacy starts may
        # aggregate, but cannot replace an explicit binding (or vice versa).
        if state.turn_started and turn_id != state.turn_id:
            state.thread_conflict = True
            return
        if not state.turn_started and isinstance(turn_id, str) and turn_id.strip():
            expected_turn = turn_id
    # One exec process owns one Bridge task. Optional identity echoes must
    # agree with it; a native thread by itself is shared across follow-ups.
    # Do not mistake an unrelated protocol item's own target (e.g. a
    # delegated worker) for an echo of the producing turn.
    item_data = obj.get("item")
    frames = [obj]
    if isinstance(item_data, dict) and item_data.get("type") in ("agent_message", "command_execution", "file_change"):
        frames.append(item_data)
    for frame in frames:
        if (
            ("task_id" in frame and frame["task_id"] != task_id)
            or ("turn_id" in frame and (not expected_turn or frame["turn_id"] != expected_turn))
            or ("thread_id" in frame and not state.matches_thread(frame["thread_id"]))
        ):
            state.thread_conflict = True
            return
    if event_type == "turn.started":
        if state.turn_started or state.agent_messages:
            state.multiple_turns = True
        if state.multiple_turns or not state.thread_started or not state.thread_id:
            state.source_incomplete = True
        if not state.turn_started:
            state.turn_id = expected_turn
        state.turn_started = True
    if (state.turn_completed or state.turn_failed) and event_type in {
        "turn.started",
        "turn.completed",
        "turn.failed",
        "item.started",
        "item.completed",
        "error",
    }:
        state.issues.add("Codex event after terminal turn")
        if event_type != "error":
            state.source_incomplete = True
    if (
        event_type not in {"item.started", "item.completed"}
        and isinstance(item_data, dict)
        and item_data.get("type") == "agent_message"
    ):
        state.source_incomplete = True
    # Never turn a telemetry veto into a warning or change the task outcome.
    if (
        event_type in {"item.started", "item.updated", "item.completed"}
        and isinstance(item_data, dict)
        and not _clean_noise_item(event_type, obj, item_data)
    ):
        state.noise_disqualified = True
    if event_type in {"item.started", "item.completed"}:
        item = obj.get("item")
        if not isinstance(item, dict):
            state.issues.add("invalid Codex item frame")
            state.frame_loss = True
            return
        item_type = str(item.get("type") or "")
        if not item_type:
            state.frame_loss = True
        owns_id = state.observe_item(event_type, item)
        # A worker-defined session_id is not a native thread or turn binding.
        # An unverified echo cannot certify an item or decide the business outcome.
        session_echo = all(layer.get("session_id", session_id) == session_id for layer in (obj, item))
        consistent = _matches_item(obj, item)
        if not consistent:
            state.dispute_item(obj, item)
        bound = state.in_turn and not state.frame_loss and session_echo and consistent
        if item_type == "agent_message" and (not bound or not _message_consistent(event_type, obj, item)):
            state.source_incomplete = True
        if item_type == "command_execution":
            state.command_event(event_type, obj, item, bound=bound, owns_id=owns_id)
            return
        if event_type == "item.started":
            return
        if item_type == "agent_message":
            text = item.get("text")
            if isinstance(text, str):
                state.observe_message(item, text)
                state.agent_messages.append(text)
            else:
                state.frame_loss = True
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
        if _clipped(obj) or _unfinished(obj):
            state.source_incomplete = True
        if obj.get("error") or obj.get("status") not in (None, "completed"):
            state.noise_disqualified = True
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
