from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from agent_bridge.adapters.agy_shell import (
    agy_command_for_transcript,
    agy_shell_command,
    agy_shell_config_status,
    check_agy_shell_approval_profile,
)
from agent_bridge.adapters.base import STDIO_LIMIT, Adapter
from agent_bridge.agy_slots import (
    SlotGuardError,
    agy_event_native_ids,
    bound_slot,
    require_empty_project,
    select_active_slot,
)
from agent_bridge.config import AgentConfig, AgySlotSpec
from agent_bridge.diagnostics import redact_diagnostic
from agent_bridge.models import Session, Task, TaskFailure, TurnResult, agy_effort
from agent_bridge.processes import (
    drop_pid,
    interrupt_then_reap,
    process_create_time,
    process_image_name,
    reap_subprocess,
    record_pid,
    resolve_command,
)
from agent_bridge.transcript import append_event, flush_session
from agent_bridge.turn_guard import ToolLoopAborted, ToolWatch
from agent_bridge.worker_env import build_worker_env

log = logging.getLogger(__name__)

STDERR_TAIL_LIMIT = 16000
_RESULT_STATUSES = {"SUCCESS", "ERROR", "CANCELED", "INTERRUPTED", "INVALID", "WAITING"}
_TOOL_SCHEMA_MARKERS = (
    "invalid tool call error",
    "invalid_signature",
    "codecontent is a required parameter",
    "convert tool call for permissions",
)


_SANDBOX_UNAVAILABLE = re.compile(
    r"\bsandbox(?:ing)? (?:is |was )?(?:unavailable|not available|not supported|unsupported|disabled|"
    r"could not be enabled)\b",
    re.IGNORECASE,
)
_AUTO_UNAVAILABLE = re.compile(r"\bauto(?: mode)? (?:is |was )?(?:unavailable|not available)\b", re.IGNORECASE)
_PERMISSION_DENIAL = re.compile(
    r"\b(?:soft[- ]denied|permission[ _-]+denied|command denied|tool call (?:was )?(?:denied|blocked)|"
    r"approval (?:was |is )?(?:unavailable|required|denied)|cannot obtain approval|requires (?:your )?approval)\b",
    re.IGNORECASE,
)
_SHELL_NOTICES = {
    "sandbox_unavailable": "agy reported sandbox unavailability",
    "auto_mode_unavailable": "agy reported that auto mode was unavailable",
    "permission_mode_changed": "agy reported a different approval mode from the requested proceed-in-sandbox",
    "tool_denied": "agy reported a tool permission denial or unavailable approval",
    "missing_init": "agy did not report init. The sandbox request is unverified",
    "cwd_mismatch": "agy init reported a cwd different from the requested task directory",
    "tool_failed": "agy reported at least one failed tool step",
}


class AgyCheckpointError(RuntimeError):
    def __init__(self, operation: str, *, may_have_started: bool):
        message = (
            "AGY native identity could not be saved; the accepted turn was stopped"
            if may_have_started
            else "AGY launch state could not be saved; the worker was not started"
        )
        super().__init__(message)
        self.failure = TaskFailure(
            operation=operation, kind="state_write_failed", prompt_may_have_been_sent=may_have_started
        )


def _scoped_usage(usage: dict[str, Any], resumed: bool) -> dict[str, Any]:
    if not usage:
        return usage
    return {**usage, "scope": "conversation" if resumed else "turn"}


def conversation_id_of(obj: dict[str, Any]) -> str | None:
    for key in ("conversation_id", "conversationId"):
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value
    for nested_key in ("init", "step_update", "result"):
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            found = conversation_id_of(nested)
            if found:
                return found
    return None


def permission_mode_of(obj: dict[str, Any]) -> str | None:
    init = obj.get("init")
    if isinstance(init, dict):
        mode = init.get("permission_mode")
        if isinstance(mode, str) and mode.strip():
            return mode
    mode = obj.get("permission_mode")
    if isinstance(mode, str) and mode.strip():
        return mode
    return None


