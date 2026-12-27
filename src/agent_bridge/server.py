from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import ToolAnnotations
from pydantic import StrictBool

from agent_bridge.adapters.agy_shell import AgyShellConfigError
from agent_bridge.adapters.codex import MxcWriteRoot
from agent_bridge.logging_setup import setup_logging
from agent_bridge.models import DEFAULT_WAIT_SEC
from agent_bridge.paths import ensure_home
from agent_bridge.registry import RESULT_PAGE_MAX_CHARS, Registry

READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    open_world_hint=False,
    idempotent_hint=True,
)


_mxc_root: ContextVar[MxcWriteRoot | None] = ContextVar("codex_mxc_write_root", default=None)


def run_mxc_stdio(root: MxcWriteRoot) -> None:
    """Bind the trusted selection to this stdio lifespan, never to tool inputs."""
    token = _mxc_root.set(root)
    try:
        mcp.run(transport="stdio")
    finally:
        _mxc_root.reset(token)


@asynccontextmanager
async def lifespan(_server: MCPServer[Registry]) -> AsyncIterator[Registry]:
    root = _mxc_root.get()
    if root is not None:
        root.verify(root.root)
    home = ensure_home(root.home if root else None)
    setup_logging(home)
    registry = Registry.create(home, mxc_root=root)
    await registry.start()
    try:
        yield registry
    finally:
        await registry.stop()


# Injected into the coordinator's context at the MCP handshake — concise,
# neutral bridge protocol rules (no hardcoded worker routing bias).
INSTRUCTIONS = (
    "Agent Bridge is a neutral local multi-agent communication bridge.\n"
    "Hard rules: reach workers only through these MCP tools — never launch "
    "worker CLIs or GUIs directly. dispatch_task.cwd and dispatch_ticket.cwd "
    "must be the explicitly assigned existing task workspace (absolute). "
    "Do not infer it from the Bridge install directory or the coordinator's own directory. "
    "Follow-up cwd must match the existing session.\n"
    "Call list_agents first to discover available workers and read "
    "coordinator.mode, coordinator.instructions, coordinator.runtime_context, "
    "coordinator.dispatch_enabled, and coordinator.managed_work_root when configured. "
    "Use the local instructions for workspace selection. Stop if the assigned workspace is unavailable. "
    "Each agents[] row includes quota "
    "(ok/exhausted/unknown): unknown means Bridge could not read it, not that "
    "it is empty; an exhausted worker will likely fail. Quota is advisory "
    "information, not a routing rule — the active agent model and "
    "coordinator.instructions decide routing.\n"
    "Use dispatch_ticket for single-call ticket dispatch and automatic "
    "structured receipt collection (or use dispatch_task + wait_task + "
    "get_result for parallel fan-out; a wait_task timeout is not failure, "
    "call it again). Pass the same session_id to continue a worker "
    "conversation, and verify workspace changes via files_changed and git diff.\n"
    "For an inbox, attach routing metadata and wait_next_event. Deliver task_done "
    "before ack_task. Acknowledge each completion once. Use list_active_tasks on handover. "
    "On needs_verification, check side effects before considering any retry.\n"
    "If dispatch_enabled is false (runtime_context is worker), this Bridge "
    "was inherited inside a worker process — do not call dispatch_ticket, "
    "dispatch_task, set_preferences, cancel_task, ack_task, or end_session."
)

mcp = MCPServer[Registry]("agent-bridge", instructions=INSTRUCTIONS, lifespan=lifespan)


def _registry(ctx: Context) -> Registry:
    lifespan_ctx = ctx.request_context.lifespan_context
    if isinstance(lifespan_ctx, Registry):
        lifespan_ctx.touch_activity()
        return lifespan_ctx
    raise RuntimeError("Agent Bridge registry is not available")


def _error(exc: Exception) -> dict[str, Any]:
    result: dict[str, Any] = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "error_type": type(exc).__name__}
    if isinstance(exc, AgyShellConfigError):
        result["failure"] = exc.failure.model_dump(mode="json")
        if result["failure"].get("retry_after_sec") is None:
            result["failure"].pop("retry_after_sec", None)
    return result


