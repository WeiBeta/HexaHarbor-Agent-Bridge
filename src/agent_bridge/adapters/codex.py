from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any

from agent_bridge.adapters.base import STDIO_LIMIT, Adapter
from agent_bridge.codex_exec import (
    CodexTurnState,
    apply_codex_event,
    build_codex_exec_argv,
    codex_effort,
    exec_supports,
    finalize_codex_turn,
    gateway_overrides,
    resolve_codex_command,
    yolo_requested,
)
from agent_bridge.codex_mxc import pinned_command, prepare_environment, require_private_temp, validate_trial
from agent_bridge.codex_mxc_ticket import binding
from agent_bridge.diagnostics import redact_diagnostic
from agent_bridge.models import Session, Task, TurnResult
from agent_bridge.processes import (
    drop_pid,
    interrupt_then_reap,
    process_create_time,
    process_image_name,
    reap_subprocess,
    record_pid,
)
from agent_bridge.transcript import append_event
from agent_bridge.turn_guard import ToolLoopAborted, ToolWatch
from agent_bridge.worker_env import build_worker_env

log = logging.getLogger(__name__)

STDERR_TAIL_LIMIT = 16000


class CodexAdapter(Adapter):
    resident = False

    def __init__(self, agent, home: Path, env_config=None) -> None:
        super().__init__(agent, home, env_config)
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._cancelled: set[str] = set()

    async def ensure_session(self, session: Session) -> None:
        return None

    def _worker_env(self) -> dict[str, str]:
        return build_worker_env(self.agent.env, config=self.env_config, worker_context=True, home=self.home)

    def _base_cmd(self, env: dict[str, str] | None = None) -> list[str]:
        return resolve_codex_command(self.agent.command, self.agent.fallback_commands, env=env)

    def _build_cmd(self, session: Session, task: Task, env: dict[str, str] | None = None) -> list[str]:
        trial = self.agent.codex_mxc_trial and not task.readonly
        if trial:
            validate_trial(self.home, Path(task.cwd), self.agent)
            if task.cwd != session.cwd or self.agent.config_overrides or yolo_requested(self.agent.session_meta):
                raise ValueError("conflicting MXC trial launch options")
            command = pinned_command(self.agent)
        else:
            command = self._base_cmd(env)
        supports_flag = exec_supports(command, "--no-subagents")
        if trial and (not supports_flag or not exec_supports(command, "--sandbox")):
            raise ValueError("MXC trial requires --no-subagents and --sandbox")
        if not supports_flag:
            log.warning("Codex exec lacks --no-subagents; subagent disablement not confirmed")
        if task.readonly and not exec_supports(command, "--sandbox"):
            raise ValueError("Codex exec does not advertise --sandbox; readonly turn refused")
        overrides = list(self.agent.config_overrides)
        if self.agent.codex_gateway_passthrough:
            overrides.extend(gateway_overrides(self.agent.codex_gateway_path, env))
        return build_codex_exec_argv(
            command,
            readonly=task.readonly,
            mxc_write=trial,
            no_subagents=supports_flag,
            cwd=task.cwd or session.cwd,
            model=task.model or session.model,
            effort=task.effort or session.effort,
            resume_id=session.native_session_id,
            yolo=yolo_requested(self.agent.session_meta),
            config_overrides=overrides,
        )

    async def _drain_stderr(self, proc: asyncio.subprocess.Process, session_id: str) -> tuple[str, bool]:
        """Keep draining even after a huge diagnostic, or a full pipe can block exit."""
        if proc.stderr is None:
            return "", False
        tail = b""
        clipped = False
        try:
            while block := await proc.stderr.read(64 * 1024):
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
        trial = self.agent.codex_mxc_trial and not task.readonly
        gate = binding(self.home, self.agent)
        proof = None
        if gate is not None and (not trial or task._mxc_round not in (1, 2)):
            raise ValueError("MXC diagnostic launch lacks a registry-authorized turn")
        if trial and gate is None:
            validate_trial(self.home, Path(task.cwd), self.agent)
            # Reject the known platform gap before allocating a leaf, probing a
            # CLI, resolving host settings or publishing any prompt event.
            require_private_temp()
        env = self._worker_env()
        if gate is not None and task._mxc_round is not None:
            proof = gate.reserve(task._mxc_round, task, session, env)
        elif trial:
            prepare_environment(env, task.task_id)
        cmd = self._build_cmd(session, task, env)
        if proof:
            proof.seal_launch(cmd, env)
        # Snapshot the same per-turn selection as the argv builder before any
        # await. A failed spawn is not evidence that the worker was asked.
        yolo = yolo_requested(self.agent.session_meta)
        state = CodexTurnState()
        state.thread_id = session.native_session_id
        env = self._enforce_spawn_env(env)
        if trial and any(name not in env for name in ("TEMP", "TMP", "TMPDIR", "CODEX_HOME")):
            raise ValueError("MXC trial environment policy conflict")
        if proof:
            proof.recheck_spawn(cmd, env)
        kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        append_event(
            session.session_id,
            "prompt_sent",
            {"text": task.message, "cmd": cmd[:8]},
            self.home,
        )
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
        task.requested_permission_mode = (
            "workspace_write_mxc" if trial else "read_only" if task.readonly else "yolo" if yolo else "approve_for_me"
        )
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
        task.last_active_step = "stream"
        watch = ToolWatch(task)
        loop_error: str | None = None
        observed_model = task.model or session.model
        observed_effort = codex_effort(task.effort or session.effort)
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
                    if proof:
                        raise ValueError("MXC diagnostic invalid UTF-8") from None
                    state.frame_loss = True
                    state.issues.add("invalid UTF-8 in Codex JSONL stream")
                    append_event(session.session_id, "raw", {"malformed": True}, self.home)
                    continue
                except (ValueError, RecursionError) as exc:
                    if proof:
                        raise ValueError("MXC diagnostic malformed JSONL") from None
                    state.frame_loss = True
                    state.issues.add("malformed or truncated Codex JSONL frame")
                    if isinstance(exc, json.JSONDecodeError) and watch.truncated_tool(raw):
                        append_event(session.session_id, "raw", {"truncated_tool": True}, self.home)
                        continue
                    # Broken JSON can contain arbitrary partial arguments.
                    append_event(session.session_id, "raw", {"malformed": True}, self.home)
                    continue
                if not isinstance(obj, dict):
                    if proof:
                        raise ValueError("MXC diagnostic invalid JSONL frame")
                    state.frame_loss = True
                    state.issues.add("invalid Codex JSONL frame")
                    append_event(session.session_id, "raw", {"malformed": True}, self.home)
                    continue
                # Account for the triggering completion exactly once before
                # the watchdog can interrupt delivery of this turn.
                apply_codex_event(state, obj, task_id=task.task_id, session_id=task.session_id)
                if proof:
                    if state.thread_conflict or state.frame_loss or state.issues:
                        raise ValueError("MXC diagnostic stopped on uncertain frame")
                    proof.event(obj)
                if state.thread_conflict:
                    # Never publish the other thread's data as this session's
                    # transcript, tool progress, or result (including on cancel).
                    await interrupt_then_reap(proc)
                    break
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
            if proof:
                proof.finish(
                    state.thread_id,
                    state.text,
                    stop_reason,
                    bool(
                        state.thread_conflict
                        or state.frame_loss
                        or state.issues
                        or error
                        or stderr_tail
                        or stderr_clipped
                        or not state.thread_started
                        or not state.turn_completed
                        or proc.returncode != 0
                    ),
                )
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

            partial = stop_reason != "end_turn"
            text = "\n\n".join(state.agent_messages) if partial else state.text
            return TurnResult(
                text=text,
                codex_final=state.final_source(task.task_id, task.session_id, text) if partial else None,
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
