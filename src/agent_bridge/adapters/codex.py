from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import subprocess
import sys
import tempfile
from itertools import pairwise
from pathlib import Path
from typing import Any

from agent_bridge.adapters.base import STDIO_LIMIT, Adapter
from agent_bridge.codex_activity import attributable, reconnecting, watch_rollout
from agent_bridge.codex_exec import (
    CodexTurnState,
    apply_codex_event,
    build_codex_exec_argv,
    codex_effort,
    default_codex_home,
    exec_supports,
    finalize_codex_turn,
    gateway_overrides,
    resolve_codex_command,
    store_command,
    yolo_requested,
)
from agent_bridge.codex_refs import launch_home, observe_codex_thread
from agent_bridge.codex_store import launch_guard
from agent_bridge.config import AgentConfig, EnvConfig
from agent_bridge.diagnostics import benign_platform_noise, redact_diagnostic, websocket_connect_failure
from agent_bridge.models import Session, Task, TurnResult
from agent_bridge.paths import parent_context_is_worker
from agent_bridge.processes import (
    drop_pid,
    interrupt_then_reap,
    process_create_time,
    process_image_name,
    reap_subprocess,
    record_pid,
)
from agent_bridge.transcript import append_event, mark_worker_activity
from agent_bridge.turn_guard import ToolLoopAborted, ToolWatch
from agent_bridge.worker_env import build_worker_env
from agent_bridge.workspace import resolve_dispatch_workspace

log = logging.getLogger(__name__)

STDERR_TAIL_LIMIT = 16000


def _direct_directory(path: Path) -> os.stat_result:
    if sys.platform != "win32" or not path.is_absolute() or len(path.drive) != 2 or not path.name or ".." in path.parts:
        raise ValueError("MXC requires an absolute, non-volume Windows directory")
    resolved, _ = resolve_dispatch_workspace(path, path)
    info = resolved.stat()
    if resolved != path or not info.st_ino:
        raise ValueError("MXC directory identity unavailable")
    return info