@mcp.tool(annotations=READ_ONLY)
async def list_agents(ctx: Context, include_models: bool = False) -> dict[str, Any]:
    """Call first for workers, env, coordinator rules and optional CLI model IDs. Advisory quota: ok | exhausted | unknown never affects available. Check shared and model-specific remaining_percent and resets_at. Unknown means no evidence."""
    try:
        registry = _registry(ctx)
        agents = await registry.list_agents(include_models=include_models)
        return {
            "ok": True,
            "agents": agents,
            "env": await registry.env_status(),
            "coordinator": registry.coordinator_status(),
        }
    except Exception as exc:
        return _error(exc)


@mcp.tool()
async def set_preferences(
    ctx: Context,
    mode: str | None = None,
    instructions: str | None = None,
) -> dict[str, Any]:
    """Only for lasting user preferences. Merge existing instructions before replacing them. Modes: manual/auto/eager. Requires coordinator dispatch permission."""
    try:
        result = _registry(ctx).set_preferences(mode=mode, instructions=instructions)
        return {"ok": True, **result}
    except Exception as exc:
        return _error(exc)


@mcp.tool()
async def dispatch_task(
    ctx: Context,
    agent: str,
    message: str,
    cwd: str,
    session_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    title: str | None = None,
    user_requested: bool = False,
    request_id: str | None = None,
    metadata: dict[str, str] | None = None,
    readonly: StrictBool = False,
) -> dict[str, Any]:
    """Start an assigned turn in existing absolute cwd. Set user_requested only for explicit requests (required in manual mode). Continue via session_id. Use the same UUID request_id and original arguments on all retries. metadata: up to 16 string pairs, 512 chars each. No readonly key. xhigh: agy/codex. readonly: Codex only."""
    try:
        result = await _registry(ctx).dispatch_task(
            agent=agent,
            message=message,
            cwd=cwd,
            session_id=session_id,
            model=model,
            effort=effort,
            title=title,
            user_requested=user_requested,
            request_id=request_id,
            metadata=metadata,
            readonly=readonly,
        )
        return {"ok": True, **result}
    except Exception as exc:
        return _error(exc)


@mcp.tool()
async def dispatch_ticket(
    ctx: Context,
    message: str,
    cwd: str,
    agent: str = "antigravity",
    ticket_id: str | None = None,
    session_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    title: str | None = None,
    timeout_sec: float = 480.0,
    max_chars: int = RESULT_PAGE_MAX_CHARS,
    user_requested: bool = False,
    request_id: str | None = None,
    metadata: dict[str, str] | None = None,
    readonly: StrictBool = False,
) -> dict[str, Any]:
    """Dispatch and wait for a structured receipt. Same workspace, metadata and retry rules as dispatch_task. On timeout continue with wait_task."""
    try:
        result = await _registry(ctx).dispatch_ticket(
            agent=agent,
            message=message,
            cwd=cwd,
            ticket_id=ticket_id,
            session_id=session_id,
            model=model,
            effort=effort,
            title=title,
            timeout_sec=timeout_sec,
            max_chars=max_chars,
            user_requested=user_requested,
            request_id=request_id,
            metadata=metadata,
            readonly=readonly,
        )
        return {"ok": True, **result}
    except Exception as exc:
        return _error(exc)


@mcp.tool(annotations=READ_ONLY)
async def wait_task(ctx: Context, task_id: str, timeout_sec: float = DEFAULT_WAIT_SEC) -> dict[str, Any]:
    """Wait until a task finishes or timeout_sec elapses (default 180). Timeout is not failure; call wait_task again. Stay under the host MCP tool timeout (Codex tool_timeout_sec, typically 600). Payloads carry silent_for_sec / stall_timeout_sec and files_changed_state (pending, collected, or unavailable)."""
    try:
        result = await _registry(ctx).wait_task(task_id, timeout_sec=timeout_sec)
        return {"ok": True, **result}
    except Exception as exc:
        return _error(exc)