def discovered_agy_commands(env: Mapping[str, str] | None = None) -> list[list[str]]:
    """Locate agy outside PATH when an MCP host clears the child environment."""
    source = os.environ if env is None else env
    candidates: list[Path] = []
    if sys.platform == "win32" or os.name == "nt":
        local_raw = str(source.get("LOCALAPPDATA", "")).strip()
        local_root = Path(local_raw) if local_raw else Path.home() / "AppData" / "Local"
        candidates.append(local_root / "agy" / "bin" / "agy.exe")
        candidates.append(Path.home() / ".local" / "bin" / "agy.exe")
    else:
        candidates.append(Path.home() / ".local" / "bin" / "agy")
    found: list[list[str]] = []
    seen: set[str] = set()
    for candidate in candidates:
        try:
            if not candidate.is_file():
                continue
            resolved = str(candidate.resolve())
        except OSError:
            continue
        if resolved not in seen:
            seen.add(resolved)
            found.append([resolved])
    return found


def is_result_event(obj: dict[str, Any]) -> bool:
    if obj.get("event") == "result":
        return True
    if obj.get("type") in {"result", "final", "turn_complete", "completed"}:
        return True
    return obj.get("status") in _RESULT_STATUSES and ("response" in obj or "error" in obj)


def unwrap_result(obj: dict[str, Any]) -> dict[str, Any]:
    nested = obj.get("result")
    if isinstance(nested, dict) and (nested.get("status") or nested.get("response") or nested.get("error")):
        return nested
    return obj


