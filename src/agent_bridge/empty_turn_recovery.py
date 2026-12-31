"""Manual recovery eligibility for a settled Codex failure.

Only call this with a genuine Bridge result and independently verified host
records. Bridge cannot authenticate a provider incident, an activity audit,
or a debit on the host's behalf. This module never dispatches a turn.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

_BINDING = ("task_id", "session_id", "native_session_id")
_ROUTE = ("agent", "cwd", "requested_permission_mode", "readonly", "model", "effort")
_ACTIVITY = ("tool_starts", "deliveries", "writes")
_PERMISSIONS = {"read_only", "approve_for_me", "yolo", "workspace_write_mxc"}


def _instant(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(value)
        return when if when.utcoffset() is not None else None
    except (ValueError, TypeError, OverflowError):
        return None


def _bound_evidence(report: Mapping[str, Any], key: str, bridge: Mapping[str, Any]) -> Mapping[str, Any]:
    item = report.get(key)
    if (
        isinstance(item, Mapping)
        and isinstance(item.get("evidence_ref"), str)
        and item["evidence_ref"].strip()
        and all(isinstance(bridge.get(k), str) and bridge[k] and item.get(k) == bridge[k] for k in _BINDING)
    ):
        return item
    return {}


def _new_request_id(candidate: Any, original: Any) -> bool:
    if not isinstance(candidate, str):
        return False
    try:
        return str(UUID(candidate)) == candidate and (original is None or UUID(original) != UUID(candidate))
    except (ValueError, TypeError, AttributeError):
        return False


def _budget_ready(debit: Mapping[str, Any], bridge: Mapping[str, Any], now: datetime) -> bool:
    before, after, limit = (debit.get(key) for key in ("attempts_before", "attempts_after", "attempt_limit"))
    deadline = _instant(debit.get("deadline"))
    window = debit.get("minimum_window_sec")
    return (
        type(before) is type(after) is type(limit) is int
        and 0 <= before < after == before + 1 <= limit
        and type(window) is int
        and 0 < window <= 86400
        and deadline is not None
        and deadline - now >= timedelta(seconds=window)
        and debit.get("state") == "durably_reserved"
        and _new_request_id(debit.get("new_request_id"), bridge.get("original_request_id"))
    )


def empty_turn_recovery_blocks(result: Mapping[str, Any], host: Mapping[str, Any], *, now: datetime) -> tuple[str, ...]:
    """Return failed gates. An empty tuple permits a manual decision, not dispatch.

    The host must obtain the independent records described in SETUP.md; a
    worker, prompt, transcript excerpt, or caller checkbox cannot supply them.
    """
    if now.utcoffset() is None:
        raise ValueError("now must include the host clock's UTC offset")
    observation = result.get("retry_evidence")
    bridge = observation if isinstance(observation, Mapping) else {}
    provider = _bound_evidence(host, "provider", bridge)
    activity = _bound_evidence(host, "activity", bridge)
    route = _bound_evidence(host, "route", bridge)
    debit = _bound_evidence(host, "debit", bridge)
    retry_at = _instant(provider.get("retry_not_before"))
    finished = _instant(result.get("finished_at"))
    worker_exit = bridge.get("worker_exit_code")
    permission = bridge.get("requested_permission_mode")
    gates = {
        "upstream_transient_429": (
            provider.get("source") == "upstream_response"
            and type(provider.get("http_status")) is int
            and provider["http_status"] == 429
            and provider.get("classification") == "transient_rate_limit"
        ),
        "durable_failure_and_worker_exit": (
            result.get("status") == "failed"
            and result.get("persisted") is True
            and bridge.get("source") == "codex_exec_empty_terminal_failure"
            and type(worker_exit) is int
            and worker_exit > 0
            and all(result.get(key) == bridge.get(key) for key in ("task_id", "session_id"))
        ),
        "independent_no_side_effects": (
            result.get("result_integrity") == "verified"
            and type(result.get("result_bytes")) is int
            and result["result_bytes"] == 0
            and activity.get("source") == "complete_host_activity_audit"
            and all(type(activity.get(key)) is int and activity[key] == 0 for key in _ACTIVITY)
        ),
        "same_live_route": (
            route.get("source") == "live_host_binding"
            and route.get("owner_and_native_thread") == "same_and_resumable"
            and isinstance(permission, str)
            and permission in _PERMISSIONS
            and type(bridge.get("readonly")) is bool
            and (permission == "read_only") == bridge["readonly"]
            and all(key in route and key in bridge and route[key] == bridge[key] for key in _ROUTE)
            and type(route.get("readonly")) is bool
        ),
        "durable_budget_and_cooldown": (
            retry_at is not None
            and finished is not None
            and finished <= now
            and retry_at <= now
            and _budget_ready(debit, bridge, now)
        ),
    }
    return tuple(gate for gate, ready in gates.items() if not ready)