@mcp.tool(annotations=READ_ONLY)
async def check_task(ctx: Context, task_id: str) -> dict[str, Any]:
    """Read task status, silence and activity. Finalization stays in-flight until settlement. Check files_changed_state before trusting changed paths."""
    try:
        return {"ok": True, **await _registry(ctx).check_task(task_id)}
    except Exception as exc:
        return _error(exc)


@mcp.tool(annotations=READ_ONLY)
async def get_result(
    ctx: Context,
    task_id: str,
    cursor: int = 0,
    max_chars: int = RESULT_PAGE_MAX_CHARS,
) -> dict[str, Any]:
    """Read result and changed paths. Continue with next_cursor while has_more. Missing evidence never justifies blind replay."""
    try:
        return {
            "ok": True,
            **await _registry(ctx).get_result(task_id, cursor=cursor, max_chars=max_chars),
        }
    except Exception as exc:
        return _error(exc)


@mcp.tool(annotations=READ_ONLY)
async def get_transcript(
    ctx: Context,
    session_id: str,
    offset: int = 0,
    limit: int = 50,
    kinds: str | None = None,
) -> dict[str, Any]:
    """Paged session transcript. kinds is an optional comma-separated event type list."""
    try:
        kind_list = [item.strip() for item in kinds.split(",") if item.strip()] if kinds else None
        return {
            "ok": True,
            **_registry(ctx).get_transcript(session_id, offset=offset, limit=limit, kinds=kind_list),
        }
    except Exception as exc:
        return _error(exc)


@mcp.tool()
async def cancel_task(ctx: Context, task_id: str) -> dict[str, Any]:
    """Cancel an in-flight worker turn. ACP sessions are cancelled; agy processes are killed. Rejected when coordinator.dispatch_enabled is false."""
    try:
        return {"ok": True, **await _registry(ctx).cancel_task(task_id)}
    except Exception as exc:
        return _error(exc)


@mcp.tool(annotations=READ_ONLY)
async def list_sessions(ctx: Context, active_only: bool = False) -> dict[str, Any]:
    """List sessions owned by this Bridge instance and report live siblings."""
    try:
        registry = _registry(ctx)
        return {
            "ok": True,
            **(await registry.session_scope()),
            "sessions": registry.list_sessions(active_only=active_only),
        }
    except Exception as exc:
        return _error(exc)


@mcp.tool()
async def end_session(ctx: Context, session_id: str) -> dict[str, Any]:
    """Shut down a worker session process and mark it dead. Rejected when coordinator.dispatch_enabled is false."""
    try:
        return {"ok": True, **await _registry(ctx).end_session(session_id)}
    except Exception as exc:
        return _error(exc)


@mcp.tool(annotations=READ_ONLY)
async def wait_next_event(
    ctx: Context,
    timeout_sec: float = 45.0,
    filter_agent: str | None = None,
    exclude_task_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Wait 1-180s for the oldest unacked completion, optionally skipping excluded task IDs. Ack only after handling it."""
    try:
        return {
            "ok": True,
            **await _registry(ctx).wait_next_event(timeout_sec, filter_agent, exclude_task_ids),
        }
    except Exception as exc:
        return _error(exc)


@mcp.tool()
async def ack_task(ctx: Context, task_id: str, end_session: bool = False) -> dict[str, Any]:
    """Acknowledge a finished task once and optionally close its idle local session."""
    try:
        return await _registry(ctx).ack_task(task_id, end_session)
    except Exception as exc:
        return _error(exc)


@mcp.tool(annotations=READ_ONLY)
async def list_active_tasks(ctx: Context, include_unacked: bool = True) -> dict[str, Any]:
    """List in-flight and optionally unacked tasks in this home."""
    try:
        return {"ok": True, **await _registry(ctx).list_active_tasks(include_unacked)}
    except Exception as exc:
        return _error(exc)


def main() -> None:
    from agent_bridge.cli import main as cli_main

    cli_main()


if __name__ == "__main__":
    main()
