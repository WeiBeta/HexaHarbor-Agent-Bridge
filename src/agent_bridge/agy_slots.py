"""Daily AGY empty-project rotation, Bridge admission guards and cleanup receipts."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import ntpath
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import AsyncExitStack, ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, Protocol, TypeGuard

import psutil

from agent_bridge import agy_slot_worker
from agent_bridge.config import (
    AgentConfig,
    AgySlotConfig,
    AgySlotSpec,
    EnvConfig,
    load_config,
    resolve_rotation_timezone,
)
from agent_bridge.models import ProcState, Session, Task, TaskStatus, iso
from agent_bridge.paths import agy_slot_receipts_path, agy_slots_dir, pids_path, state_path
from agent_bridge.persist import FileLockTimeout, atomic_write_json, file_lock, read_json_strict
from agent_bridge.processes import resolve_command
from agent_bridge.worker_env import build_worker_env, enforce_env_deny

log = logging.getLogger(__name__)

CLEANUP_LOCK_TIMEOUT_SEC = 5.0
ADMISSION_TIMEOUT_SEC = 15.0
MAX_CLEANUP_BATCHES = agy_slot_worker.MAX_CLEANUP_BATCHES
_WINDOWS_RESIDUALS = sys.platform == "win32"
WORKER_COMMAND = "python cleanup_worker.py request.json result.json"
_MISSING_REGISTRATION = "project registration is missing"
BINDING_RELEASE_PREFIX = "binding-release:"


class SlotConfigError(ValueError):
    """Raised when AGY slot configuration or request parameters are invalid (HTTP 400)."""


class SlotCleanupConflictError(RuntimeError):
    """Raised when Drain Guard or concurrency lock blocks a live cleanup (HTTP 409)."""

    def __init__(self, message: str, payload: dict[str, Any]) -> None:
        super().__init__(message)
        self.payload = payload


@dataclass(frozen=True)
class SlotTiming:
    spec: AgySlotSpec
    is_active: bool
    days_since_active: int
    last_active_end: datetime | None
    cooling_elapsed_hours: float
    grace_remaining_hours: float
    grace_until: datetime | None = None
    calendar_day: bool = False

    def cooling(self, now: datetime) -> bool:
        return self.grace_until is not None and now.astimezone(UTC) < self.grace_until

    @property
    def role(self) -> Literal["active_today", "protected_yesterday", "cleanup_eligible"]:
        if self.is_active:
            return "active_today"
        return "protected_yesterday" if self.days_since_active == 1 else "cleanup_eligible"


@dataclass(frozen=True)
class CleanerRequest:
    slot: str
    project_id: str
    allowed_project_ids: tuple[str, ...]
    cutoff_utc: datetime
    dry_run: bool
    operation_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    batch_number: int = 1
    target_ids: tuple[str, ...] | None = None

    @property
    def identity(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "slot": self.slot,
            "project_id": self.project_id,
            "dry_run": self.dry_run,
            "batch_number": self.batch_number,
            "cutoff_utc": self.cutoff_utc.astimezone(UTC).isoformat(),
        }


@dataclass(frozen=True)
class CleanerExecutionResult:
    ok: bool
    checked: int = 0
    deleted: int = 0
    would_delete: int = 0
    deleted_ids: tuple[str, ...] = ()
    would_delete_ids: tuple[str, ...] = ()
    skipped_running: int = 0
    skipped_recent: int = 0
    errors: tuple[str, ...] = ()
    eligible_ids: tuple[str, ...] = ()
    skipped_unverified: int = 0
    outcome_unknown: bool = False
    worker_receipt_valid: bool = False
    rejected_delete_ids: tuple[str, ...] = ()
    unconfirmed_delete_ids: tuple[str, ...] = ()
    batch_number: int | None = None
    self_conversation_id: str | None = None
    http_200_ids: tuple[str, ...] = ()
    has_more: bool = False
    worker_elapsed_ms: int | None = None
    process_exited: bool = False
    profile_matches: bool = False
    verified_identity: tuple[str, str, str, bool, int] | None = None


class CleanerRunner(Protocol):
    def __call__(
        self,
        request: CleanerRequest,
        *,
        agent_cfg: AgentConfig,
        home: Path,
        env_config: EnvConfig | None = None,
    ) -> CleanerExecutionResult: ...


def _ensure_aware(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now


def select_active_slot(slot_cfg: AgySlotConfig, *, now: datetime | None = None) -> AgySlotSpec | None:
    """Return today's active AGY slot according to ``rotation_tz``, or None when disabled."""
    _, timings = compute_slot_schedule(slot_cfg, now=now)
    return next((slot.spec for slot in timings if slot.is_active), None)


def compute_slot_schedule(
    slot_cfg: AgySlotConfig,
    *,
    now: datetime | None = None,
) -> tuple[datetime, list[SlotTiming]]:
    """Compute local timestamp and per-slot rotation/cooling windows."""
    tz = None if slot_cfg.rotation_tz.lower() == "local" else resolve_rotation_timezone(slot_cfg.rotation_tz)
    local_now = _ensure_aware(now).astimezone(tz)
    if not slot_cfg.enabled or not slot_cfg.slots:
        return local_now, []

    slot_count = len(slot_cfg.slots)
    local_day = local_now.date()
    active_idx = local_day.toordinal() % slot_count
    calendar_day = slot_cfg.rotation_policy == "calendar_day"
    grace_hours = float(slot_cfg.grace_hours)
    timings: list[SlotTiming] = []
    for idx, spec in enumerate(slot_cfg.slots):
        if idx == active_idx:
            timings.append(
                SlotTiming(
                    spec=spec,
                    is_active=True,
                    days_since_active=0,
                    last_active_end=None,
                    cooling_elapsed_hours=0.0,
                    grace_remaining_hours=0.0 if calendar_day else grace_hours,
                    calendar_day=calendar_day,
                )
            )
            continue
        days_ago = (active_idx - idx) % slot_count
        last_active_day = local_day - timedelta(days=days_ago)
        end_day = last_active_day + timedelta(days=1)
        # astimezone() resolves the OS offset at that midnight when using local time.
        last_active_end = datetime.combine(end_day, datetime.min.time(), tzinfo=tz).astimezone(tz)
        if calendar_day:
            eligible_day = last_active_day + timedelta(days=2)
            grace_until = datetime.combine(eligible_day, datetime.min.time(), tzinfo=tz).astimezone(UTC)
        else:
            grace_until = last_active_end.astimezone(UTC) + timedelta(hours=slot_cfg.grace_hours)
        elapsed_hours = max(
            0.0,
            (local_now.astimezone(UTC) - last_active_end.astimezone(UTC)).total_seconds() / 3600.0,
        )
        remaining_hours = max(0.0, (grace_until - local_now.astimezone(UTC)).total_seconds() / 3600)
        timings.append(
            SlotTiming(
                spec=spec,
                is_active=False,
                days_since_active=days_ago,
                last_active_end=last_active_end,
                cooling_elapsed_hours=round(elapsed_hours, 3),
                grace_remaining_hours=remaining_hours,
                grace_until=grace_until,
                calendar_day=calendar_day,
            )
        )
    return local_now, timings


class SlotGuardError(RuntimeError):
    """A prerequisite for admission or cleanup could not be established."""


def validate_slot_state(raw: Any) -> tuple[list[Session], list[Task]]:
    if not isinstance(raw, dict) or not all(isinstance(raw.get(k), list) for k in ("sessions", "tasks")):
        raise SlotGuardError("Bridge state is missing or incomplete")
    try:
        sessions = [Session.model_validate(row) for row in raw["sessions"]]
        tasks = [Task.model_validate(row) for row in raw["tasks"]]
    except ValueError:
        raise SlotGuardError("Bridge session or task record is invalid") from None
    if "agy_slot_epoch" in raw and not agy_slot_worker.is_canonical_uuid(raw["agy_slot_epoch"]):
        raise SlotGuardError("Bridge state generation is invalid")
    releases = raw.get("agy_binding_release_epochs", {})
    if not isinstance(releases, dict) or not all(
        agy_slot_worker.is_canonical_uuid(project) and agy_slot_worker.is_canonical_uuid(epoch)
        for project, epoch in releases.items()
    ):
        raise SlotGuardError("Bridge binding release generation is invalid")
    by_id = {s.session_id: s for s in sessions}
    if len(by_id) != len(sessions) or len({t.task_id for t in tasks}) != len(tasks):
        raise SlotGuardError("Bridge state contains duplicate identities")
    for session in sessions:
        has_binding = session.agy_slot is not None or session.agy_project_id is not None
        if "proc_state" not in session.model_fields_set or (
            has_binding
            and (
                not agy_slot_worker.is_canonical_uuid(session.agy_project_id)
                or not session.agy_slot
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", session.agy_slot)
            )
        ):
            raise SlotGuardError("Bridge session state or slot binding is incomplete")
    for task in tasks:
        if "status" not in task.model_fields_set:
            raise SlotGuardError("Bridge task status is missing")
        if task.status in {TaskStatus.queued, TaskStatus.running}:
            task_session = by_id.get(task.session_id)
            if task_session is None or task.agent != task_session.agent:
                raise SlotGuardError("pending Bridge task cannot be attributed to a session")
    return sessions, tasks


def verify_unused_slot_home(home: Path) -> None:
    """Before a Registry initializes missing state, look for evidence of previous use."""
    try:
        if any(path.name.startswith("state.json.corrupt-") for path in home.iterdir()):
            raise SlotGuardError("Bridge state was previously quarantined")
        for name in ("results", "receipts", "transcripts", "agy_slots"):
            try:
                if next((home / name).iterdir(), None) is not None:
                    raise SlotGuardError("Bridge state is missing from a previously used home")
            except FileNotFoundError:
                continue
    except OSError:
        raise SlotGuardError("cannot establish whether this Bridge home is unused") from None


def bound_slot(session: Session, config: AgySlotConfig) -> AgySlotSpec | None:
    if session.agy_slot is None and session.agy_project_id is None:
        return None
    try:
        spec = AgySlotSpec(name=session.agy_slot or "", project_id=session.agy_project_id or "").with_canonical_id()
    except ValueError:
        raise SlotGuardError("AGY session has an invalid slot binding") from None
    if config.enabled and spec not in config.slots and not session.native_session_id:
        raise SlotGuardError("AGY session binding is outside the configured slots")
    return spec


def _read_slot_state(home: Path) -> Any:
    try:
        raw = read_json_strict(state_path(home), None)
    except (OSError, ValueError):
        raise SlotGuardError("Bridge state is unreadable") from None
    return raw


def find_blocking_sessions(
    slot: AgySlotSpec,
    sessions: Sequence[Session],
    tasks: Sequence[Task],
    agy_agents: frozenset[str] = frozenset({"antigravity"}),
) -> list[dict[str, Any]]:
    """Return active or unclosed Bridge sessions bound to ``slot``."""
    pending_session_ids = {task.session_id for task in tasks if task.status in {TaskStatus.queued, TaskStatus.running}}
    blocked: list[dict[str, Any]] = []
    for session in sessions:
        bound = session.agy_slot == slot.name or session.agy_project_id == slot.project_id
        has_pending_task = session.session_id in pending_session_ids
        if not bound and not (has_pending_task and session.agent in agy_agents and not session.agy_project_id):
            continue
        if has_pending_task:
            reason = "active_task" if bound else "unattributed_active_task"
        elif session.proc_state in {ProcState.spawning, ProcState.ready, ProcState.busy}:
            reason = "active_session"
        elif session.proc_state == ProcState.idle_unloaded:
            reason = "native_identity_conflict" if session.agy_native_identity_conflict else "unclosed_session"
        else:
            continue
        blocked.append(_blocking_row(session, reason))
    blocked.sort(key=lambda item: str(item["session_id"]))
    return blocked


def _blocking_row(session: Session, reason: str) -> dict[str, Any]:
    return {
        "session_id": session.session_id,
        "native_session_id": session.native_session_id,
        "proc_state": session.proc_state.value,
        "last_active_at": session.last_active_at,
        "reason": reason,
    }