class MxcWriteRoot:
    """Process-local set of exact workspaces, fixed by the trusted stdio launcher."""

    def __init__(self, root: Path, *additional: Path) -> None:
        if parent_context_is_worker():
            raise ValueError("MXC requires a Windows coordinator")
        self._roots = frozenset((root, *additional))
        self.home = Path(os.environ.get("AGENT_BRIDGE_HOME", ""))
        self.codex_home = Path(os.environ.get("CODEX_HOME", ""))
        paths = (root, *additional, self.home, self.codex_home)
        self._pins = {path: _direct_directory(path) for path in paths}
        self._launcher: tuple[tuple[Path, int, int, int, int], ...] | None = None
        identities = {(info.st_dev, info.st_ino) for info in self._pins.values()}
        if len(identities) != len(paths) or any(set(path.parents) & self._pins.keys() for path in paths):
            raise ValueError("MXC requires separate workspace, Bridge and Codex homes")
        if self.home == Path.home() / ".agent-bridge" or self.codex_home == Path.home() / ".codex":
            raise ValueError("MXC requires dedicated homes")

    def verify_startup(self) -> None:
        for root in self._roots:
            self.verify(root)

    def verify(self, cwd: Path) -> None:
        if cwd not in self._roots:
            raise ValueError("MXC requires the exact startup workspace")
        for path in (cwd, self.home, self.codex_home):
            if not os.path.samestat(self._pins[path], _direct_directory(path)):
                raise ValueError("MXC directory identity changed")

    def check_launcher(self, agent: AgentConfig, env_config: EnvConfig) -> None:
        _controlled_command(agent)
        if binding := agent.pinned_codex:
            # check_launcher can run before argv resolution (including MXC startup).
            with binding.pin(agent.command[0]):
                self._check_files(agent, env_config)
        else:
            self._check_files(agent, env_config)

    def _check_files(self, agent: AgentConfig, env_config: EnvConfig) -> None:
        executable = Path(agent.command[0])
        gateway = agent.codex_gateway_path
        if (
            agent.protocol != "codex"
            or agent.name != "codex"
            or env_config.set
            or env_config.proxy_url
            or env_config.no_proxy
            or len(executable.drive) != 2
            or executable.suffix.lower() != ".exe"
            or not executable.is_file()
            or gateway is None
            or not gateway.is_absolute()
            or len(gateway.drive) != 2
            or not gateway.is_file()
        ):
            raise ValueError("MXC requires a trusted Codex executable and gateway outside the workspace")
        files = []
        for path in (executable, gateway):
            resolved = path.resolve(strict=True)
            info = resolved.stat()
            if resolved != path or any(resolved.is_relative_to(root) for root in self._roots) or not info.st_ino:
                raise ValueError("MXC requires direct launcher paths outside the workspace")
            files.append((resolved, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
        if self._launcher is not None and self._launcher != tuple(files):
            raise ValueError("MXC launcher changed since startup")
        gateway_overrides(gateway, loopback_only=True)
        self._launcher = tuple(files)

    def release_empty_temp(self, cwd: Path, path: Path, original: os.stat_result) -> None:
        # Never sweep the workspace. Inspect at most one entry; rmdir
        # independently refuses any content, including a concurrent write.
        with contextlib.suppress(OSError, ValueError, RuntimeError):
            self.verify(cwd)
            if (
                path.parent == cwd
                and path.name.startswith(".bridge-tmp-")
                and os.path.samestat(original, _direct_directory(path))
            ):
                with os.scandir(path) as contents:
                    if next(contents, None) is not None:
                        return
                path.rmdir()


def _controlled_command(agent: AgentConfig) -> list[str]:
    # The trusted host supplies one verified executable. Do not resolve
    # fallbacks or probe other workers on this route.
    checks = (
        (not agent.fallback_commands, "fallback_commands must be empty"),
        (not agent.config_overrides, "config_overrides must be empty"),
        (not agent.env, "agent env must be empty"),
        (len(agent.command) == 1, "command must contain exactly one executable"),
        (bool(agent.command) and Path(agent.command[0]).is_absolute(), "command executable must be an absolute path"),
        (agent.codex_gateway_passthrough, "codex_gateway_passthrough must be enabled"),
        (bool(agent.codex_gateway_path), "codex_gateway_path must be set"),
        (not yolo_requested(agent.session_meta), "session_meta.yolo must be disabled"),
    )
    for satisfied, reason in checks:
        if not satisfied:
            raise ValueError(f"incompatible controlled Codex launch: {reason}")
    return agent.command


class CodexAdapter(Adapter):
    resident = False

    def __init__(
        self, agent, home: Path, env_config=None, *, mxc_write: bool = False, mxc_root: MxcWriteRoot | None = None
    ) -> None:
        super().__init__(agent, home, env_config)
        # Explicit capability of a trusted host. Never inferred from a profile,
        # persisted task, request, prompt or metadata.
        self._mxc_write = mxc_write
        self._mxc_root = mxc_root
        self.observed_homes: tuple[Path, ...] = ()
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._cancelled: set[str] = set()

    def bound_to_mxc(self, root: MxcWriteRoot) -> bool:
        return self._mxc_root is root and self._mxc_write is True

    async def ensure_session(self, session: Session) -> None:
        return None

    def _worker_env(self) -> dict[str, str]:
        return build_worker_env(self.agent.env, config=self.env_config, worker_context=True, home=self.home)

    def _base_cmd(self, env: dict[str, str] | None = None) -> list[str]:
        if binding := self.agent.pinned_codex:
            return store_command(binding)
        return resolve_codex_command(self.agent.command, self.agent.fallback_commands, env=env)

    def _supports(self, command: list[str], flag: str) -> bool:
        if binding := self.agent.pinned_codex:
            return binding.flags is not None and flag in binding.flags
        return exec_supports(command, flag)

    def _build_cmd(self, session: Session, task: Task, env: dict[str, str] | None = None) -> list[str]:
        if self._mxc_write:
            if self._mxc_write is not True or task.readonly:
                raise ValueError("incompatible controlled Codex launch")
            command = _controlled_command(self.agent)
            supports_flag = True
        else:
            command = self._base_cmd(env)
            supports_flag = self._supports(command, "--no-subagents")
        if not supports_flag:
            log.warning("Codex exec lacks --no-subagents; subagent disablement not confirmed")
        if task.readonly and not self._supports(command, "--sandbox"):
            raise ValueError("Codex exec does not advertise --sandbox; readonly turn refused")
        overrides = list(self.agent.config_overrides)
        if self.agent.codex_gateway_passthrough:
            overrides.extend(gateway_overrides(self.agent.codex_gateway_path, env, loopback_only=self._mxc_write))
        return build_codex_exec_argv(
            command,
            readonly=task.readonly,
            mxc_write=self._mxc_write,
            no_subagents=supports_flag,
            cwd=task.cwd or session.cwd,
            model=task.model or session.model,
            effort=task.effort or session.effort,
            resume_id=session.native_session_id,
            yolo=yolo_requested(self.agent.session_meta),
            config_overrides=overrides,
        )

    async def _drain_stderr(
        self, proc: asyncio.subprocess.Process, session_id: str, state: CodexTurnState
    ) -> tuple[str, bool]:
        """Keep draining even after a huge diagnostic, or a full pipe can block exit."""
        if proc.stderr is None:
            return "", False
        tail = b""
        clipped = False
        pending = b""
        oversized = False
        try:
            while True:
                block = await proc.stderr.read(64 * 1024)
                # Independent pipes provide no worker-side ordering. A record
                # must close (newline or EOF) before we see the terminal frame.
                if (block or pending) and (state.turn_completed or state.turn_failed):
                    state.noise_disqualified = True
                if not block:
                    break
                # Only a complete, strictly framed retry from this exec's
                # dedicated pipe. Never parse a clipped tail as a new line.
                *lines, pending = (pending + block).split(b"\n")
                for line in lines:
                    # Before thread.started, connection setup still belongs to
                    # this specific spawn. Stop as soon as it loses ownership.
                    if (
                        not oversized
                        and len(line) <= 512
                        and not (state.thread_conflict or state.frame_loss or state.multiple_turns)
                        and not (state.turn_completed or state.turn_failed)
                        and self._procs.get(session_id) is proc
                        and session_id not in self._cancelled
                        and websocket_connect_failure(line.decode("ascii", "replace") + "\n")
                    ):
                        mark_worker_activity(session_id, self.home)
                    oversized = False
                if len(pending) > 512:
                    pending = b""
                    oversized = True
                clipped |= len(tail) + len(block) > STDERR_TAIL_LIMIT
                tail = (tail + block)[-STDERR_TAIL_LIMIT:]
        except OSError:
            log.warning("Codex diagnostic stream interrupted for %s", session_id)
            clipped = True
        return tail.decode("utf-8", errors="replace"), clipped

    async def _write_prompt(self, proc: asyncio.subprocess.Process, message: str) -> None:
        if proc.stdin is None:
            return
        try:
            proc.stdin.write(message.encode("utf-8"))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            log.debug(
                "codex closed stdin before reading the prompt for pid %s: %s",
                proc.pid,
                exc,
            )
        finally:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
                proc.stdin.close()

    async def run_turn(self, session: Session, task: Task) -> TurnResult:
        scope = self._mxc_root
        if scope is not None:
            workspace = Path(task.cwd)
            if not self._mxc_write or task.session_id != session.session_id or self.home != scope.home:
                raise ValueError("MXC turn is not bound to this launcher")
            if Path(session.cwd) != workspace:
                raise ValueError("MXC turn must use its session workspace")
            scope.verify(Path(session.cwd))
            scope.check_launcher(self.agent, self.env_config)
        env = self._worker_env()
        binding = self.agent.pinned_codex
        if binding is not None:
            cmd = await asyncio.to_thread(self._build_cmd, session, task, env)
        else:
            cmd = self._build_cmd(session, task, env)
        # Only explicit launcher routes. A shell name, ticket metadata or
        # a configuration default cannot prove what this exec requested.
        mxc_requested = self._mxc_write or (
            task.readonly and sys.platform == "win32" and ("-c", 'windows.sandbox="mxc"') in pairwise(cmd)
        )
        # Snapshot the same per-turn selection as the argv builder before any
        # await. A failed spawn is not evidence that the worker was asked.
        yolo = yolo_requested(self.agent.session_meta)
        state = CodexTurnState()
        state.thread_id = session.native_session_id
        kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        if binding is not None:
            kwargs["executable"] = cmd[0]
        leaf: tuple[Path, Path, os.stat_result] | None = None
        if scope is not None:
            scope.verify(workspace)
            temp = tempfile.mkdtemp(prefix=".bridge-tmp-", dir=workspace)
            leaf = workspace, Path(temp), _direct_directory(Path(temp))
            # Use the trusted startup selection at the last configuration
            # layer. The ordinary Codex route retains its existing environment.
            for key in list(env):
                if key.upper() in {"CODEX_HOME", "CODEX_SQLITE_HOME"}:
                    del env[key]
            env.update(
                CODEX_HOME=str(scope.codex_home),
                CODEX_SQLITE_HOME=str(scope.codex_home),
                TEMP=temp,
                TMP=temp,
                TMPDIR=temp,
            )
        spawning = False
        picked_home: tuple[Path | None, str | None] = (None, None)
        try:
            env = self._enforce_spawn_env(env)
            if scope is not None and (
                not parent_context_is_worker(env)
                or any(Path(env.get(key, "")) != scope.codex_home for key in ("CODEX_HOME", "CODEX_SQLITE_HOME"))
                or any(env.get(key) != temp for key in ("TMP", "TEMP", "TMPDIR"))
            ):
                raise ValueError("MXC requires worker context, dedicated Codex Home and ticket temporary directory")
            append_event(
                session.session_id,
                "prompt_sent",
                {"text": task.message, "cmd": cmd[:8]},
                self.home,
            )
            async with launch_guard(binding, cmd[0]):
                if binding is not self.agent.pinned_codex:
                    raise FileNotFoundError("Codex Store binding changed; reload Bridge")
                if scope is not None:
                    scope.verify(workspace)
                    if binding is not None:
                        # Recheck the controlled launcher's gateway as well
                        # after the asynchronous Store verification.
                        scope.check_launcher(self.agent, self.env_config)
                spawning = True
                if self.observed_homes or session.codex_home_evidence is not None:
                    picked_home = launch_home(env, self.observed_homes)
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
        except (Exception, asyncio.CancelledError) as exc:
            # A cancelled or indeterminate launch can still have a live child.
            if scope is not None and leaf is not None and (not spawning or isinstance(exc, (OSError, ValueError))):
                scope.release_empty_temp(*leaf)
            raise
        self._procs[session.session_id] = proc
        if self._mxc_write:
            task.requested_permission_mode = "workspace_write_mxc"
        else:
            task.requested_permission_mode = "read_only" if task.readonly else "yolo" if yolo else "approve_for_me"
        self._cancelled.discard(session.session_id)
        if proc.pid:
            record_pid(
                self.home,
                session.session_id,
                proc.pid,
                process_create_time(proc.pid),
                process_image_name(proc.pid),
            )
        stderr_task = asyncio.create_task(self._drain_stderr(proc, session.session_id, state))
        rollout: asyncio.Task[None] | None = None
        task.last_active_step = "stream"
        watch = ToolWatch(task)
        loop_error: str | None = None
        observed_model = task.model or session.model
        observed_effort = codex_effort(task.effort or session.effort)

        def observe_thread() -> None:
            if (
                (self.observed_homes or session.codex_home_evidence is not None)
                and state.thread_id
                and not state.thread_conflict
                and state.thread_started
            ):
                observe_codex_thread(
                    session,
                    task,
                    picked_home,
                    mode="mxc_write" if self._mxc_write else "readonly" if task.readonly else "ordinary",
                    ignore_user_config="--ignore-user-config" in cmd,
                )

        try:
            await self._write_prompt(proc, task.message)
            assert proc.stdout is not None
            while True:
                try:
                    line = await proc.stdout.readline()
                except ValueError:
                    state.frame_loss = True
                    state.issues.add(f"Codex JSONL line exceeded the {STDIO_LIMIT // (1024 * 1024)} MiB stream limit")
                    await reap_subprocess(proc)
                    break
                except OSError:
                    state.frame_loss = True
                    state.issues.add("Codex JSONL stream interrupted")
                    await reap_subprocess(proc)
                    break
                if not line:
                    break
                if not line.strip():
                    continue
                try:
                    raw = line.decode("utf-8").rstrip()
                    obj = json.loads(raw, object_pairs_hook=state.decode_object)
                except UnicodeDecodeError:
                    state.frame_loss = True
                    state.issues.add("invalid UTF-8 in Codex JSONL stream")
                    append_event(session.session_id, "raw", {"malformed": True}, self.home)
                    continue
                except (ValueError, RecursionError) as exc:
                    state.frame_loss = True
                    state.issues.add("malformed or truncated Codex JSONL frame")
                    if isinstance(exc, json.JSONDecodeError) and watch.truncated_tool(raw):
                        append_event(session.session_id, "raw", {"truncated_tool": True}, self.home)
                        continue
                    # Broken JSON can contain arbitrary partial arguments.
                    append_event(session.session_id, "raw", {"malformed": True}, self.home)
                    continue
                if not isinstance(obj, dict):
                    state.frame_loss = True
                    state.issues.add("invalid Codex JSONL frame")
                    append_event(session.session_id, "raw", {"malformed": True}, self.home)
                    continue
                # Account for the triggering completion exactly once before
                # the watchdog can interrupt delivery of this turn.
                apply_codex_event(state, obj, task_id=task.task_id, session_id=task.session_id)
                if state.thread_conflict:
                    # Never publish the other thread's data as this session's
                    # transcript, tool progress, or result (including on cancel).
                    await interrupt_then_reap(proc)
                    break
                if attributable(state):
                    if (
                        obj.get("type") == "error"
                        and obj.get("will_retry", True) is True
                        and obj.get("session_id", session.session_id) == session.session_id
                        and reconnecting(obj.get("message"))
                    ):
                        mark_worker_activity(session.session_id, self.home)
                    if obj.get("type") == "turn.started" and rollout is None and self.agent.stall_timeout_sec:
                        rollout = asyncio.create_task(
                            watch_rollout(
                                default_codex_home(env),
                                state,
                                lambda: mark_worker_activity(session.session_id, self.home),
                                self.agent.stall_timeout_sec,
                            ),
                            name=f"codex-rollout-{task.task_id}",
                        )
                if obj.get("type") in {"turn.started", "thread.started"} and task.last_active_step == "stream":
                    task.last_active_step = "turn_started"
                    if task._progress is not None:
                        task._progress()
                try:
                    watch.codex(obj)
                except ToolLoopAborted as exc:
                    state.frame_loss = True
                    loop_error = str(exc)
                    await interrupt_then_reap(proc)
                    break
                event = str(obj.get("type") or "")
                event_type = "raw"
                if event == "item.completed":
                    raw_item = obj.get("item")
                    item: dict[str, Any] = raw_item if isinstance(raw_item, dict) else {}
                    item_type = str(item.get("type") or "")
                    if item_type == "agent_message":
                        event_type = "message_chunk"
                    elif item_type == "file_change":
                        event_type = "tool_call"
                elif event in {"turn.failed", "error"}:
                    event_type = "error"
                data: dict[str, Any] = {"payload": obj} if len(raw) < 4000 else {"truncated": True}
                if event_type == "message_chunk" or (event == "item.completed" and item_type == "command_execution"):
                    data.update(task_id=task.task_id, event_index=state.event_index)
                append_event(session.session_id, event_type, data, self.home)
            if rollout is not None:
                rollout.cancel()
            try:
                await asyncio.wait_for(proc.wait(), timeout=60)
            except TimeoutError:
                state.frame_loss = True
                state.issues.add("Codex did not exit after closing stdout")
                log.warning("codex stdout closed but process lingered; killing %s", proc.pid)
                await reap_subprocess(proc)
            stderr_tail, stderr_clipped = await stderr_task
            stop_reason, error, warnings = finalize_codex_turn(
                state,
                cancelled=session.session_id in self._cancelled,
                returncode=proc.returncode,
                stderr=stderr_tail,
                loop_error=loop_error,
                stderr_clipped=stderr_clipped,
            )
            if loop_error:
                # Registry replaces task.warnings when it saves a TurnResult.
                # Keep the guard's sanitized last three steps in the full receipt.
                warnings = [*task.warnings, *warnings]
            if stop_reason == "end_turn":
                session.native_session_id = state.thread_id
            elif state.agent_messages:
                warnings.append("Partial Codex response: verify the work before retrying")

            if stop_reason in {"error", "needs_verification"}:
                # A rejected launch before any work is a known failure. After
                # admission, a missing terminal frame can hide side effects.
                rejected = (
                    task.last_active_step == "stream"
                    and not state.turn_completed
                    and not state.agent_messages
                    and (state.errors or (proc.returncode and proc.returncode > 0 and stderr_tail.strip()))
                )
                if not state.thread_conflict:
                    stop_reason = "error" if state.turn_failed or rejected else "needs_verification"
                append_event(session.session_id, "error", {"error": redact_diagnostic(error or "")}, self.home)
            else:
                append_event(session.session_id, "turn_end", {"stop_reason": stop_reason}, self.home)

            observe_thread()
            partial = stop_reason != "end_turn"
            text = "\n\n".join(state.agent_messages) if partial else state.text
            return TurnResult(
                text=text,
                benign_platform_noise=benign_platform_noise(
                    mxc_commands=state.drive_noise_candidates if mxc_requested else 0,
                    stderr=stderr_tail,
                    confirmed=(
                        not partial
                        and type(proc.returncode) is int
                        and proc.returncode == 0
                        and not stderr_clipped
                        and state.clean_completion
                    ),
                ),
                codex_final=state.final_source(task.task_id, task.session_id, text) if partial else None,
                codex_empty_failure_exit=state.empty_failure_exit(proc.returncode)
                if stop_reason == "error" and not stderr_tail and not stderr_clipped
                else None,
                codex_commands=state.command_summary(task.task_id, task.session_id),
                files_changed=sorted(state.files),
                stop_reason=stop_reason,
                error=error,
                usage=state.usage,
                native_session_id=state.thread_id,
                warnings=warnings,
                observed_model=observed_model,
                observed_effort=observed_effort,
            )
        except asyncio.CancelledError:
            await interrupt_then_reap(proc)
            observe_thread()
            append_event(session.session_id, "turn_end", {"stop_reason": "cancelled"}, self.home)
            state.frame_loss = True
            return TurnResult(
                text="\n\n".join(state.agent_messages),
                codex_commands=state.command_summary(task.task_id, task.session_id),
                files_changed=sorted(state.files),
                stop_reason="cancelled",
                warnings=["Partial Codex response: turn cancelled"] if state.agent_messages else [],
                native_session_id=state.thread_id,
                usage=state.usage,
                observed_model=observed_model,
                observed_effort=observed_effort,
            )
        except Exception:
            await reap_subprocess(proc)
            raise
        finally:
            if rollout is not None:
                rollout.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await rollout
            if scope is not None and leaf is not None and type(getattr(proc, "returncode", None)) is int:
                scope.release_empty_temp(*leaf)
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