def text_delta_of(obj: dict[str, Any]) -> str:
    step = obj.get("step_update")
    if isinstance(step, dict):
        delta = step.get("text_delta")
        if isinstance(delta, str) and delta:
            return delta
    for key in ("text_delta", "delta"):
        value = obj.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def result_text_of(obj: dict[str, Any]) -> str:
    payload = unwrap_result(obj)
    for key in ("response", "result", "text", "message"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
        if isinstance(value, dict):
            nested = result_text_of(value)
            if nested:
                return nested
    content = payload.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


def result_error_of(obj: dict[str, Any]) -> str | None:
    payload = unwrap_result(obj)
    status = str(payload.get("status") or "")
    error = payload.get("error")
    if isinstance(error, str) and error.strip():
        return error
    if status and status != "SUCCESS":
        return status
    return None


def is_agy_tool_schema_error(error: str | None) -> bool:
    """agy/cortex rejected a model tool call while converting it for permissions.

    This is not a Bridge write adapter. Headless agy executes tools itself; the
    model sometimes omits ``CodeContent`` on ``write_to_file``. The run can still
    recover, write files, and exit 0 with a full response.
    """
    if not error:
        return False
    text = error.lower()
    return any(marker in text for marker in _TOOL_SCHEMA_MARKERS)


def stream_json_prompt(message: str) -> bytes:
    return (
        json.dumps(
            {"event": "user", "message": {"role": "user", "content": message}},
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")


def recovered_agy_tool_error(
    result: dict[str, Any],
    response: str,
    exit_code: int | None,
) -> bool:
    error = result_error_of(result)
    if not is_agy_tool_schema_error(error):
        return False
    if not (response or "").strip():
        return False
    return exit_code in (0, None)


# Tool names that can write to the workspace. Read-only tools (view_file,
# list_dir, grep_search, ...) also carry path params; counting those would
# report files the agent merely looked at. Under-matching is safe because the
# disk snapshot diff in merge_files_changed still catches every real write.
_MUTATING_TOOL_MARKERS = (
    "write",
    "edit",
    "replace",
    "delete",
    "remove",
    "move",
    "rename",
    "patch",
    "create",
)


def agy_projects_dir() -> Path:
    return Path.home() / ".gemini" / "config" / "projects"


def _uri_path(value: str) -> str:
    p = unquote(value.removeprefix("file:")).replace("\\", "/")
    p = p.lstrip("/") if re.match(r"^/*[A-Za-z]:", p) else "/" + p.lstrip("/")
    return os.path.normcase(os.path.normpath(p))


def find_agy_project(cwd: str, projects_dir: Path) -> str | None:
    """Id of the agy project whose folderUri points at ``cwd``, if one exists."""
    if not projects_dir.is_dir():
        return None
    target = _uri_path(cwd)
    for file in sorted(projects_dir.glob("*.json")):
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        project_id = data.get("id")
        resources = data.get("projectResources")
        entries = resources.get("resources") if isinstance(resources, dict) else None
        if not isinstance(project_id, str) or not isinstance(entries, list):
            continue
        for resource in entries:
            if not isinstance(resource, dict):
                continue
            candidates = [resource.get("folderUri")]
            git = resource.get("gitFolder")
            if isinstance(git, dict):
                candidates.append(git.get("folderUri"))
            if any(isinstance(uri, str) and _uri_path(uri) == target for uri in candidates):
                return project_id
    return None


def collect_tool_paths(obj: dict[str, Any], into: set[str]) -> None:
    step = obj.get("step_update") if isinstance(obj.get("step_update"), dict) else obj
    if not isinstance(step, dict):
        return
    info = step.get("tool_info")
    if not isinstance(info, dict):
        return
    name = str(info.get("name") or step.get("tool_name") or "").lower()
    if not any(marker in name for marker in _MUTATING_TOOL_MARKERS):
        return
    params = info.get("parameters")
    if not isinstance(params, dict):
        return
    for key in ("Path", "path", "file", "filePath", "TargetFile", "AbsolutePath"):
        value = params.get(key)
        if isinstance(value, str) and value.strip():
            into.add(value)


class AgyAdapter(Adapter):
    resident = False

    def __init__(self, agent: AgentConfig, home: Path, env_config=None) -> None:
        super().__init__(agent, home, env_config)
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        # Session ids whose current turn was cancelled via cancel()/shutdown().
        # Stopping the process makes agy stdout hit EOF, which is otherwise
        # indistinguishable from a normal end of stream.
        self._cancelled: set[str] = set()
        self.persist_checkpoint: Callable[[Session, Task, str | None], Awaitable[bool]] | None = None

    def prepare_turn(self, session: Session) -> None:
        config = self.agent.agy_slots
        slot = bound_slot(session, config)
        if slot is None and not session.native_session_id and config.enabled:
            slot = select_active_slot(config)
            if slot is None:
                raise ValueError("no active AGY slot")
            require_empty_project(slot, agy_projects_dir())
            session.agy_slot, session.agy_project_id = slot.name, slot.project_id
        elif slot is not None:
            self._verify_bound_project(session, slot)

    def _verify_bound_project(self, session: Session, slot: AgySlotSpec) -> None:
        config = self.agent.agy_slots
        require_empty_project(
            slot,
            agy_projects_dir(),
            resume_id_after_opt_out=(
                session.native_session_id if not config.enabled or slot not in config.slots else None
            ),
        )

    async def ensure_session(self, session: Session) -> None:
        return None

    def _build_cmd(self, session: Session, task: Task) -> list[str]:
        slot = bound_slot(session, self.agent.agy_slots)
        if slot is not None:
            self._verify_bound_project(session, slot)
        elif not session.native_session_id and self.agent.agy_slots.enabled:
            # The Registry normally binds under admission before startup. Keep
            # the direct adapter contract for callers preparing their own turn.
            self.prepare_turn(session)
            slot = bound_slot(session, self.agent.agy_slots)
        fallbacks = [*self.agent.fallback_commands, *discovered_agy_commands()]
        cmd = resolve_command(self.agent.command, fallbacks)
        if self.agent.agy_shell_sandbox:
            cmd = agy_shell_command(self.agent, cmd, Path(task.cwd or session.cwd))
        model = task.model or session.model
        effort = agy_effort(task.effort or session.effort)
        # --model/--effort/--mode/--sandbox before -p: print mode can swallow later flags.
        if model:
            cmd += ["--model", model]
        if effort:
            cmd += ["--effort", effort]
        if self.agent.agy_mode:
            cmd += ["--mode", self.agent.agy_mode]
        if self.agent.agy_sandbox or self.agent.agy_shell_sandbox:
            cmd.append("--sandbox")
        # Process cwd is the workspace, but default-cli-project can keep a
        # stale scratch root. Pin this turn to the requested folder before -p.
        if session.cwd:
            cmd += ["--add-dir", session.cwd]
        if session.native_session_id:
            cmd += ["--conversation", session.native_session_id]
        else:
            if slot is not None:
                cmd += ["--project", slot.project_id]
            elif self.agent.agy_slots.enabled:
                raise ValueError("AGY session has no slot binding")
            else:
                # Reuse the cwd's existing project so each dispatch does not add a
                # duplicate to Antigravity's project list; --new-project only when none exists.
                project_id = find_agy_project(session.cwd, agy_projects_dir()) if session.cwd else None
                cmd += ["--project", project_id] if project_id else ["--new-project"]
        cmd += [
            "-p",
            "",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
        ]
        if self.agent.skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        cmd += [
            "--print-timeout",
            self.agent.print_timeout or "120m",
        ]
        return cmd

    async def _drain_stderr(self, proc: asyncio.subprocess.Process, session_id: str) -> str:
        if proc.stderr is None:
            return ""
        tail = ""
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    return tail
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    tail = f"{tail}\n{text}"[-STDERR_TAIL_LIMIT:]
        except (ValueError, OSError):
            log.warning(
                "stderr drain aborted for %s (line over %s MiB or stream closed); later stderr evidence is lost",
                session_id,
                STDIO_LIMIT // (1024 * 1024),
                exc_info=True,
            )
            return tail

    async def _write_prompt(self, proc: asyncio.subprocess.Process, message: str) -> None:
        assert proc.stdin is not None
        try:
            proc.stdin.write(stream_json_prompt(message))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            log.debug("agy closed stdin before reading the prompt for pid %s: %s", proc.pid, exc)
        finally:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
                proc.stdin.close()

    async def _flush_identity_evidence(self, session: Session) -> None:
        try:
            await asyncio.to_thread(flush_session, session.session_id, self.home)
        except OSError:
            log.exception("could not flush AGY identity evidence for session %s", session.session_id)

    async def run_turn(self, session: Session, task: Task) -> TurnResult:
        """Drive one agy turn.

        ``usage.scope`` is ``conversation`` when this turn resumes an existing
        conversation (those counters cover every turn so far); otherwise ``turn``.
        """
        task.agy_launch_attempted = False
        cmd = self._build_cmd(session, task)
        # agy-fast's SessionStart hook otherwise generates GEMINI.md in
        # the ticket workspace. Eliminate all inherited spellings before the
        # final policy gate: Windows can treat them as one environment key.
        worker = build_worker_env(self.agent.env, config=self.env_config, worker_context=True, home=self.home)
        switch = "AGY_FAST_SWARM_RULES"
        env = {key: value for key, value in worker.items() if key.upper() != switch}
        env[switch] = "off"
        env = self._enforce_spawn_env(env)
        if env.get(switch) != "off":
            raise ValueError("env.deny prevents the required AGY_FAST_SWARM_RULES=off launch guard")
        if self.agent.agy_shell_sandbox:
            check_agy_shell_approval_profile(env, windows=sys.platform == "win32")
        kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        checkpoint = self.persist_checkpoint if session.agy_project_id is not None else None
        task.agy_launch_attempted = True
        if checkpoint is not None and not await checkpoint(session, task, None):
            task.agy_launch_attempted = False
            raise AgyCheckpointError("agy_launch_checkpoint", may_have_started=False)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=task.cwd or session.cwd,
            limit=STDIO_LIMIT,
            **kwargs,
        )
        self._procs[session.session_id] = proc
        self._cancelled.discard(session.session_id)
        if proc.pid:
            record_pid(
                self.home,
                session.session_id,
                proc.pid,
                process_create_time(proc.pid),
                process_image_name(proc.pid),
            )
        stderr_task = asyncio.create_task(self._drain_stderr(proc, session.session_id))
        text_parts: list[str] = []
        conversation_id = session.native_session_id
        stream_identity = conversation_id
        observed_permission_mode: str | None = None
        shell_status = agy_shell_config_status(self.agent)
        sandbox_requested = any(arg in {"--sandbox", "--sandbox=true"} for arg in cmd)
        if sandbox_requested:
            shell_status.state, shell_status.actual = "requested", "unknown"
        task.last_active_step = "stream"
        watch = ToolWatch(task)
        tool_failures: list[str] = []
        actual_model = None
        saw_init = False
        reported_other_cwd = False
        saw_tool_failure = False
        saw_tool_denial = False
        saw_unavailable = False
        expected_cwd = os.path.normcase(os.path.normpath(task.cwd or session.cwd))
        resumed = bool(session.native_session_id)
        usage: dict[str, Any] = {}
        files: set[str] = set()
        last_result: dict[str, Any] | None = None
        try:
            append_event(
                session.session_id,
                "prompt_sent",
                {"text": task.message, "cmd": agy_command_for_transcript(cmd)},
                self.home,
            )
            await self._write_prompt(proc, task.message)
            assert proc.stdout is not None
            while True:
                try:
                    line = await proc.stdout.readline()
                except ValueError as exc:
                    raise RuntimeError(
                        f"antigravity emitted a stdout line longer than "
                        f"{STDIO_LIMIT // (1024 * 1024)} MiB (asyncio stream limit); "
                        "the turn cannot continue"
                    ) from exc
                if not line:
                    break
                raw = line.decode("utf-8", errors="replace").rstrip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    if watch.truncated_tool(raw, agy=True):
                        append_event(session.session_id, "raw", {"truncated_tool": True}, self.home)
                        continue
                    if raw.lstrip().startswith(("{", "[")):
                        append_event(session.session_id, "raw", {"malformed": True}, self.home)
                        continue
                    append_event(session.session_id, "raw", {"text": raw[:2000]}, self.home)
                    text_parts.append(raw)
                    continue
                if not isinstance(obj, dict):
                    append_event(session.session_id, "raw", {"value": obj}, self.home)
                    continue
                event = str(obj.get("event") or obj.get("type") or "")
                if checkpoint is None:
                    cid = conversation_id_of(obj)
                    if cid:
                        session.native_session_id = conversation_id = cid
                else:
                    ids = agy_event_native_ids(obj, session.agy_project_id, allow_empty=True)
                    if (
                        ids is None
                        or len(ids) > 1
                        or (stream_identity is not None and ids and stream_identity not in ids)
                    ):
                        session.agy_native_identity_conflict = True
                        append_event(session.session_id, "agy_identity_conflict", {}, self.home)
                        await self._flush_identity_evidence(session)
                        await checkpoint(session, task, None)
                        raise SlotGuardError("AGY stream reported a conflicting conversation or project identity")
                    cid = next(iter(ids), None)
                    if cid is not None:
                        stream_identity = cid
                pm = permission_mode_of(obj)
                if pm:
                    observed_permission_mode = pm
                raw_step = obj.get("step_update")
                step: dict[str, Any] = raw_step if isinstance(raw_step, dict) else {}
                step_type = str(step.get("step_type") or "")
                chunk = text_delta_of(obj)
                event_type = "raw"
                if event == "init":
                    init = obj.get("init")
                    if isinstance(init, dict):
                        saw_init = True
                        if task.last_active_step == "stream":
                            task.last_active_step = "init"
                        model_id = init.get("model")
                        if isinstance(model_id, str) and model_id.strip():
                            actual_model = task.observed_model = redact_diagnostic(model_id)[:128]
                        if task._progress is not None:
                            task._progress()
                        cwd = init.get("cwd")
                        if isinstance(cwd, str) and cwd and os.path.normcase(os.path.normpath(cwd)) != expected_cwd:
                            reported_other_cwd = True
                elif step_type == "agent_response" or chunk:
                    event_type = "message_chunk"
                    if chunk:
                        text_parts.append(chunk)
                elif step_type == "tool" or event in {"tool", "tool_call"}:
                    event_type = "tool_call"
                    watch.agy(step or obj)
                    collect_tool_paths(obj, files)
                    info = (step or obj).get("tool_info")
                    if isinstance(info, dict) and watch.failures:
                        saw_tool_failure = True
                        tool_error = info.get("error")
                        if isinstance(tool_error, dict):
                            signals = " ".join(
                                value
                                for key, value in tool_error.items()
                                if key in {"type", "code", "message"} and isinstance(value, str)
                            )
                            info["error"] = {
                                key: redact_diagnostic(value) if isinstance(value, str) else value
                                for key, value in tool_error.items()
                            }
                        elif isinstance(tool_error, str):
                            signals = tool_error
                            info["error"] = redact_diagnostic(tool_error)
                        else:
                            signals = "worker reported a failed tool step"
                        if len(tool_failures) < 3:
                            tool_failures.append(
                                f"step {watch.count} {task.last_tool}: {redact_diagnostic(signals)[:160]}"
                            )
                        saw_tool_denial |= bool(_PERMISSION_DENIAL.search(signals))
                        saw_unavailable |= bool(_SANDBOX_UNAVAILABLE.search(signals))
                elif step_type == "checkpoint" or event in {"thought", "reasoning"}:
                    event_type = "thought_chunk"
                is_result = is_result_event(obj)
                verified_first = (
                    checkpoint is not None
                    and conversation_id is None
                    and cid is not None
                    and (event == "init" or (is_result and result_error_of(obj) is None))
                )
                log_data: dict[str, Any] = {"payload": obj} if len(raw) < 4000 else {"truncated": True}
                if verified_first and event == "init" and len(raw) >= 4000:
                    # Keep the validated identity of an oversized init without retaining its contents.
                    log_data = {"payload": {"event": "init", "conversationId": cid}}
                append_event(session.session_id, event_type, log_data, self.home)
                if verified_first:
                    assert checkpoint is not None and cid is not None
                    await self._flush_identity_evidence(session)
                    if not await checkpoint(session, task, cid):
                        raise AgyCheckpointError("agy_native_identity_checkpoint", may_have_started=True)
                    conversation_id = cid
                payload = unwrap_result(obj) if is_result else obj
                if isinstance(payload.get("usage"), dict):
                    usage = payload["usage"]
                elif isinstance(step.get("usage"), dict):
                    usage = step["usage"]
                if is_result:
                    last_result = unwrap_result(obj)
            try:
                await asyncio.wait_for(proc.wait(), timeout=60)
            except TimeoutError:
                log.warning("agy stdout closed but process lingered; killing %s", proc.pid)
                await reap_subprocess(proc)
            stderr_tail = await stderr_task
            err = result_error_of(last_result) if last_result is not None else None
            diagnostics = stderr_tail + "\n" + (err or "")
            if sandbox_requested and (saw_unavailable or _SANDBOX_UNAVAILABLE.search(diagnostics)):
                shell_status.actual = "reported_unavailable"
                shell_status.notices.append("sandbox_unavailable")
            if _AUTO_UNAVAILABLE.search(diagnostics):
                shell_status.notices.append("auto_mode_unavailable")
            if (
                shell_status.requested_tool_permission
                and observed_permission_mode
                and observed_permission_mode != shell_status.requested_tool_permission
            ):
                shell_status.notices.append("permission_mode_changed")
            if saw_tool_denial or _PERMISSION_DENIAL.search(diagnostics):
                shell_status.notices.append("tool_denied")
            if not saw_init and sandbox_requested:
                shell_status.notices.append("missing_init")
            if reported_other_cwd:
                shell_status.notices.append("cwd_mismatch")
            if saw_tool_failure:
                shell_status.notices.append("tool_failed")
            exit_warnings = [_SHELL_NOTICES[notice] for notice in shell_status.notices]
            if tool_failures:
                # Keep the existing tool_failed diagnostic; add up to three
                # bounded, separately scrubbed summaries in stream order.
                exit_warnings.extend(tool_failures)
            if proc.returncode not in (0, None):
                exit_warnings.append(f"agy exited with code {proc.returncode}")
            if session.session_id in self._cancelled:
                append_event(session.session_id, "turn_end", {"stop_reason": "cancelled"}, self.home)
                return TurnResult(
                    text="".join(text_parts),
                    files_changed=sorted(files),
                    stop_reason="cancelled",
                    native_session_id=conversation_id,
                    warnings=exit_warnings,
                    observed_model=actual_model,
                    observed_permission_mode=observed_permission_mode,
                    agy_shell_sandbox=shell_status,
                )
            if last_result is not None:
                result_text = result_text_of(last_result) or "".join(text_parts)
                cid = conversation_id
                if checkpoint is None:
                    cid = conversation_id_of(last_result) or cid
                if isinstance(last_result.get("usage"), dict):
                    usage = last_result["usage"]
                session.native_session_id = cid
                if err and last_result.get("status") != "SUCCESS":
                    if recovered_agy_tool_error(last_result, result_text, proc.returncode):
                        append_event(
                            session.session_id,
                            "warning",
                            {
                                "error": redact_diagnostic(err),
                                "code": proc.returncode,
                                "treated_as": "recovered_tool_schema",
                            },
                            self.home,
                        )
                        append_event(session.session_id, "turn_end", {"stop_reason": "end_turn"}, self.home)
                        return TurnResult(
                            text=result_text,
                            files_changed=sorted(files),
                            stop_reason="end_turn",
                            usage=_scoped_usage(usage, resumed),
                            native_session_id=cid,
                            warnings=[err, *exit_warnings],
                            observed_model=actual_model,
                            observed_permission_mode=observed_permission_mode,
                            agy_shell_sandbox=shell_status,
                        )
                    append_event(
                        session.session_id,
                        "error",
                        {"error": redact_diagnostic(err), "code": proc.returncode},
                        self.home,
                    )
                    return TurnResult(
                        text=result_text,
                        files_changed=sorted(files),
                        stop_reason="error",
                        error=err,
                        usage=_scoped_usage(usage, resumed),
                        native_session_id=cid,
                        warnings=exit_warnings,
                        observed_model=actual_model,
                        observed_permission_mode=observed_permission_mode,
                        agy_shell_sandbox=shell_status,
                    )
                append_event(session.session_id, "turn_end", {"stop_reason": "end_turn"}, self.home)
                return TurnResult(
                    text=result_text,
                    files_changed=sorted(files),
                    stop_reason="end_turn",
                    usage=_scoped_usage(usage, resumed),
                    native_session_id=cid,
                    warnings=exit_warnings,
                    observed_model=actual_model,
                    observed_permission_mode=observed_permission_mode,
                    agy_shell_sandbox=shell_status,
                )
            detail = redact_diagnostic(stderr_tail.strip())
            error = f"agy exit {proc.returncode}; missing final result"
            if detail:
                error += f": {detail}"
            return TurnResult(
                text="".join(text_parts),
                stop_reason=(
                    "error"
                    if not (saw_init or text_parts or task.last_tool) and detail and proc.returncode
                    else "needs_verification"
                ),
                error=error,
                warnings=exit_warnings,
                observed_model=actual_model,
                observed_permission_mode=observed_permission_mode,
                agy_shell_sandbox=shell_status,
            )
        except ToolLoopAborted:
            await interrupt_then_reap(proc)
            raise
        except asyncio.CancelledError:
            await interrupt_then_reap(proc)
            append_event(session.session_id, "turn_end", {"stop_reason": "cancelled"}, self.home)
            return TurnResult(
                text="".join(text_parts),
                files_changed=sorted(files),
                stop_reason="cancelled",
                native_session_id=conversation_id,
                observed_permission_mode=observed_permission_mode,
                agy_shell_sandbox=shell_status,
            )
        except Exception:
            # e.g. readline() past STDIO_LIMIT. Without this, agy would keep
            # running with nobody reading its stdout and never get reaped.
            await reap_subprocess(proc)
            raise
        finally:
            if not stderr_task.done():
                stderr_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await stderr_task
            self._procs.pop(session.session_id, None)
            self._cancelled.discard(session.session_id)
            drop_pid(self.home, session.session_id)

    async def cancel(self, session: Session) -> None:
        self._cancelled.add(session.session_id)
        proc = self._procs.get(session.session_id)
        if proc is not None:
            await interrupt_then_reap(proc)

    async def shutdown(self, session: Session) -> None:
        await self.cancel(session)
        self._procs.pop(session.session_id, None)