def _cleanup_sessions(
    home: Path,
    spec: AgySlotSpec,
    sessions: Sequence[Session],
    tasks: Sequence[Task],
    agents: frozenset[str],
    now: datetime,
    grace_hours: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Separate stale, identifiable bindings from blockers only for confirmed cleanup."""
    cutoff = _object_cutoff(now, grace_hours)
    by_id = {s.session_id: s for s in sessions}
    recent_tasks = _sessions_with_protected_tasks(tasks, cutoff)
    workers = _worker_registrations(home)
    blocked = []
    idle = {}
    for item in find_blocking_sessions(spec, sessions, tasks, agents):
        session = by_id[item["session_id"]]
        if (
            item["reason"] == "unclosed_session"
            and session.agent in agents
            and session.agy_slot == spec.name
            and session.agy_project_id == spec.project_id
            and session.pid is None
            and session.session_id not in recent_tasks
            and _valid_receipt_ids([session.session_id])
            and _valid_receipt_ids([session.native_session_id])
            and _binding_activity_old(session, cutoff)
        ):
            idle[session.session_id] = item
        else:
            blocked.append(item)
    blocked_ids = {item["session_id"] for item in blocked}
    # An old state row marked dead can still have a registered worker. The
    # process evidence governs, even when the row no longer counts as idle.
    candidates = [
        session
        for session in sessions
        if session.session_id not in blocked_ids
        and (session.agy_slot == spec.name or session.agy_project_id == spec.project_id)
    ]
    for session in candidates:
        sid = session.session_id
        records = [workers[sid]] if sid in workers else []
        if session.pid is not None:
            records.append(
                {"pid": session.pid, "create_time": session.pid_create_time, "image_name": session.image_name}
            )
        found = [_worker_presence(record, fallback_images=None) for record in records]
        if True in found or None in found:
            idle.pop(sid, None)
            blocked.append(_blocking_row(session, "worker_active" if True in found else "worker_unverified"))
    return blocked, list(idle.values())


def _object_cutoff(now: datetime, grace_hours: float) -> datetime:
    return now.astimezone(UTC) - timedelta(hours=max(24, grace_hours))


def _sessions_with_protected_tasks(tasks: Sequence[Task], cutoff: datetime) -> set[str]:
    return {
        task.session_id
        for task in tasks
        if (finished := agy_slot_worker.parse_rfc3339(task.finished_at)) is None or finished >= cutoff
    }


def _binding_activity_old(session: Session, cutoff: datetime) -> bool:
    last = agy_slot_worker.parse_rfc3339(session.last_active_at)
    return "last_active_at" in session.model_fields_set and last is not None and last < cutoff


def _worker_registrations(home: Path) -> dict[str, Any]:
    # A worker can be registered separately even when Session.pid is null.
    try:
        workers = read_json_strict(pids_path(home), {})
    except (OSError, ValueError):
        raise SlotGuardError("Bridge worker registry is unreadable") from None
    if not isinstance(workers, dict):
        raise SlotGuardError("Bridge worker registry is invalid")
    return workers


def agy_launch_excluded(task: Task) -> bool:
    return (
        task.agy_launch_attempted is False
        and (task.error != "bridge_restarted" or task.agy_launch_persistence_required)
        and (task.failure is None or not task.failure.prompt_may_have_been_sent)
    )


def agy_event_native_ids(
    payload: dict[str, Any], project_id: str | None, *, allow_empty: bool = False
) -> set[str] | None:
    # Check all identity fields in the adapter's known envelopes. Taking the
    # first value would conceal conflicting IDs on the same event.
    pending = [payload]
    observed: set[str] = set()
    while pending:
        item = pending.pop()
        for key in ("conversation_id", "conversationId"):
            if key in item:
                if allow_empty and item[key] in (None, ""):
                    continue
                if not agy_slot_worker.is_canonical_uuid(item[key]):
                    return None
                observed.add(item[key])
        if any(item.get(key) not in (None, project_id) for key in ("project_id", "projectId")):
            return None
        pending.extend(value for key in ("init", "step_update", "result") if isinstance(value := item.get(key), dict))
    return observed


def _release_timing_open(timing: SlotTiming, now: datetime) -> bool:
    if timing.is_active or timing.grace_until is None or timing.last_active_end is None:
        return False
    if timing.calendar_day:
        return not timing.cooling(now)
    cutoff = max(timing.grace_until, timing.last_active_end.astimezone(UTC) + timedelta(hours=24))
    return now.astimezone(UTC) >= cutoff


def _worker_presence(registration: Any, *, fallback_images: frozenset[str] | None) -> bool | None:
    """Return live, absent/recycled, or unverifiable for a recorded worker PID."""
    if not isinstance(registration, dict):
        return None
    pid = registration.get("pid")
    image = registration.get("image_name")
    created = registration.get("create_time")
    if pid is None and image is None and created is None and ("pid" in registration or "owner_pid" in registration):
        return False
    if type(pid) is not int or pid <= 0:
        return None
    try:
        proc = psutil.Process(pid)
        if not proc.is_running():
            return False
        good_time = (
            isinstance(created, (int, float))
            and not isinstance(created, bool)
            and math.isfinite(created)
            and created > 0
        )
        if good_time and proc.create_time() != created:
            return False
        if isinstance(image, str) and image:
            if ntpath.basename(proc.exe()).casefold() != ntpath.basename(image).casefold():
                return False
        # A bare PID may now belong to the Registry owner. Its current image
        # can rule it out, while a matching image alone cannot prove identity.
        elif (
            not good_time
            and fallback_images is not None
            and ntpath.basename(proc.exe()).casefold() not in fallback_images
        ):
            return False
        # An image alone can match a different instance after PID reuse.
        return True if good_time else None
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return False
    except (psutil.Error, OSError):
        return None


def _binding_release_view(
    home: Path,
    agent: AgentConfig,
    timing: SlotTiming,
    now: datetime,
    sessions: Sequence[Session],
    tasks: Sequence[Task],
) -> dict[str, Any]:
    if not _release_timing_open(timing, now):
        return {"candidates": [], "unverified": {}, "error": "slot is active or cooling"}

    try:
        workers = _worker_registrations(home)
    except SlotGuardError as exc:
        return {"candidates": [], "unverified": {}, "error": str(exc)}

    pending = {t.session_id for t in tasks if t.status in {TaskStatus.queued, TaskStatus.running}}
    cutoff = _object_cutoff(now, agent.agy_slots.grace_hours)
    protected_tasks = _sessions_with_protected_tasks(tasks, cutoff)
    earliest = datetime.min.replace(tzinfo=UTC)
    latest: dict[str, tuple[datetime, str, Task]] = {}
    for task in tasks:
        created = agy_slot_worker.parse_rfc3339(task.created_at) if "created_at" in task.model_fields_set else None
        order = (created or earliest, task.task_id, task)
        previous = latest.get(task.session_id)
        if previous is None or order[:2] > previous[:2]:
            latest[task.session_id] = order
    fallback_images = {"agy", "agy.exe"}
    for command in (agent.command, *agent.fallback_commands):
        if command:
            name = ntpath.basename(command[0]).casefold()
            fallback_images.update((name, f"{name}.exe"))
    images = frozenset(fallback_images)
    candidates: list[dict[str, Any]] = []
    unverified: dict[str, str] = {}
    for session in sessions:
        sid = session.session_id
        if (
            session.agy_project_id != timing.spec.project_id
            or session.proc_state in {ProcState.dead, ProcState.spawning, ProcState.ready, ProcState.busy}
            or session.agy_cleanup_id
            or sid in pending
        ):
            continue
        pid_records = {}
        if sid in workers:
            pid_records["pids.json"] = workers[sid]
        if session.pid is not None:
            pid_records["Session.pid"] = {
                "pid": session.pid,
                "create_time": session.pid_create_time,
                "image_name": session.image_name,
            }
        active = False
        for origin, record in pid_records.items():
            presence = _worker_presence(record, fallback_images=images)
            if presence is None:
                unverified[sid] = f"cannot verify worker identity in {origin}"
            active |= presence is True
        if active or sid in unverified:
            continue

        recent = latest.get(sid)
        last_task = recent[2] if recent else None
        if sid in protected_tasks or not _binding_activity_old(session, cutoff):
            unverified[sid] = "binding activity is recent or unverified"
            continue
        row = {
            "session_id": sid,
            "last_active_at": session.last_active_at if "last_active_at" in session.model_fields_set else None,
            "has_native_id": bool(session.native_session_id),
            "last_task_status": last_task.status if last_task else None,
        }
        # The digest also binds identity changes that are hidden by the UI (for
        # example, replacing one non-empty native ID with another).
        seen = [
            timing.spec.name,
            timing.spec.project_id,
            timing.last_active_end.isoformat() if timing.last_active_end else None,
            timing.grace_until.isoformat() if timing.grace_until else None,
            row,
            session.native_session_id,
            session.proc_state,
            last_task.task_id if last_task else None,
            pid_records,
        ]
        row["snapshot"] = sha256(json.dumps(seen, sort_keys=True).encode()).hexdigest()
        candidates.append(row)
    return {
        "candidates": sorted(candidates, key=lambda row: row["session_id"]),
        "unverified": unverified,
        "error": None,
    }


def list_agy_binding_releases(home: Path, slot_name: str, *, now: datetime | None = None) -> dict[str, Any]:
    """Read current Bridge-only candidates without invoking the cleaner or inspecting AGY data."""
    agent, spec = _selected_release_slot(home, slot_name)
    local_now, timings = compute_slot_schedule(agent.agy_slots, now=now)
    timing = next(t for t in timings if t.spec == spec)
    sessions, tasks = validate_slot_state(_read_slot_state(home))
    view = _binding_release_view(home, agent, timing, local_now, sessions, tasks)
    return {
        "ok": True,
        "slot": spec.name,
        "project_id": spec.project_id,
        "effect": "release_bridge_continuation_only",
        **view,
    }


def _selected_release_slot(home: Path, slot_name: str) -> tuple[AgentConfig, AgySlotSpec]:
    agent, _, _ = _resolve_agy_agent(home)
    if agent is not None and agent.agy_slots.enabled:
        for spec in agent.agy_slots.slots:
            if spec.name == slot_name:
                return agent, spec
    raise SlotConfigError("slot must match the current AGY configuration")


def _preview_expired(
    preview: dict[str, Any], release_epoch: str | None, last_active_end: datetime | None, idle: list[dict[str, Any]]
) -> bool:
    executed_at = agy_slot_worker.parse_rfc3339(preview.get("executed_at"))
    return (
        preview.get("binding_release_epoch") != release_epoch
        or (last_active_end is not None and (executed_at is None or executed_at < last_active_end))
        or preview.get("idle_sessions", []) != idle
    )


def _slot_receipt(receipts: dict[str, Any], spec: AgySlotSpec) -> dict[str, Any] | None:
    row = receipts["by_slot"].get(spec.name)
    if row is not None and row["project_id"] == spec.project_id:
        return row
    return receipts.get("previous_by_project", {}).get(spec.project_id, {}).get(spec.name)


def _close_deleted_sessions(home: Path, spec: AgySlotSpec, receipt: dict[str, Any]) -> list[str]:
    """Commit only acknowledged deletions while the project admission lock is held."""
    deleted = set(receipt["deleted_ids"])
    # Acknowledged native deletes end the binding even if Windows file recovery is partial.
    targets = {item["session_id"]: item for item in receipt["closing_sessions"] if item["native_session_id"] in deleted}
    if not targets:
        return []
    path = state_path(home)
    with file_lock(path.with_name("state.json.lock")):
        state = _read_slot_state(home)
        _, tasks = validate_slot_state(state)
        if any(t.session_id in targets and t.status in {TaskStatus.queued, TaskStatus.running} for t in tasks):
            raise SlotGuardError("session resumed during cleanup")
        rows = {row["session_id"]: row for row in state["sessions"]}
        for sid, expected in targets.items():
            row = rows.get(sid)
            if (
                not row
                or row.get("agy_project_id") != spec.project_id
                or row.get("agy_slot") != spec.name
                or row.get("pid") is not None
                or any(row.get(k) != expected[k] for k in ("native_session_id", "proc_state", "last_active_at"))
            ):
                raise SlotGuardError("session changed during cleanup")
            row.update(proc_state="dead", agy_cleanup_id=receipt["operation_id"])
        atomic_write_json(path, state)
    return sorted(targets)


def inspect_slot_project_file(
    project_id: str, projects_dir: Path | None
) -> tuple[bool | None, bool | None, str | None]:
    if projects_dir is None:
        return False, None, "project registration directory is unknown"
    if not agy_slot_worker.is_canonical_uuid(project_id):
        return False, None, "invalid project UUID"
    path = projects_dir / f"{project_id}.json"
    try:
        try:
            links = path.lstat().st_nlink
        except FileNotFoundError:
            return False, None, _MISSING_REGISTRATION
        if links != 1 or path.resolve(strict=True) != projects_dir.resolve(strict=True) / path.name:
            return True, None, "project registration is not a direct, unique file"
    except (OSError, RuntimeError):
        return None, None, "project registration location is unreadable"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True, None, "project registration is unreadable"
    if not isinstance(data, dict) or data.get("id") != project_id:
        return True, None, "project registration identity differs from configured UUID"
    resources = data.get("projectResources")
    if resources == {} or resources == {"resources": []}:
        return True, True, None
    if isinstance(resources, dict) and isinstance(resources.get("resources"), list) and resources["resources"]:
        return True, False, "project contains resources"
    return True, None, "project has no recognized explicit empty resource declaration"


def require_empty_project(spec: AgySlotSpec, projects_dir: Path, *, resume_id_after_opt_out: str | None = None) -> None:
    _, _, reason = inspect_slot_project_file(spec.project_id, projects_dir)
    # This turn routes by the stored conversation ID. The historical project
    # UUID is still required for exclusion even when its registration is gone.
    if reason == _MISSING_REGISTRATION and resume_id_after_opt_out and resume_id_after_opt_out.strip():
        return
    if reason:
        raise SlotGuardError(reason)


def _owner_path(spec: AgySlotSpec) -> Path:
    # AGY registrations are per OS account. Custom Bridge homes must agree on their owner.
    if not agy_slot_worker.is_canonical_uuid(spec.project_id):
        raise SlotGuardError("invalid project UUID")
    return Path.home() / ".agent-bridge" / "agy_slot_owners" / f"{spec.project_id}.json"


def read_slot_owner(spec: AgySlotSpec, home: Path) -> dict[str, Any] | None:
    try:
        absent = object()
        owner = read_json_strict(_owner_path(spec), absent)
    except (OSError, ValueError):
        raise SlotGuardError("slot ownership record is unreadable") from None
    if owner is absent:
        return None
    if (
        not isinstance(owner, dict)
        or (set(owner) - {"home", "epoch", "operation_id"})
        or owner.get("home") != os.path.normcase(str(home.resolve()))
    ):
        raise SlotGuardError("slot ownership is invalid or belongs to another Bridge home")
    if not agy_slot_worker.is_canonical_uuid(owner.get("epoch")):
        raise SlotGuardError("slot ownership generation is invalid")
    if "operation_id" in owner and not agy_slot_worker.is_canonical_uuid(owner["operation_id"]):
        raise SlotGuardError("slot operation identity is invalid")
    return owner


def _read_owner(spec: AgySlotSpec, home: Path, state: dict[str, Any]) -> dict[str, Any] | None:
    owner = read_slot_owner(spec, home)
    if owner and owner["epoch"] != state.get("agy_slot_epoch"):
        raise SlotGuardError("Bridge state generation differs from the slot ownership record")
    return owner


def _display_receipt(home: Path, row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    if "operation_id" in row:
        fields = (
            "operation_id",
            "slot",
            "project_id",
            "slot_status",
            "dry_run",
            "ok",
            "outcome",
            "executed_at",
            "counts_confirmed",
            "receipt_saved",
            "eligible_ids",
            "deleted_ids",
            "would_delete_ids",
            "errors",
            *_COUNT_FIELDS,
        )
        public = {key: row[key] for key in fields}
        for key in (
            "rejected_delete_ids",
            "unconfirmed_delete_ids",
            "closed_session_ids",
            "preview_operation_id",
            "binding_release_epoch",
            "target_ids",
            *_BATCH_FIELDS,
        ):
            if key in row:
                public[key] = row[key]
        for key in ("blocked_sessions", "idle_sessions", "closing_sessions"):
            if key in row:
                public[key] = [
                    {
                        k: item.get(k)
                        for k in ("session_id", "native_session_id", "proc_state", "last_active_at", "reason")
                    }
                    for item in row[key]
                ]
        if "batches" in row:
            number = row["pending_batch_number"]
            if row["outcome"] not in {"unconfirmed", "unknown"} or number is None:
                return public
            batches = row["batches"]
            if len(batches) == number and batches[-1]["worker_receipt_valid"]:
                return public
            targets = row["remaining_ids"] if number > 1 else row.get("target_ids")
            expected = {**row, "batch_number": number, "target_ids": targets}
            path = _batch_workspace(home, row["operation_id"], number) / "result.json"
            result = _read_worker_receipt(path, expected, "no terminal worker receipt")
            if not result.worker_receipt_valid:
                return public
            request = CleanerRequest(
                row["slot"],
                row["project_id"],
                (row["project_id"],),
                datetime.fromisoformat(row["cutoff_utc"]),
                row["dry_run"],
                row["operation_id"],
                number,
            )
            view = copy.deepcopy(public)
            view["batches"] = [*view["batches"][: number - 1], _batch_record(request, result, late=True)]
            _summarize_batches(view)
            view["errors"] = list(dict.fromkeys([*public["errors"], *view["errors"]]))
            view["late_worker_receipt"] = True
            return view
        if row["outcome"] in {"unconfirmed", "unknown"} and not row["counts_confirmed"]:
            # A worker may finish after its caller timed out or the dashboard stopped.
            # Only display its validated evidence. The CLI process may still be active.
            path = agy_slots_dir(home) / "runs" / row["operation_id"] / "result.json"
            result = _read_worker_receipt(path, row, "no terminal worker receipt")
            if result.worker_receipt_valid:
                return {
                    **public,
                    "checked": result.checked,
                    "deleted": result.deleted,
                    "would_delete": result.would_delete,
                    "deleted_ids": list(result.deleted_ids),
                    "would_delete_ids": list(result.would_delete_ids),
                    "eligible_ids": list(result.eligible_ids),
                    "rejected_delete_ids": list(result.rejected_delete_ids),
                    "unconfirmed_delete_ids": list(result.unconfirmed_delete_ids),
                    "skipped_unverified": result.skipped_unverified,
                    "skipped_running": result.skipped_running,
                    "skipped_recent": result.skipped_recent,
                    "errors": list(dict.fromkeys([*row["errors"], *result.errors])),
                    "counts_confirmed": True,
                    "late_worker_receipt": True,
                }
        return public
    # The original unbound format could contain CLI output in errors. Preserve the
    # on-disk record and expose only its target, mode and provenance after upgrading.
    return {
        "slot": row["slot"],
        "project_id": row["project_id"],
        "dry_run": row["dry_run"],
        "outcome": "historical_unverified",
        "ok": False,
        "checked": None,
        "deleted": None,
        "would_delete": None,
        "errors": ["historical_receipt_unverified"],
    }


_COUNT_FIELDS = ("checked", "deleted", "would_delete", "skipped_running", "skipped_recent", "skipped_unverified")
_ID_FIELDS = ("eligible_ids", "deleted_ids", "would_delete_ids", "rejected_delete_ids", "unconfirmed_delete_ids")
_BATCH_FIELDS = (
    "cutoff_utc",
    "batches",
    "pending_batch_number",
    "stop_reason",
    "http_200_ids",
    "remaining_ids",
    "has_more",
    "worker_elapsed_ms",
    "native_removed",
    "windows_residual_reclaimed",
    "residual_locked",
)
_BATCH_STOPS = {
    "completed",
    "preview",
    "unknown",
    "worker_failed",
    "no_progress",
    "targets_changed",
    "residual_locked",
    "batch_limit",
    "admission_changed",
    "checkpoint_failed",
}


def _safe_runner_error(value: str) -> str:
    if (
        value in agy_slot_worker.WORKER_ERRORS
        or value
        in {
            "invalid cleanup target or mode",
            "failed to launch agy slot cleaner",
            "agy rejected cleaner_model; check agy models and agents.toml",
            "could not prepare cleanup workspace",
            "cleanup operation already has a workspace",
            "agy executable not found on PATH or standard install locations",
            "invalid or mismatched cleaner receipt",
            "cleaner timed out; execution unconfirmed",
            "cleaner completion unconfirmed",
            "failed to persist closed Bridge sessions",
            "cleaner_failed",
            *_BATCH_STOPS,
            "conditional_delete_unavailable",  # historical inventory-only receipts
            _MISSING_REGISTRATION,
            "project registration is unreadable",
            "project registration location is unreadable",
            "project registration is not a direct, unique file",
            "project registration identity differs from configured UUID",
            "project contains resources",
            "project has no recognized explicit empty resource declaration",
        }
        or re.fullmatch(r"no valid result\.json \(agy exit -?\d+, stderr present=(?:True|False)\)", value)
    ):
        return value
    return "cleaner_failed"


def _valid_receipt_ids(ids: Any) -> TypeGuard[list[str]]:
    return (
        isinstance(ids, list)
        and all(isinstance(cid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", cid) for cid in ids)
        and len(set(ids)) == len(ids)
    )


def _valid_cleanup_counts(raw: dict[str, Any], *, legacy_preview: bool) -> bool:
    if not all(type(raw.get(k)) is int and raw[k] >= 0 for k in _COUNT_FIELDS):
        return False
    if not all(_valid_receipt_ids(raw.get(k)) for k in ("eligible_ids", "would_delete_ids", "deleted_ids")):
        return False
    eligible, preview, deleted = raw["eligible_ids"], raw["would_delete_ids"], raw["deleted_ids"]
    rejected = raw.get("rejected_delete_ids", [] if legacy_preview else None)
    unconfirmed = raw.get("unconfirmed_delete_ids", [] if legacy_preview else None)
    if not _valid_receipt_ids(rejected) or not _valid_receipt_ids(unconfirmed):
        return False
    if len(deleted) != raw["deleted"] or len(preview) != raw["would_delete"]:
        return False
    skipped = raw["skipped_running"] + raw["skipped_recent"] + raw["skipped_unverified"]
    if legacy_preview:
        # Older inventory workers counted eligible candidates as skipped.
        return (
            skipped == raw["checked"]
            and len(eligible) <= raw["skipped_unverified"]
            and not any((preview, deleted, rejected, unconfirmed))
        )
    if skipped + len(eligible) != raw["checked"]:
        return False
    errors = raw["errors"]
    if raw["dry_run"]:
        return (
            preview == eligible
            and not any((deleted, rejected, unconfirmed))
            and not {"delete_rejected", "delete_unconfirmed"}.intersection(errors)
        )

    accounted = [*deleted, *rejected, *unconfirmed]
    if (
        preview
        or len(set(accounted)) != len(accounted)
        or len(unconfirmed) > 1
        or bool(rejected) != ("delete_rejected" in errors)
        or bool(unconfirmed) != ("delete_unconfirmed" in errors)
        or (raw["ok"] and not raw.get("has_more") and deleted != eligible and "batches" not in raw)
    ):
        return False
    if "batches" in raw:
        remaining = raw.get("remaining_ids")
        return (
            _valid_receipt_ids(remaining)
            and not set(accounted).intersection(remaining)
            and set(accounted).union(remaining) == set(eligible)
        )
    if {"invalid_list", "list_failed", "pagination_limit", "targets_changed"}.intersection(errors):
        return not accounted  # Live mutation begins after the final page.
    if unconfirmed:
        # A lost acknowledgement terminates deletion at this candidate.
        if unconfirmed[0] not in eligible:
            return False
        eligible = eligible[: eligible.index(unconfirmed[0]) + 1]
    if raw.get("has_more") is True and "batch_number" in raw:
        eligible = eligible[: agy_slot_worker.MAX_DELETES_PER_BATCH]
    return set(accounted) == set(eligible)


def _valid_batch_history(row: dict[str, Any]) -> bool:
    batches = row.get("batches")
    if not isinstance(batches, list) or len(batches) > MAX_CLEANUP_BATCHES or any(k not in row for k in _BATCH_FIELDS):
        return False
    if agy_slot_worker.parse_rfc3339(row["cutoff_utc"]) is None:
        return False
    pending = row["pending_batch_number"]
    if pending is not None and (
        type(pending) is not int
        or not 1 <= pending <= MAX_CLEANUP_BATCHES
        or pending not in (len(batches), len(batches) + 1)
    ):
        return False
    if row["stop_reason"] is not None and (
        not isinstance(row["stop_reason"], str) or row["stop_reason"] not in _BATCH_STOPS
    ):
        return False
    batch_keys = {
        "cutoff_utc",
        "operation_id",
        "slot",
        "project_id",
        "dry_run",
        "batch_number",
        "counts_confirmed",
        *_COUNT_FIELDS,
        *_ID_FIELDS,
        "http_200_ids",
        "has_more",
        "self_conversation_id",
        "worker_elapsed_ms",
        "process_exited",
        "worker_receipt_valid",
        "errors",
        "ok",
        "outcome_unknown",
        "residuals",
    }
    kinds = {"db", "wal", "shm", "brain"}
    reasons = {
        "receipt_unverified",
        "process_exit_unconfirmed",
        "cli_profile_unverified",
        "agy_cli_scan_unavailable",
        "agy_cli_running",
        "summary_unavailable",
        "summary_present",
        "summary_check_failed",
        "source_unverified",
        "quarantine_unavailable",
        "move_failed",
        "source_reappeared",
    }
    remaining: set[str] = set()
    for number, b in enumerate(batches, 1):
        if (
            not isinstance(b, dict)
            or b.keys() != batch_keys
            or type(b["batch_number"]) is not int
            or b["batch_number"] != number
            or any(b[k] != row[k] for k in ("operation_id", "slot", "project_id", "cutoff_utc"))
            or b["dry_run"] is not row["dry_run"]
            or any(
                type(b[k]) is not bool
                for k in ("ok", "counts_confirmed", "process_exited", "outcome_unknown", "worker_receipt_valid")
            )
            or not isinstance(b["errors"], list)
            or any(not isinstance(e, str) or _safe_runner_error(e) != e for e in b["errors"])
            or not all(_valid_receipt_ids(b[k]) for k in (*_ID_FIELDS, "http_200_ids"))
            or (b["self_conversation_id"] is not None and not _valid_receipt_ids([b["self_conversation_id"]]))
            or b["self_conversation_id"] in b["eligible_ids"]
            or b["http_200_ids"] != b["deleted_ids"]
            or (
                b["worker_elapsed_ms"] is not None
                and (type(b["worker_elapsed_ms"]) is not int or b["worker_elapsed_ms"] < 0)
            )
            or (b["has_more"] is not None and type(b["has_more"]) is not bool)
            or not isinstance(b["residuals"], list)
        ):
            return False
        if b["counts_confirmed"]:
            if not _valid_cleanup_counts(b, legacy_preview=False):
                return False
        elif any(b[k] is not None for k in _COUNT_FIELDS) or any(b[k] for k in _ID_FIELDS):
            return False
        ids = set(b["eligible_ids"])
        attempted = set(b["deleted_ids"] + b["rejected_delete_ids"] + b["unconfirmed_delete_ids"])
        if len(attempted) > agy_slot_worker.MAX_DELETES_PER_BATCH or (number > 1 and not ids <= remaining):
            return False
        if number == 1:
            remaining = ids
        remaining -= attempted
        physical_ids = set()
        for item in b["residuals"]:
            if (
                not isinstance(item, dict)
                or item.keys() != {"id", "status", "reason", "moved", "remaining"}
                or not isinstance(item["id"], str)
                or item["id"] not in b["http_200_ids"]
                or item["id"] in physical_ids
                or item["status"] not in ("native_removed", "windows_residual_reclaimed", "residual_locked")
                or not _valid_receipt_ids(item["moved"])
                or not set(item["moved"]) <= kinds
                or (
                    item["remaining"] is not None
                    and (not _valid_receipt_ids(item["remaining"]) or not set(item["remaining"]) <= kinds)
                )
            ):
                return False
            if item["status"] == "residual_locked":
                if not isinstance(item["reason"], str) or item["reason"] not in reasons:
                    return False
            elif (
                item["reason"] is not None
                or item["remaining"] != []
                or not b["process_exited"]
                or not b["worker_receipt_valid"]
                or not b["self_conversation_id"]
                or not agy_slot_worker.is_canonical_uuid(item["id"])
                or (item["status"] == "windows_residual_reclaimed") != bool(item["moved"])
            ):
                return False
            physical_ids.add(item["id"])
    if not batches:
        return (
            pending == 1
            and not row["counts_confirmed"]
            and not row["http_200_ids"]
            and not row["remaining_ids"]
            and row["has_more"] is None
            and row["worker_elapsed_ms"] is None
            and all(row[k] == 0 for k in ("native_removed", "windows_residual_reclaimed", "residual_locked"))
        )
    expected = {"batches": batches, "dry_run": row["dry_run"]}
    _summarize_batches(expected)
    return all(row.get(k) == value for k, value in expected.items() if k != "errors")


def _valid_stored_receipt(name: str, row: Any) -> bool:
    if (
        not isinstance(row, dict)
        or row.get("slot") != name
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name)
        or type(row.get("dry_run")) is not bool
        or type(row.get("ok")) is not bool
        or not agy_slot_worker.is_canonical_uuid(row.get("project_id"))
    ):
        return False
    if "operation_id" not in row:
        return "outcome" not in row and "counts_confirmed" not in row  # legacy unbound format
    if (
        not agy_slot_worker.is_canonical_uuid(row["operation_id"])
        or type(row.get("counts_confirmed")) is not bool
        or row.get("outcome") not in ("unconfirmed", "unknown", "failed", "partial", "completed")
        or row.get("slot_status") not in ("active", "cooling", "blocked", "unknown", "releasable")
        or agy_slot_worker.parse_rfc3339(row.get("executed_at")) is None
        or not isinstance(row.get("blocked_sessions"), list)
        or any(
            not isinstance(row.get(key, []), list) or not all(isinstance(item, dict) for item in row.get(key, []))
            for key in ("blocked_sessions", "idle_sessions", "closing_sessions")
        )
        or not _valid_receipt_ids(row.get("closed_session_ids", []))
        or (
            row.get("binding_release_epoch") is not None
            and (not row["dry_run"] or not agy_slot_worker.is_canonical_uuid(row["binding_release_epoch"]))
        )
        or (
            "target_ids" in row
            and (
                not _valid_receipt_ids(row["target_ids"])
                or not agy_slot_worker.is_canonical_uuid(row.get("preview_operation_id"))
                or not _valid_receipt_ids(row.get("eligible_ids"))
                or not set(row["eligible_ids"]).issubset(row["target_ids"])
                or (row["ok"] and set(row["eligible_ids"]) != set(row["target_ids"]))
            )
        )
        or (row["outcome"] == "completed") != row["ok"]
        or row.get("receipt_saved") is not True
        or not isinstance(row.get("errors"), list)
        or not all(isinstance(e, str) and _safe_runner_error(e) == e for e in row["errors"])
    ):
        return False
    legacy_preview = row["dry_run"] and "unconfirmed_delete_ids" not in row and "rejected_delete_ids" not in row
    if "batches" in row and not _valid_batch_history(row):
        return False
    if row["counts_confirmed"]:
        return _valid_cleanup_counts(row, legacy_preview=legacy_preview) and (
            not row.get("unconfirmed_delete_ids") or row["outcome"] == "unknown"
        )
    return (
        row["outcome"] in {"unconfirmed", "unknown"}
        and all(k in row and row[k] is None for k in _COUNT_FIELDS)
        and all(row.get(k) == [] for k in ("eligible_ids", "deleted_ids", "would_delete_ids"))
        and all(row.get(k, []) == [] for k in ("rejected_delete_ids", "unconfirmed_delete_ids"))
    )


def _load_cleanup_receipts(home: Path) -> dict[str, Any]:
    empty: dict[str, Any] = {"last_cleanup": None, "by_slot": {}}
    try:
        data = read_json_strict(home / "agy_slots" / "cleanup_receipts.json", empty)
    except (OSError, ValueError):
        raise SlotGuardError("cleanup receipt store is unreadable") from None
    if (
        not isinstance(data, dict)
        or "last_cleanup" not in data
        or not isinstance(data.get("by_slot"), dict)
        or not all(_valid_stored_receipt(k, v) for k, v in data["by_slot"].items())
        or (data["by_slot"] and data["last_cleanup"] not in data["by_slot"].values())
        or (not data["by_slot"] and data["last_cleanup"] is not None)
    ):
        raise SlotGuardError("cleanup receipt store is invalid")
    prior = data.get("previous_by_project", {})
    if not isinstance(prior, dict) or not all(
        agy_slot_worker.is_canonical_uuid(project_id)
        and isinstance(rows, dict)
        and all(_valid_stored_receipt(name, row) and row["project_id"] == project_id for name, row in rows.items())
        for project_id, rows in prior.items()
    ):
        raise SlotGuardError("cleanup receipt store is invalid")
    # A manual release is separate from the recorded worker outcome. Validate
    # its identity before using it as admission evidence.
    _released_operations(data)
    archive = data.get("quarantine_receipts", {})
    if not isinstance(archive, dict) or not all(
        isinstance(row, dict)
        and isinstance(row.get("slot"), str)
        and _valid_stored_receipt(row["slot"], row)
        and row.get("operation_id") == oid
        for oid, row in archive.items()
    ):
        raise SlotGuardError("invalid quarantine receipt history")
    return data


def _save_cleanup_receipt(home: Path, slot_name: str, receipt: dict[str, Any]) -> None:
    if not _valid_stored_receipt(slot_name, receipt):
        raise SlotGuardError("cleanup receipt store is invalid")
    path = agy_slot_receipts_path(home)
    with file_lock(path.with_suffix(".lock"), timeout_sec=CLEANUP_LOCK_TIMEOUT_SEC):
        store = _load_cleanup_receipts(home)
        previous = store["by_slot"].get(slot_name)
        if previous and previous.get("operation_id") != receipt["operation_id"]:
            from agent_bridge.agy_quarantine import owned_layout

            if owned_layout(previous):
                quarantine = Path.home() / ".agent-bridge" / "agy_slot_quarantine" / previous["operation_id"]
                if _extended_path(quarantine).exists():
                    store.setdefault("quarantine_receipts", {})[previous["operation_id"]] = previous
        if previous and previous["project_id"] != receipt["project_id"]:
            # Keep the last receipt for the displaced binding, including any
            # unresolved operation, while older readers retain the by_slot shape.
            prior = store.setdefault("previous_by_project", {})
            prior.setdefault(previous["project_id"], {})[slot_name] = previous
            prior.get(receipt["project_id"], {}).pop(slot_name, None)
        store["last_cleanup"] = receipt
        store["by_slot"][slot_name] = receipt
        atomic_write_json(path, store)


def receipt_rows(receipts: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield from receipts["by_slot"].values()
    for rows in receipts.get("previous_by_project", {}).values():
        yield from rows.values()


def _released_operations(receipts: dict[str, Any]) -> set[tuple[str, str]]:
    released: set[tuple[str, str]] = set()
    history = receipts.get("reconciliations", [])
    if not isinstance(history, list):
        raise SlotGuardError("invalid slot reconciliation history")
    for audit in history:
        if (
            not isinstance(audit, dict)
            or audit.get("mode") not in ("reconcile", "force_reset")
            or agy_slot_worker.parse_rfc3339(audit.get("recorded_at")) is None
            or not isinstance(audit.get("operations"), list)
        ):
            raise SlotGuardError("invalid slot reconciliation history")
        for operation in audit["operations"]:
            if not isinstance(operation, dict) or not all(
                agy_slot_worker.is_canonical_uuid(operation.get(k)) for k in ("operation_id", "project_id")
            ):
                raise SlotGuardError("invalid reconciled operation identity")
            if audit["mode"] == "force_reset":
                released.add((operation["project_id"], operation["operation_id"]))
    return released


def _unconfirmed_operation(receipts: dict[str, Any], project_id: str) -> str | None:
    released = _released_operations(receipts)
    for row in receipt_rows(receipts):
        if (
            row["project_id"] == project_id
            and row.get("outcome") in {"unconfirmed", "unknown"}
            and (project_id, row["operation_id"]) not in released
        ):
            return row["operation_id"]
    return None


async def admit_slot_turn(
    admissions: AsyncExitStack,
    home: Path,
    spec: AgySlotSpec,
    projects_dir: Path,
    *,
    resume_id_after_opt_out: str | None = None,
    resume_session_id: str | None = None,
) -> None:
    # Queuing concurrent turns is legitimate. Retry briefly on a busy admission lock
    # without blocking this Registry's state flusher. An admitted cleanup wins.
    deadline = asyncio.get_running_loop().time() + ADMISSION_TIMEOUT_SEC
    while True:
        try:
            # Within the same stack keep earlier project locks until the
            # dispatch checkpoint commits, including on cancellation.
            admission = slot_admission(
                home,
                spec,
                projects_dir,
                resume_id_after_opt_out=resume_id_after_opt_out,
                resume_session_id=resume_session_id,
            )
            entering = asyncio.create_task(asyncio.to_thread(admission.__enter__))
            try:
                await asyncio.shield(entering)
            except asyncio.CancelledError:
                # The thread can have acquired the lock after cancellation.
                # Join it before unwinding (and before releasing earlier locks).
                with suppress(Exception):
                    await entering
                    await asyncio.to_thread(admission.__exit__, None, None, None)
                raise
            admissions.push_async_callback(asyncio.to_thread, admission.__exit__, None, None, None)
            return
        except FileLockTimeout:
            receipts = await asyncio.to_thread(_load_cleanup_receipts, home)
            if _unconfirmed_operation(receipts, spec.project_id):
                raise SlotGuardError("AGY slot guard is held by a cleanup") from None
            if asyncio.get_running_loop().time() >= deadline:
                raise SlotGuardError("AGY slot guard admission timed out") from None
            await asyncio.sleep(0.05)


@contextmanager
def slot_admission(
    home: Path,
    spec: AgySlotSpec,
    projects_dir: Path,
    *,
    claim_on_entry: bool = True,
    resume_session_id: str | None = None,
    resume_id_after_opt_out: str | None = None,
) -> Iterator[dict[str, Any]]:
    """Serialize dispatch admission and cleanup for this registration, across Bridge homes."""
    path = _owner_path(spec)
    with file_lock(path.with_suffix(".lock"), timeout_sec=0):
        require_empty_project(spec, projects_dir, resume_id_after_opt_out=resume_id_after_opt_out)
        receipts = _load_cleanup_receipts(home)
        if _unconfirmed_operation(receipts, spec.project_id):
            raise SlotGuardError("previous cleanup has no confirmed end; inspect its receipt before reuse")
        state_file = state_path(home)
        with file_lock(
            state_file.with_name("state.json.lock"), timeout_sec=0 if claim_on_entry else CLEANUP_LOCK_TIMEOUT_SEC
        ):
            state = _read_slot_state(home)
            sessions, _ = validate_slot_state(state)
            if resume_session_id is not None:
                saved = next((s for s in sessions if s.session_id == resume_session_id), None)
                if saved is None:
                    raise SlotGuardError("bound AGY session is missing from persisted state")
                if saved.agy_cleanup_id:
                    raise SlotGuardError("AGY session ended by confirmed slot cleanup or binding release")
                if (saved.agy_slot, saved.agy_project_id) != (spec.name, spec.project_id):
                    raise SlotGuardError("persisted AGY slot binding changed")
            owner = _read_owner(spec, home, state)
            if owner is None:
                if "agy_slot_epoch" not in state:
                    state["agy_slot_epoch"] = str(uuid.uuid4())
                    atomic_write_json(state_file, state)
                owner = {"home": os.path.normcase(str(home.resolve())), "epoch": state["agy_slot_epoch"]}
                if claim_on_entry:
                    atomic_write_json(path, owner)
        if owner.get("operation_id"):
            raise SlotGuardError("previous cleanup has no confirmed end; inspect its receipt before reuse")
        yield owner


def _resolve_agy_agent(
    home: Path, agent_cfg: AgentConfig | None = None
) -> tuple[AgentConfig | None, EnvConfig, frozenset[str]]:
    if agent_cfg is not None:
        return agent_cfg, EnvConfig(), frozenset({agent_cfg.name, "antigravity"})
    cfg = load_config(home)
    return cfg.agents.get("antigravity"), cfg.env, frozenset(k for k, a in cfg.agents.items() if a.protocol == "agy")


def _probe_cleaner_availability(
    agent_cfg: AgentConfig | None,
    *,
    discovered_commands_fn: Callable[[], list[list[str]]] | None = None,
) -> tuple[bool, str | None]:
    if agent_cfg is None:
        return False, "antigravity agent is not configured"
    slot_cfg = agent_cfg.agy_slots
    if slot_cfg.cleaner_mode == "disabled":
        return False, "cleaner_mode is disabled"
    if not slot_cfg.enabled:
        return False, "agy_slots is disabled"
    try:
        fallbacks = list(agent_cfg.fallback_commands)
        if discovered_commands_fn is not None:
            fallbacks.extend(discovered_commands_fn())
        else:
            from agent_bridge.adapters.antigravity import discovered_agy_commands

            fallbacks.extend(discovered_agy_commands())
        resolve_command(agent_cfg.command, fallbacks)
        return True, None
    except FileNotFoundError:
        return False, "agy executable not found on PATH or standard install locations"


def describe_slots(
    home: Path,
    *,
    agent_cfg: AgentConfig | None = None,
    now: datetime | None = None,
    projects_dir: Path | None = None,
    cleaner_available: bool | None = None,
    cleaner_reason: str | None = None,
    include_binding_release: bool = True,
) -> dict[str, Any]:
    """Build the ``GET /api/agy/slots`` status payload."""
    resolved_agent, _env_cfg, agy_agents = _resolve_agy_agent(home, agent_cfg)
    slot_cfg = resolved_agent.agy_slots if resolved_agent is not None else AgySlotConfig()
    local_now, timings = compute_slot_schedule(slot_cfg, now=now)
    sessions: list[Session] = []
    tasks: list[Task] = []
    state: dict[str, Any] = {}
    state_error = receipt_error = None
    receipts: dict[str, Any] = {"last_cleanup": None, "by_slot": {}}
    if slot_cfg.enabled:
        try:
            state = _read_slot_state(home)
            sessions, tasks = validate_slot_state(state)
        except SlotGuardError as exc:
            state = {}
            state_error = str(exc)
        try:
            receipts = _load_cleanup_receipts(home)
        except SlotGuardError as exc:
            receipt_error = str(exc)

    avail: bool
    reason: str | None
    if not slot_cfg.enabled:
        avail, reason = False, "agy_slots is disabled"
    elif slot_cfg.cleaner_mode == "disabled":
        avail, reason = False, "cleaner_mode is disabled"
    elif cleaner_available is None:
        avail, reason = _probe_cleaner_availability(resolved_agent)
    else:
        avail, reason = cleaner_available, cleaner_reason

    active_slot_name: str | None = None
    active_project_id: str | None = None
    slot_rows: list[dict[str, Any]] = []
    for timing in timings:
        spec = timing.spec
        worker_error = None
        try:
            blocked, idle = _cleanup_sessions(home, spec, sessions, tasks, agy_agents, local_now, slot_cfg.grace_hours)
        except SlotGuardError as exc:
            blocked, idle = [], []
            worker_error = str(exc)
        if timing.is_active:
            status = "active"
            active_slot_name = spec.name
            active_project_id = spec.project_id
        elif timing.cooling(local_now):
            status = "cooling"
        elif blocked:
            status = "blocked"
        else:
            status = "releasable"

        exists, is_empty, project_error = inspect_slot_project_file(spec.project_id, projects_dir)
        guard_error = project_error or state_error or receipt_error or worker_error
        operation_error = False
        operation_id = None
        if not guard_error:
            try:
                owner = _read_owner(spec, home, state)
                operation_id = owner.get("operation_id") if owner else None
                if not operation_id:
                    operation_id = _unconfirmed_operation(receipts, spec.project_id)
                if operation_id:
                    guard_error = "cleanup completion is unconfirmed"
                    operation_error = True
            except SlotGuardError as exc:
                guard_error = str(exc)
                operation_error = True
        if guard_error:
            status = "unknown"
        last_cleanup = _slot_receipt(receipts, spec)
        release_epoch = state.get("agy_binding_release_epochs", {}).get(spec.project_id)
        preview_expired = bool(
            last_cleanup
            and last_cleanup["dry_run"]
            and last_cleanup.get("ok")
            and _preview_expired(last_cleanup, release_epoch, timing.last_active_end, idle)
        )
        reasons = []
        if timing.is_active:
            reasons.append("active_slot")
        elif timing.cooling(local_now):
            reasons.append("slot_cooling")
        reasons.extend("object_protected" if row["reason"] == "unclosed_session" else row["reason"] for row in blocked)
        for error, code in (
            (project_error, "project_unverified"),
            (state_error, "state_unverified"),
            (receipt_error, "receipt_unverified"),
            (worker_error, "worker_unverified"),
            (operation_error, "operation_unverified"),
        ):
            if error:
                reasons.append(code)
        if slot_cfg.cleaner_mode == "disabled":
            readiness = "disabled"
            reasons.append("cleaner_disabled")
        elif guard_error:
            readiness = "unknown"
        elif reasons:
            readiness = "blocked"
        elif not avail:
            readiness = "unavailable"
            reasons.append("cleaner_unavailable")
        else:
            readiness = "ready"
        slot_rows.append(
            {
                "name": spec.name,
                "project_id": spec.project_id,
                "status": status,
                "slot_role": timing.role,
                "cleanup_readiness": readiness,
                "cleanup_block_reasons": list(dict.fromkeys(reasons)),
                "is_active": timing.is_active,
                "days_since_active": timing.days_since_active,
                "last_active_end": timing.last_active_end.isoformat() if timing.last_active_end else None,
                "cooling_elapsed_hours": timing.cooling_elapsed_hours,
                "grace_remaining_hours": round(timing.grace_remaining_hours, 3),
                "bound_sessions_count": None if state_error or worker_error else len(blocked) + len(idle),
                "guard_error": guard_error,
                "unconfirmed_operation_id": operation_id,
                "blocked_sessions": blocked,
                "idle_sessions": idle,
                "binding_release_epoch": release_epoch,
                "preview_expired": preview_expired,
                "project_file_exists": exists,
                "project_is_empty": is_empty,
                "last_cleanup": _display_receipt(home, last_cleanup),
            }
        )
        if include_binding_release:
            slot_rows[-1]["binding_release"] = (
                _binding_release_view(home, resolved_agent, timing, local_now, sessions, tasks)
                if resolved_agent is not None and state_error is None
                else {"candidates": [], "unverified": {}, "error": state_error}
            )

    return {
        "ok": True,
        "enabled": slot_cfg.enabled,
        "rotation_tz": slot_cfg.rotation_tz,
        "rotation_policy": slot_cfg.rotation_policy,
        "grace_hours": slot_cfg.grace_hours,
        "now": local_now.isoformat(),
        "active_slot": active_slot_name,
        "active_project_id": active_project_id,
        "cleaner": {
            "conditional_delete_available": False,
            "live_cleanup_available": avail,
            "live_block_reason": reason if not avail else None,
            "mode": slot_cfg.cleaner_mode,
            "model": slot_cfg.cleaner_model,
            "available": avail,
            "reason": reason,
        },
        "state_error": state_error,
        "receipt_error": receipt_error,
        "slots": slot_rows,
        "last_cleanup": _display_receipt(home, receipts["last_cleanup"]),
    }


def release_agy_bindings(
    home: Path,
    slot_name: str,
    *,
    confirm: Any,
    project_id: Any,
    bindings: Any,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Apply an explicit Bridge-only release, rechecking selected records under admission and state locks."""
    _, spec = _selected_release_slot(home, slot_name)
    if project_id != spec.project_id or confirm != spec.name:
        raise SlotConfigError("project and exact slot confirmation must match the selected slot")
    if (
        not isinstance(bindings, list)
        or not bindings
        or any(
            not isinstance(item, dict)
            or set(item) != {"session_id", "snapshot"}
            or not isinstance(item["snapshot"], str)
            or re.fullmatch("[0-9a-f]{64}", item["snapshot"]) is None
            for item in bindings
        )
    ):
        raise SlotConfigError("confirmed binding IDs and snapshots are required")
    ids = [item["session_id"] for item in bindings]
    if not _valid_receipt_ids(ids):
        raise SlotConfigError("confirmed binding IDs must be valid and unique")

    path = state_path(home)
    try:
        # Share the native cleanup/dispatch lock, but closure is independent of
        # the AGY project file and all cleanup receipts and owner metadata.
        with (
            file_lock(_owner_path(spec).with_suffix(".lock"), timeout_sec=0),
            file_lock(path.with_name("state.json.lock"), timeout_sec=CLEANUP_LOCK_TIMEOUT_SEC),
        ):
            current, current_spec = _selected_release_slot(home, slot_name)
            if current_spec != spec:
                raise SlotGuardError("slot or project changed; refresh the selection")
            local_now, timings = compute_slot_schedule(current.agy_slots, now=now)
            timing = next(t for t in timings if t.spec == spec)
            state = _read_slot_state(home)
            sessions, tasks = validate_slot_state(state)
            view = _binding_release_view(home, current, timing, local_now, sessions, tasks)
            if view["error"]:
                raise SlotGuardError(view["error"])
            candidates = {item["session_id"]: item["snapshot"] for item in view["candidates"]}
            for item in bindings:
                sid = item["session_id"]
                if sid in view["unverified"]:
                    raise SlotGuardError(f"{view['unverified'][sid]} for {sid}")
                if candidates.get(sid) != item["snapshot"]:
                    raise SlotGuardError(f"binding changed or is no longer eligible: {sid}; refresh the selection")

            operation_id = str(uuid.uuid4())
            wanted = set(ids)
            for row in state["sessions"]:
                if row["session_id"] in wanted:
                    row.update(proc_state="dead", agy_cleanup_id=BINDING_RELEASE_PREFIX + operation_id)
            state.setdefault("agy_binding_release_epochs", {})[spec.project_id] = operation_id
            atomic_write_json(path, state)
    except (OSError, SlotGuardError, SlotConfigError) as exc:
        if isinstance(exc, (SlotGuardError, SlotConfigError)):
            message = str(exc)
        elif isinstance(exc, FileLockTimeout):
            message = "slot admission or Bridge state is busy; refresh the selection"
        else:
            message = "binding release could not be persisted"
        raise SlotCleanupConflictError(message, {"ok": False, "error": message, "released_session_ids": []}) from exc
    return {
        "ok": True,
        "slot": spec.name,
        "project_id": spec.project_id,
        "operation_id": operation_id,
        "released_session_ids": ids,
        "effect": "release_bridge_continuation_only",
    }


def build_tier3_settings(command_line: str = WORKER_COMMAND) -> dict[str, Any]:
    """Minimal one-command ``--settings`` allowlist for Tier 3 headless cleanup."""
    return {
        "enableTerminalSandbox": False,
        "allowNonWorkspaceAccess": False,
        "permissions": {
            "allow": [f"command({command_line})"],
        },
    }


def build_tier3_cleaner_prompt(
    *,
    command_line: str = WORKER_COMMAND,
    max_retries: int = 2,
) -> str:
    """Deterministic prompt instructing headless ``agy -p`` to run only the allowlisted worker."""
    retry_clause = (
        f"If the command exits with a non-zero exit code and no output due to shell cold start, "
        f"retry the exact same command up to {max_retries} time(s). "
        if max_retries > 0
        else ""
    )
    return (
        "Run the exact command below verbatim using run_command in the default working directory. "
        f"{retry_clause}"
        "Do not modify the command, do not run any other command, and do not read or edit any files. "
        "Once it outputs AGY_SLOT_CLEANUP_OK or AGY_SLOT_CLEANUP_ERR, reply DONE.\n\n"
        f"{command_line}"
    )


def build_tier3_cleaner_command(
    *,
    agy_cmd: Sequence[str],
    slot_cfg: AgySlotConfig,
    target_project_id: str,
    runner_dir: Path,
    settings_path: Path,
) -> list[str]:
    """Build the headless ``agy -p`` invocation under Scheme A (``--project <target_slot>``)."""
    return [
        *agy_cmd,
        "--model",
        slot_cfg.cleaner_model,
        "--disable-slash-commands",
        "--settings",
        str(settings_path),
        "--add-dir",
        str(runner_dir),
        "--project",
        target_project_id,
        "-p",
        "",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--print-timeout",
        f"{slot_cfg.cleaner_timeout_sec}s",
    ]


def parse_worker_receipt(raw: Any, expected: dict[str, Any]) -> CleanerExecutionResult:
    invalid = CleanerExecutionResult(False, errors=("invalid or mismatched cleaner receipt",), outcome_unknown=True)
    if (
        not isinstance(raw, dict)
        or any(raw.get(k) != expected[k] for k in ("operation_id", "slot", "project_id"))
        or raw.get("dry_run") is not expected["dry_run"]
        or type(raw.get("ok")) is not bool
    ):
        return invalid
    errors = raw.get("errors")
    if (
        not isinstance(errors, list)
        or not all(isinstance(e, str) and e in agy_slot_worker.WORKER_ERRORS for e in errors)
        or raw["ok"] == bool(errors)
    ):
        return invalid
    legacy_preview = (
        expected["dry_run"] is True
        and expected.get("outcome") in ("unknown", "unconfirmed")
        and "unconfirmed_delete_ids" not in expected
        and "unconfirmed_delete_ids" not in raw
    )
    if not _valid_cleanup_counts(raw, legacy_preview=legacy_preview):
        return invalid
    if "batch_number" in expected:
        number = raw.get("batch_number")
        own_id = raw.get("self_conversation_id")
        elapsed = raw.get("worker_elapsed_ms")
        eligible = raw["eligible_ids"]
        targets = expected.get("target_ids")
        attempts = raw["deleted"] + len(raw.get("rejected_delete_ids", [])) + len(raw.get("unconfirmed_delete_ids", []))
        if (
            type(number) is not int
            or number != expected["batch_number"]
            or raw.get("cutoff_utc") != expected.get("cutoff_utc")
            or not 1 <= number <= MAX_CLEANUP_BATCHES
            or type(elapsed) is not int
            or elapsed < 0
            or raw.get("http_200_ids") != raw["deleted_ids"]
            or attempts > agy_slot_worker.MAX_DELETES_PER_BATCH
            or raw.get("has_more") is not (not raw["dry_run"] and len(eligible) > attempts)
            or (own_id is not None and not _valid_receipt_ids([own_id]))
            or (own_id is not None and own_id in eligible)
            or (targets is not None and not set(eligible).issubset(targets))
            # Before any first-batch deletion the entire preview must still qualify.
            or (number == 1 and targets is not None and (raw["ok"] or attempts) and set(eligible) != set(targets))
        ):
            return invalid
    return CleanerExecutionResult(
        ok=raw["ok"],
        **{k: raw[k] for k in _COUNT_FIELDS},
        errors=tuple(errors),
        eligible_ids=tuple(raw["eligible_ids"]),
        would_delete_ids=tuple(raw["would_delete_ids"]),
        deleted_ids=tuple(raw["deleted_ids"]),
        rejected_delete_ids=tuple(raw.get("rejected_delete_ids", [])),
        unconfirmed_delete_ids=tuple(raw.get("unconfirmed_delete_ids", [])),
        outcome_unknown=bool(raw.get("unconfirmed_delete_ids")),
        worker_receipt_valid=True,
        batch_number=raw.get("batch_number"),
        self_conversation_id=raw.get("self_conversation_id"),
        http_200_ids=tuple(raw.get("http_200_ids", [])),
        has_more=raw.get("has_more", False),
        worker_elapsed_ms=raw.get("worker_elapsed_ms"),
        verified_identity=(raw["operation_id"], raw["slot"], raw["project_id"], raw["dry_run"], raw["batch_number"])
        if "batch_number" in expected
        else None,
    )


def _read_worker_receipt(path: Path, expected: dict[str, Any], missing_reason: str) -> CleanerExecutionResult:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return CleanerExecutionResult(False, errors=(missing_reason,), outcome_unknown=True)
    return parse_worker_receipt(raw, expected)


def _batch_workspace(home: Path, operation_id: str, batch_number: int) -> Path:
    operation = agy_slots_dir(home) / "runs" / operation_id
    return operation if batch_number == 1 else operation / f"batch-{batch_number:02d}"


def execute_tier3_cleanup(
    request: CleanerRequest,
    *,
    agent_cfg: AgentConfig,
    home: Path,
    env_config: EnvConfig | None = None,
) -> CleanerExecutionResult:
    """Run the requested slot operation under the selected project and its one-command allowlist."""
    from agent_bridge.adapters.antigravity import agy_projects_dir, discovered_agy_commands, stream_json_prompt

    slots = agent_cfg.agy_slots
    spec = next((s for s in slots.slots if (s.name, s.project_id) == (request.slot, request.project_id)), None)
    if (
        not slots.enabled
        or slots.cleaner_mode != "cli_run_command"
        or spec is None
        or type(request.dry_run) is not bool
        or not agy_slot_worker.is_canonical_uuid(request.operation_id)
        or type(request.batch_number) is not int
        or not 1 <= request.batch_number <= MAX_CLEANUP_BATCHES
        or (request.batch_number > 1 and request.target_ids is None)
        or (request.dry_run and request.target_ids is not None)
        or set(request.allowed_project_ids) != {s.project_id for s in slots.slots}
    ):
        return CleanerExecutionResult(False, errors=("invalid cleanup target or mode",))
    try:
        require_empty_project(spec, agy_projects_dir())
    except SlotGuardError as exc:
        return CleanerExecutionResult(False, errors=(str(exc),))

    slot_cfg = agent_cfg.agy_slots
    fallbacks = [*agent_cfg.fallback_commands, *discovered_agy_commands()]
    try:
        agy_cmd = resolve_command(agent_cfg.command, fallbacks)
    except FileNotFoundError:
        return CleanerExecutionResult(
            ok=False,
            errors=("agy executable not found on PATH or standard install locations",),
        )

    worker_source = Path(agy_slot_worker.__file__).read_text(encoding="utf-8")
    raw_env = enforce_env_deny(
        build_worker_env(agent_cfg.env, config=env_config or EnvConfig(), worker_context=True, home=home),
        env_config or EnvConfig(),
        set((env_config or EnvConfig()).set) | set(agent_cfg.env),
    )
    # Strip any inherited parent ANTIGRAVITY_* vars (e.g. when Dashboard was
    # launched from an Antigravity Desktop terminal) so the child `agy` CLI
    # injects its own CLI Language Server credentials cleanly.
    env = {k: v for k, v in raw_env.items() if not k.upper().startswith("ANTIGRAVITY_")}

    runner_dir = _batch_workspace(home, request.operation_id, request.batch_number)
    try:
        if request.batch_number > 1:
            _checked_entry(runner_dir.parent, directory=True)
        runner_dir.mkdir(parents=request.batch_number == 1)
    except FileExistsError:
        return CleanerExecutionResult(
            False, errors=("cleanup operation already has a workspace",), outcome_unknown=True
        )
    except OSError:
        return CleanerExecutionResult(False, errors=("could not prepare cleanup workspace",))
    retain_run = False
    try:
        (runner_dir / "cleanup_worker.py").write_text(worker_source, encoding="utf-8")
        request_payload = {
            **request.identity,
            "target_ids": list(request.target_ids) if request.target_ids is not None else None,
            "allowed_project_ids": [request.project_id],
        }
        (runner_dir / "request.json").write_text(
            json.dumps(request_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        settings_path = runner_dir / "minimal-settings.json"
        settings_path.write_text(
            json.dumps(build_tier3_settings(WORKER_COMMAND), indent=2) + "\n",
            encoding="utf-8",
        )
        argv = build_tier3_cleaner_command(
            agy_cmd=agy_cmd,
            slot_cfg=slot_cfg,
            target_project_id=request.project_id,
            runner_dir=runner_dir,
            settings_path=settings_path,
        )
        prompt = build_tier3_cleaner_prompt(
            command_line=WORKER_COMMAND,
            max_retries=slot_cfg.cleaner_max_retries,
        )
        stdin_bytes = stream_json_prompt(prompt)
        kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        outer_timeout = slot_cfg.cleaner_timeout_sec + 30
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                cwd=str(runner_dir),
                env=env,
                **kwargs,
            )
        except OSError:
            return CleanerExecutionResult(False, errors=("failed to launch agy slot cleaner",))
        retain_run = True
        try:
            _, stderr = proc.communicate(input=stdin_bytes, timeout=outer_timeout)
        except subprocess.TimeoutExpired:
            if proc.poll() is None:
                with suppress(OSError):
                    proc.kill()
                with suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=1)
            # Descendants can retain the pipe or run independently. Never perform an
            # unbounded second communicate, or treat killing the direct child as proof.
            reason = "cleaner timed out; execution unconfirmed"
            receipt = _read_worker_receipt(runner_dir / "result.json", request_payload, reason)
            if receipt.worker_receipt_valid:
                return replace(receipt, ok=False, errors=(*receipt.errors, reason), outcome_unknown=True)
            return CleanerExecutionResult(False, errors=(reason,), outcome_unknown=True)
        result_path = runner_dir / "result.json"
        reason = f"no valid result.json (agy exit {proc.returncode}, stderr present={bool(stderr)})"
        # A model rejected at startup cannot run a preview. Keep the hold for
        # live deletes, timeouts and all other missing or malformed receipts.
        rejection = f'invalid model selection (--model "{slot_cfg.cleaner_model}"'.encode()
        if proc.returncode == 1 and rejection in (stderr or b"") and not result_path.exists():
            reason = "agy rejected cleaner_model; check agy models and agents.toml"
            if request.dry_run:
                return CleanerExecutionResult(False, errors=(reason,), process_exited=True)
        result = _read_worker_receipt(result_path, request_payload, reason)
        profile_env = {k.upper(): v for k, v in env.items()}
        profile_matches = (
            bool(profile_env.get("USERPROFILE"))
            and Path(profile_env["USERPROFILE"]) == Path.home()
            and Path(profile_env.get("HOME") or Path.home()) == Path.home()
        )
        return replace(result, process_exited=proc.returncode is not None, profile_matches=profile_matches)
    except OSError:
        reason = "cleaner completion unconfirmed" if retain_run else "could not prepare cleanup workspace"
        return CleanerExecutionResult(False, errors=(reason,), outcome_unknown=retain_run)
    finally:
        if not retain_run:
            try:
                shutil.rmtree(runner_dir)
            except OSError:
                log.warning("could not remove completed AGY cleanup workspace")


def _running_agy_cli_processes() -> tuple[list[dict[str, Any]], bool]:
    """Snapshot matching process names; an exiting PID is an ordinary enumeration race."""
    try:
        pids = psutil.pids()
    except (OSError, psutil.Error):
        raise SlotGuardError("agy_cli_process_list_failed") from None
    matches = []
    complete = True
    for pid in sorted(pids):
        try:
            name = psutil.Process(pid).name()
        except psutil.NoSuchProcess:
            continue
        except (OSError, psutil.Error):
            complete = False
            continue
        # Windows system entries can successfully report an empty executable name.
        basename = ntpath.basename(name)
        if basename.casefold() == "agy.exe":
            matches.append({"pid": pid, "name": basename})
    return matches, complete


def _extended_path(path: Path) -> Path:
    # The caller supplies absolute, fixed-root paths. Rename the brain directory
    # itself: deeply nested files and any links inside it are never traversed.
    name = str(path)
    if os.name != "nt" or name.startswith("\\\\?\\"):
        return path
    if name.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + name[2:])
    return Path("\\\\?\\" + name)


def _checked_entry(
    path: Path, *, directory: bool, optional: bool = False, missing_tree_ok: bool = False
) -> os.stat_result | None:
    """Reject links, Windows reparse points, indirect parents and non-unique files."""
    for entry in (*reversed(path.parents), path):
        try:
            info = _extended_path(entry).lstat()
        except FileNotFoundError:
            if optional and (entry == path or missing_tree_ok):
                return None
            raise
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError("indirect path")
        if entry != path or directory:
            if not stat.S_ISDIR(info.st_mode):
                raise OSError("directory expected")
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("unique file expected")
    return info


def _pin_entry(stack: ExitStack, path: Path, *, directory: bool, for_rename: bool = False) -> int | None:
    """Keep each checked Windows parent in place while its children are opened or renamed."""
    handle = None
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        open_handle = kernel.CreateFileW
        open_handle.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        )
        open_handle.restype = wintypes.HANDLE
        close_handle = kernel.CloseHandle
        close_handle.argtypes = (wintypes.HANDLE,)
        close_handle.restype = wintypes.BOOL
        # FILE_READ_ATTRIBUTES, OPEN_EXISTING, OPEN_REPARSE_POINT | BACKUP_SEMANTICS.
        # Directories deny write/delete sharing. SQLite files allow readers and
        # writers to take normal SQLite locks, while denying path replacement.
        access = 0x80 | (0x10000 if for_rename else 0)  # DELETE access for handle-based rename
        share = 1 if directory or for_rename else 3
        handle = open_handle(str(_extended_path(path)), access, share, None, 3, 0x02200000, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        stack.callback(close_handle, handle)
    _checked_entry(path, directory=directory)
    return handle


def _move_residual(source: Path, destination: Path, before: os.stat_result, *, directory: bool) -> None:
    # The parent directories are already pinned. Open the leaf without following
    # reparse points and rename that exact file object, never a later occupant.
    with ExitStack() as pins:
        handle = _pin_entry(pins, source, directory=directory, for_rename=True)
        current = _checked_entry(source, directory=directory)
        if current is None or not os.path.samestat(before, current):
            raise OSError("source changed")
        if sys.platform != "win32":
            # The production residual stage is Windows-only.
            os.rename(source, destination)
            return
        import ctypes
        from ctypes import wintypes

        class RenameInfo(ctypes.Structure):
            _fields_ = [
                ("flags", wintypes.DWORD),
                ("root", wintypes.HANDLE),
                ("length", wintypes.DWORD),
                ("name", wintypes.WCHAR * 1),
            ]

        name = str(_extended_path(destination)).encode("utf-16-le")
        buf = ctypes.create_string_buffer(RenameInfo.name.offset + len(name) + 2)
        info = RenameInfo.from_buffer(buf)  # zero flags: never replace an existing destination
        info.length = len(name)
        ctypes.memmove(ctypes.addressof(buf) + RenameInfo.name.offset, name, len(name))
        rename = ctypes.WinDLL("kernel32", use_last_error=True).SetFileInformationByHandle
        rename.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
        rename.restype = wintypes.BOOL
        if not rename(handle, 3, buf, len(buf)):  # FileRenameInfo; no cross-volume copy fallback
            raise ctypes.WinError(ctypes.get_last_error())


def _quarantine_directory(destination: Path, operation_root: Path, pins: ExitStack) -> None:
    # Share only the fixed parent and this operation's batch directory. The
    # final CID directory belongs to exactly one move attempt.
    root = operation_root.parent
    for directory in (root.parent, root, operation_root, destination.parent, destination):
        _checked_entry(directory.parent, directory=True)
        try:
            _extended_path(directory).mkdir()
        except FileExistsError:
            if directory == destination:
                raise
        _pin_entry(pins, directory, directory=True)


def _present_residuals(sources: dict[str, Path], absent_roots: set[Path]) -> dict[str, os.stat_result]:
    present = {}
    for kind, path in sources.items():
        if path.parent in absent_roots:
            if _checked_entry(path.parent, directory=True, optional=True) is not None:
                raise OSError("an unpinned source directory appeared")
            continue
        info = _checked_entry(path, directory=kind == "brain", optional=True)
        if info is not None:
            present[kind] = info
    return present


def _quarantine_one(
    profile: Path,
    operation_root: Path,
    batch_number: int,
    cid: str,
    db: sqlite3.Connection,
    absent_roots: set[Path],
) -> dict[str, Any]:
    moved: list[str] = []
    record: dict[str, Any] = {
        "id": cid,
        "status": "residual_locked",
        "reason": "summary_check_failed",
        "moved": moved,
        "remaining": None,
    }
    try:
        summary_count = db.execute(
            "SELECT COUNT(*) FROM conversation_summaries WHERE conversation_id = ?", (cid,)
        ).fetchone()
        if summary_count != (0,):
            record["reason"] = "summary_present"
            return record
        source_db = profile / "conversations" / f"{cid}.db"
        sources = {
            "db": source_db,
            "wal": source_db.with_suffix(".db-wal"),
            "shm": source_db.with_suffix(".db-shm"),
            "brain": profile / "brain" / cid,
        }
        record["reason"] = "source_unverified"
        present = _present_residuals(sources, absent_roots)
        record["remaining"] = list(present)
        destination = operation_root / f"batch-{batch_number:02d}" / cid
        record["reason"] = "quarantine_unavailable"
        if _checked_entry(destination, directory=True, optional=True, missing_tree_ok=True) is not None:
            return record
        if not present:
            return {**record, "status": "native_removed", "reason": None}
        with ExitStack() as pins:
            _quarantine_directory(destination, operation_root, pins)
            destination_info = _checked_entry(destination, directory=True)
            assert destination_info is not None
            for kind, before in present.items():
                path = sources[kind]
                out = destination / path.name
                record["reason"] = "move_failed"
                parent = _checked_entry(destination, directory=True)
                if (
                    parent is None
                    or not os.path.samestat(parent, destination_info)
                    or before.st_dev != parent.st_dev
                    or _checked_entry(out, directory=kind == "brain", optional=True) is not None
                ):
                    raise OSError("destination changed")
                _move_residual(path, out, before, directory=kind == "brain")
                moved.append(kind)
                record["remaining"].remove(kind)
            record["reason"] = "source_reappeared"
            record["remaining"] = None
            record["remaining"] = list(_present_residuals(sources, absent_roots))
            if not record["remaining"]:
                record.update(status="windows_residual_reclaimed", reason=None)
    except (OSError, sqlite3.Error):
        if record["reason"] in ("move_failed", "source_reappeared"):
            record["remaining"] = None
            with suppress(OSError):
                record["remaining"] = list(_present_residuals(sources, absent_roots))
    return record


def _windows_residuals(request: CleanerRequest, result: CleanerExecutionResult) -> list[dict[str, Any]]:
    if not _WINDOWS_RESIDUALS or request.dry_run or not result.http_200_ids:
        return []
    locked: dict[str, dict[str, Any]] = {
        cid: {"id": cid, "status": "residual_locked", "reason": "receipt_unverified", "moved": [], "remaining": None}
        for cid in result.http_200_ids
    }
    if (
        not result.worker_receipt_valid
        or result.verified_identity
        != (request.operation_id, request.slot, request.project_id, request.dry_run, request.batch_number)
        or not result.self_conversation_id
        or not agy_slot_worker.is_canonical_uuid(request.operation_id)
    ):
        return list(locked.values())
    candidates = [
        cid
        for cid in locked
        if cid in result.eligible_ids
        and cid.casefold() != result.self_conversation_id.casefold()
        and agy_slot_worker.is_canonical_uuid(cid)
    ]
    if not candidates:
        return list(locked.values())
    completed = 0
    reason = "process_exit_unconfirmed" if not result.process_exited else "cli_profile_unverified"
    if result.process_exited and result.profile_matches:
        profile = Path.home() / ".gemini" / "antigravity-cli"
        quarantine = Path.home() / ".agent-bridge" / "agy_slot_quarantine" / request.operation_id
        summary = profile / "conversation_summaries.db"
        db = None
        absent_roots: set[Path] = set()
        try:
            with ExitStack() as pins:
                for cid in candidates:
                    # Another slot can start a CLI between two CIDs under this project's lock.
                    reason = "agy_cli_scan_unavailable"
                    matches, complete = _running_agy_cli_processes()
                    if matches:
                        reason = "agy_cli_running"
                        break
                    if not complete:
                        break
                    if db is None:
                        reason = "source_unverified"
                        for directory in (Path.home(), profile.parent, profile):
                            _pin_entry(pins, directory, directory=True)
                        for directory in (profile / "conversations", profile / "brain"):
                            if _checked_entry(directory, directory=True, optional=True) is None:
                                absent_roots.add(directory)
                            else:
                                _pin_entry(pins, directory, directory=True)
                        reason = "summary_unavailable"
                        _pin_entry(pins, summary, directory=False)
                        for suffix in ("-wal", "-shm", "-journal"):
                            sidecar = summary.with_name(summary.name + suffix)
                            if _checked_entry(sidecar, directory=False, optional=True) is not None:
                                _pin_entry(pins, sidecar, directory=False)
                        # mode=ro observes current WAL data. SQLite may create its own WAL/SHM sidecars.
                        db = pins.enter_context(
                            closing(sqlite3.connect(summary.as_uri() + "?mode=ro", uri=True, timeout=0))
                        )
                    locked[cid] = _quarantine_one(profile, quarantine, request.batch_number, cid, db, absent_roots)
                    completed += 1
        except (OSError, sqlite3.Error, SlotGuardError):
            pass
    for cid in candidates[completed:]:
        locked[cid]["reason"] = reason
    return list(locked.values())


def _batch_record(request: CleanerRequest, result: CleanerExecutionResult, *, late: bool = False) -> dict[str, Any]:
    confirmed = result.worker_receipt_valid or not result.outcome_unknown
    record = {
        **request.identity,
        "counts_confirmed": confirmed,
        **{key: getattr(result, key) if confirmed else None for key in _COUNT_FIELDS},
        **{key: list(getattr(result, key)) if confirmed else [] for key in _ID_FIELDS},
        "http_200_ids": list(result.http_200_ids),
        "has_more": result.has_more if result.worker_receipt_valid else None,
        "self_conversation_id": result.self_conversation_id,
        "worker_elapsed_ms": result.worker_elapsed_ms,
        "process_exited": result.process_exited,
        "worker_receipt_valid": result.worker_receipt_valid,
        "errors": [_safe_runner_error(e) for e in result.errors],
        "ok": result.ok,
        "outcome_unknown": result.outcome_unknown,
    }
    if late:
        record["residuals"] = (
            [
                {
                    "id": cid,
                    "status": "residual_locked",
                    "reason": "process_exit_unconfirmed",
                    # The parent may have stopped between moves, before saving a physical receipt.
                    "moved": None,
                    "remaining": None,
                }
                for cid in result.http_200_ids
            ]
            if _WINDOWS_RESIDUALS
            else []
        )
    else:
        record["residuals"] = _windows_residuals(request, result)
    return record


def _summarize_batches(payload: dict[str, Any]) -> None:
    # checked/skipped/eligible describe the first inventory. Later lists can see
    # changes, but they can only operate on the as-yet unattempted original IDs.
    batches = payload["batches"]
    first = batches[0]
    payload["counts_confirmed"] = first["counts_confirmed"]
    for key in _COUNT_FIELDS:
        payload[key] = first[key]
    for key in _ID_FIELDS:
        payload[key] = (
            list(first[key])
            if key in ("eligible_ids", "would_delete_ids")
            else [cid for b in batches for cid in b[key]]
        )
    if first["counts_confirmed"]:
        payload["deleted"] = len(payload["deleted_ids"])
    payload["http_200_ids"] = [cid for batch in batches for cid in batch["http_200_ids"]]
    attempted = set(payload["deleted_ids"] + payload["rejected_delete_ids"] + payload["unconfirmed_delete_ids"])
    payload["remaining_ids"] = (
        [] if payload["dry_run"] else [cid for cid in first["eligible_ids"] if cid not in attempted]
    )
    payload["has_more"] = bool(payload["remaining_ids"]) if batches[-1]["counts_confirmed"] else None
    times = [batch["worker_elapsed_ms"] for batch in batches if batch["worker_elapsed_ms"] is not None]
    payload["worker_elapsed_ms"] = sum(times) if times else None
    residuals = [r for batch in batches for r in batch["residuals"]]
    for status in ("native_removed", "windows_residual_reclaimed", "residual_locked"):
        payload[status] = sum(r["status"] == status for r in residuals)
    payload["errors"] = list(dict.fromkeys(e for batch in batches for e in batch["errors"]))


def _continuation_allowed(
    home: Path,
    spec: AgySlotSpec,
    config: AgySlotConfig,
    agent: AgentConfig | None,
    operation_id: str,
    projects_dir: Path,
    now: datetime | None,
) -> bool:
    current, _, agy_agents = _resolve_agy_agent(home, agent)
    if (
        current is None
        or current.agy_slots != config
        or _unconfirmed_operation(_load_cleanup_receipts(home), spec.project_id) != operation_id
    ):
        return False
    require_empty_project(spec, projects_dir)
    state = _read_slot_state(home)
    sessions, tasks = validate_slot_state(state)
    owner = _read_owner(spec, home, state)
    if (
        not owner
        or owner.get("operation_id") != operation_id
        or _cleanup_sessions(home, spec, sessions, tasks, agy_agents, _ensure_aware(now), config.grace_hours)[0]
    ):
        return False
    local_now, timings = compute_slot_schedule(config, now=now)
    slot = next(t for t in timings if t.spec == spec)
    if slot.is_active or slot.cooling(local_now):
        return False
    matches, complete = _running_agy_cli_processes()
    return complete and not matches


def _cleanup_outcome(payload: dict[str, Any], unknown: bool) -> str:
    if unknown:
        return "unknown"
    if payload["ok"]:
        return "completed"
    progress = payload["checked"] if payload["dry_run"] else payload["deleted"]
    return "partial" if progress else "failed"


def _execute_batches(
    payload: dict[str, Any],
    request: CleanerRequest,
    home: Path,
    agent: AgentConfig,
    env: EnvConfig,
    continuation_allowed: Callable[[], bool],
    runner: CleanerRunner | None,
) -> tuple[bool, bool]:
    """Keep the outer admission held. Return whether termination is unknown and workspaces can be removed."""
    for number in range(1, MAX_CLEANUP_BATCHES + 1):
        if number > 1:
            try:
                if not continuation_allowed():
                    raise SlotGuardError("admission_changed")
            except (ValueError, OSError, SlotGuardError):
                stop = "admission_changed"
                break
            request = replace(request, batch_number=number, target_ids=tuple(payload["remaining_ids"]))
            payload["pending_batch_number"] = number
            try:
                _save_cleanup_receipt(home, request.slot, {**payload, "receipt_saved": True})
            except (SlotGuardError, OSError):
                payload["pending_batch_number"] = None
                stop = "checkpoint_failed"
                break
        try:
            result = (runner or execute_tier3_cleanup)(request, agent_cfg=agent, home=home, env_config=env)
        except Exception:
            result = CleanerExecutionResult(False, errors=("cleaner completion unconfirmed",), outcome_unknown=True)
        record = _batch_record(request, result)
        if runner is not None and number == 1 and result.batch_number is None:
            # Existing injected runners return one result, without native batch or disk evidence.
            for field_name in _BATCH_FIELDS:
                payload.pop(field_name)
            for field_name in (*_COUNT_FIELDS, *_ID_FIELDS, "ok", "errors", "counts_confirmed"):
                payload[field_name] = record[field_name]
            payload["outcome"] = _cleanup_outcome(payload, result.outcome_unknown)
            return result.outcome_unknown, False
        payload["batches"].append(record)
        _summarize_batches(payload)
        if result.outcome_unknown or (result.worker_receipt_valid and not result.process_exited):
            stop = "unknown"
            break
        payload["pending_batch_number"] = None
        if payload["residual_locked"]:
            stop = "residual_locked"
            break
        if request.dry_run:
            stop = "preview" if result.ok else "worker_failed"
            break
        if "targets_changed" in result.errors:
            stop = "targets_changed"
            break
        if not payload["remaining_ids"]:
            stop = "worker_failed" if payload["errors"] else "completed"
            break
        if not result.http_200_ids:
            stop = "no_progress"
            break
        if not result.has_more:
            stop = "targets_changed"
            break
    else:
        stop = "batch_limit"
    payload["stop_reason"] = stop
    unknown = stop in ("unknown", "checkpoint_failed")
    if stop not in ("completed", "preview", "worker_failed", "unknown") and stop not in payload["errors"]:
        payload["errors"].append(stop)
    payload["ok"] = stop in ("completed", "preview") and not payload["errors"]
    payload["outcome"] = _cleanup_outcome(payload, unknown)
    return unknown, not unknown and runner is None and all(
        b["worker_receipt_valid"] and b["process_exited"] for b in payload["batches"]
    )


def cleanup_agy_slot(
    home: Path,
    slot_name: str,
    *,
    dry_run: bool = True,
    confirm: str | None = None,
    requested_project_id: str | None = None,
    preview_operation_id: str | None = None,
    agent_cfg: AgentConfig | None = None,
    env_config: EnvConfig | None = None,
    now: datetime | None = None,
    projects_dir: Path | None = None,
    cleaner_runner: CleanerRunner | None = None,
) -> dict[str, Any]:
    """Validate Drain Guard + hard whitelist and run dry-run or live cleanup on one slot."""
    clean_slot_name = (slot_name or "").strip()
    if not clean_slot_name:
        raise SlotConfigError("slot name is required")

    resolved_agent, resolved_env, _agy_agents = _resolve_agy_agent(home, agent_cfg)
    if resolved_agent is None or not resolved_agent.agy_slots.enabled:
        raise SlotConfigError("AGY slot rotation is not enabled")
    slot_cfg = resolved_agent.agy_slots

    slot_map = {spec.name: spec for spec in slot_cfg.slots}
    if clean_slot_name not in slot_map:
        known = ", ".join(sorted(slot_map))
        raise SlotConfigError(f"unknown AGY slot {clean_slot_name!r}; configured slots: {known}")
    target_spec = slot_map[clean_slot_name]
    allowed_project_ids = tuple(spec.project_id for spec in slot_cfg.slots)

    # Hard whitelist: reject any external project_id parameter that does not match the slot.
    if requested_project_id is not None and requested_project_id.strip() != target_spec.project_id:
        raise SlotConfigError("project_id override is forbidden; cleanup only targets configured slot project IDs")
    if target_spec.project_id not in allowed_project_ids:
        raise SlotConfigError(f"slot {clean_slot_name!r} project_id is outside configured whitelist")

    if type(dry_run) is not bool:
        raise SlotConfigError("dry_run must be a boolean")
    if not dry_run and confirm != target_spec.name:
        raise SlotConfigError(f'confirmation required for live cleanup: pass {{"confirm": "{target_spec.name}"}}')
    if slot_cfg.cleaner_mode == "disabled":
        raise SlotConfigError("AGY slot cleanup is disabled (cleaner_mode='disabled')")

    if projects_dir is None:
        from agent_bridge.adapters.antigravity import agy_projects_dir

        projects_dir = agy_projects_dir()

    request_id = str(uuid.uuid4())
    payload: dict[str, Any] = {
        "ok": False,
        "slot": target_spec.name,
        "project_id": target_spec.project_id,
        "dry_run": dry_run,
        "operation_id": request_id,
        "slot_status": "unknown",
        **dict.fromkeys(_COUNT_FIELDS, 0),
        "deleted_ids": [],
        "would_delete_ids": [],
        "eligible_ids": [],
        "rejected_delete_ids": [],
        "unconfirmed_delete_ids": [],
        "blocked_sessions": [],
        "errors": [],
        "outcome": "not_started",
        "executed_at": iso(_ensure_aware(now)),
        "receipt_saved": False,
        "counts_confirmed": True,
    }
    try:
        with slot_admission(home, target_spec, projects_dir, claim_on_entry=False) as owner:
            # Sample the clock after acquiring the registration. All other Bridge
            # admissions for this project remain excluded through final persistence.
            current_utc = _ensure_aware(now).astimezone(UTC)
            snapshot = describe_slots(
                home,
                agent_cfg=agent_cfg,
                now=current_utc,
                projects_dir=projects_dir,
                cleaner_available=True,
                include_binding_release=False,
            )
            if (
                [(r["name"], r["project_id"]) for r in snapshot["slots"]]
                != [(s.name, s.project_id) for s in slot_cfg.slots]
                or snapshot["rotation_tz"] != slot_cfg.rotation_tz
                or snapshot["rotation_policy"] != slot_cfg.rotation_policy
                or snapshot["grace_hours"] != slot_cfg.grace_hours
                or snapshot["cleaner"]["mode"] != slot_cfg.cleaner_mode
            ):
                raise SlotGuardError("slot configuration changed during admission")
            info = next(row for row in snapshot["slots"] if row["name"] == target_spec.name)
            status = info["status"]
            payload.update(slot_status=status, blocked_sessions=info["blocked_sessions"], executed_at=iso(current_utc))
            calendar_protected = slot_cfg.rotation_policy == "calendar_day" and status in {"active", "cooling"}
            if info["guard_error"]:
                raise SlotGuardError(info["guard_error"])
            if "worker_unverified" in info["cleanup_block_reasons"]:
                raise SlotGuardError("Bridge worker identity is unverified")
            if calendar_protected or (not dry_run and status != "releasable"):
                raise SlotGuardError(f"slot is {status}")
            idle = info["idle_sessions"]
            targets = None
            release_epoch = info["binding_release_epoch"]
            if dry_run:
                payload.update(idle_sessions=idle, binding_release_epoch=release_epoch)
            elif idle or preview_operation_id is not None or release_epoch is not None:
                preview = _load_cleanup_receipts(home)["by_slot"].get(target_spec.name)
                if (
                    not preview
                    or not preview_operation_id
                    or preview.get("operation_id") != preview_operation_id
                    or preview["project_id"] != target_spec.project_id
                    or not preview["dry_run"]
                    or not preview["ok"]
                    or preview["errors"]
                    or preview.get("outcome") != "completed"
                    or preview.get("slot_status") != "releasable"
                    or _preview_expired(
                        preview, release_epoch, agy_slot_worker.parse_rfc3339(info["last_active_end"]), idle
                    )
                    or not preview.get("eligible_ids")
                ):
                    raise SlotGuardError("slot sessions changed or preview expired; preview again")
                targets = tuple(preview["eligible_ids"])
                closing = [item for item in idle if item["native_session_id"] in targets]
                if preview.get("closing_sessions") != closing:
                    raise SlotGuardError("slot bindings differ from the preview; preview again")
                payload.update(preview_operation_id=preview_operation_id, target_ids=list(targets))
                payload["closing_sessions"] = closing
            if not dry_run:
                matches, complete = _running_agy_cli_processes()
                if matches or not complete:
                    payload["blocking_processes"] = matches
                    raise SlotGuardError("agy_cli_running" if complete else "agy_cli_process_name_unavailable")
            request = CleanerRequest(
                target_spec.name,
                target_spec.project_id,
                allowed_project_ids,
                _object_cutoff(current_utc, slot_cfg.grace_hours),
                dry_run,
                request_id,
                target_ids=targets,
            )
            payload.update(
                cutoff_utc=request.identity["cutoff_utc"],
                batches=[],
                pending_batch_number=1,
                stop_reason=None,
                http_200_ids=[],
                remaining_ids=[],
                has_more=None,
                worker_elapsed_ms=None,
                native_removed=0,
                windows_residual_reclaimed=0,
                residual_locked=0,
            )
            owner_path = _owner_path(target_spec)
            # A killed dashboard leaves an explicit, durable exclusion instead of
            # silently releasing the project when the OS drops its advisory lock.
            atomic_write_json(owner_path, {**owner, "operation_id": request_id})
            payload.update(outcome="unconfirmed", counts_confirmed=False, **dict.fromkeys(_COUNT_FIELDS))
            try:
                _save_cleanup_receipt(home, target_spec.name, {**payload, "receipt_saved": True})
            except (OSError, SlotGuardError):
                atomic_write_json(owner_path, owner)
                payload.update(outcome="not_started", counts_confirmed=True, **dict.fromkeys(_COUNT_FIELDS, 0))
                raise SlotGuardError("could not persist cleanup admission") from None
            unknown, remove_workspace = _execute_batches(
                payload,
                request,
                home,
                resolved_agent,
                env_config or resolved_env,
                lambda: _continuation_allowed(home, target_spec, slot_cfg, agent_cfg, request_id, projects_dir, now),
                cleaner_runner,
            )
            if dry_run and payload["ok"] and status == "releasable":
                payload["closing_sessions"] = [
                    item for item in idle if item["native_session_id"] in payload["eligible_ids"]
                ]
            elif not dry_run and payload.get("closing_sessions"):
                try:
                    payload["closed_session_ids"] = _close_deleted_sessions(home, target_spec, payload)
                except (OSError, SlotGuardError):
                    payload["errors"].append("failed to persist closed Bridge sessions")
                    payload.update(ok=False, outcome="unknown")
                    unknown = True
            try:
                _save_cleanup_receipt(home, target_spec.name, {**payload, "receipt_saved": True})
                payload["receipt_saved"] = True
            except (OSError, SlotGuardError):
                payload["receipt_error"] = "terminal receipt could not be saved; project remains held"
                return payload
            if not unknown:
                try:
                    atomic_write_json(owner_path, owner)
                except OSError:
                    payload["guard_error"] = "completed operation; project ownership could not be released"
                else:
                    if remove_workspace:
                        # The durable receipt now contains the confirmed result.
                        try:
                            shutil.rmtree(agy_slots_dir(home) / "runs" / request_id)
                        except OSError:
                            log.warning("could not remove completed AGY cleanup workspace")
            return payload
    except (SlotGuardError, OSError) as exc:
        message = str(exc) if isinstance(exc, SlotGuardError) else "slot guard is busy or unavailable"
        payload["errors"] = [message]
        raise SlotCleanupConflictError(message, payload) from exc
