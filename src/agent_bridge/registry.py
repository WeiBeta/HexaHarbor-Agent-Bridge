from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import json
import logging
import os
import random
import threading
import time
import uuid
from collections import deque
from concurrent.futures import Future
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import psutil

from agent_bridge.adapters import build_adapter
from agent_bridge.adapters.acp import AcpError
from agent_bridge.adapters.agy_shell import AgyShellConfigError, agy_shell_config_issue, agy_shell_config_status
from agent_bridge.adapters.antigravity import AgyAdapter, AgyCheckpointError, agy_projects_dir
from agent_bridge.adapters.base import Adapter
from agent_bridge.adapters.codex import CodexAdapter, MxcWriteRoot
from agent_bridge.agy_slots import (
    BINDING_RELEASE_PREFIX,
    SlotGuardError,
    admit_slot_turn,
    agy_event_native_ids,
    agy_launch_excluded,
    bound_slot,
    validate_slot_state,
    verify_unused_slot_home,
)
from agent_bridge.billing_store import record_receipt_to_ledger
from agent_bridge.codex_refs import preserve_observed_home, protect_before_prune
from agent_bridge.config import (
    COORDINATOR_MODE_HINTS,
    AgentConfig,
    AppConfig,
    load_config,
    load_slot_overlays,
    normalize_coordinator_mode,
    write_coordinator_overlay,
)
from agent_bridge.diagnostics import redact_diagnostic
from agent_bridge.grok_observe import observe_grok_session
from agent_bridge.kimi_observe import observe_kimi_session
from agent_bridge.models import (
    DEFAULT_WAIT_SEC,
    TERMINAL_STATUSES,
    AgyShellSandboxStatus,
    FilesChangedState,
    ProcState,
    Session,
    Task,
    TaskFailure,
    TaskStatus,
    iso,
    normalize_effort,
)
from agent_bridge.paths import ensure_home, receipt_path, result_path, state_path, transcript_path
from agent_bridge.persist import (
    FileLockTimeout,
    atomic_write_json,
    atomic_write_text,
    file_lock,
    read_json_strict,
)
from agent_bridge.probes import probe_agent
from agent_bridge.processes import (
    count_sibling_servers,
    owner_alive,
    owner_exit_confirmed,
    process_create_time,
    reap_orphans,
)
from agent_bridge.quota import QuotaCache, fetch_quota, looks_like_quota_error, provider_table, unknown_quota
from agent_bridge.storage_observation import load_storage_settings
from agent_bridge.transcript import (
    append_event,
    flush_pending,
    flush_session,
    forget_session,
    forget_worker_activity,
    mark_worker_activity,
    page_events,
    read_events,
    read_events_tail,
    recent_activity,
    worker_silence_sec,
)
from agent_bridge.turn_guard import ToolLoopAborted, retry_after_seconds
from agent_bridge.worker_env import build_worker_env, describe_env, install_host_env, is_worker_context
from agent_bridge.workspace import (
    merge_files_changed,
    resolve_dispatch_workspace,
    snapshot_workspace,
    validate_managed_volume,
)

log = logging.getLogger(__name__)

RuntimeContext = Literal["coordinator", "worker"]
NESTED_DISPATCH_ERROR = (
    "nested dispatch is disabled: this Agent Bridge instance was inherited inside a worker process"
)
NESTED_PREFERENCES_ERROR = (
    "preference updates are disabled: this Agent Bridge instance was inherited inside a worker process"
)
NESTED_CANCEL_ERROR = (
    "task cancellation is disabled: this Agent Bridge instance was inherited inside a worker process"
)
NESTED_END_SESSION_ERROR = (
    "session shutdown is disabled: this Agent Bridge instance was inherited inside a worker process"
)

_RECEIPT_GENERATION_KEYS = (
    "task_id",
    "session_id",
    "status",
    "stop_reason",
    "finished_at",
    "result_bytes",
    "result_sha256",
)

RESULT_TAIL = 6000
# Explicit get_result calls can read up to this many characters per page.
RESULT_PAGE_MAX_CHARS = 60000
# Retained only as a fallback if the one-time result artifact write fails.
RESULT_STORE_MAX = 30000
# Terminal tasks kept per session; older ones are pruned so state.json does
# not grow without bound over a long-lived Bridge.
TASK_KEEP_PER_SESSION = 20
FILES_CHANGED_MAX = 200
SESSION_KEEP_INACTIVE = 50
SESSION_RETAIN_SEC = 14 * 86400
TASK_KEEP_TOTAL = 200
STOP_TASK_GRACE_SEC = 15
BILLING_STOP_GRACE_SEC = 0.1
STALL_POLL_SEC = 30
STALL_CANCEL_GRACE_SEC = 15
STATE_WRITE_ATTEMPTS = 5
STATE_WRITE_RETRY_BASE_SEC = 0.05
STATE_LOCK_TIMEOUT_SEC = 15.0
INBOX_READ_DELAYS_SEC = (0.005, 0.01, 0.02) if os.name == "nt" else ()
INBOX_RETAIN_SEC = 14 * 86400
# flush_state() waits for the saves issued at call time and returns whether
# that generation reached disk; start()/stop() raise on False, wait_task
# reports it as ``persisted``.
STATE_FLUSH_ATTEMPTS = 3
# Poll cadence while flush_state() waits on the shared flusher; small so a
# terminal wait_task does not add up to a full second under save traffic.
STATE_FLUSH_POLL_SEC = 0.05
# state.json is an index, not a data store: task message/result bodies are
# persisted truncated so a long-lived Bridge keeps each write bounded.
STATE_MESSAGE_MAX = 2000
# A sibling may write a result artifact before its task row lands in
# state.json; the sweep lock does not cover the artifact write, so only
# delete orphans old enough that a live write cannot still be in flight.
ORPHAN_RESULT_MIN_AGE_SEC = 3600
# Ordinary persisted request_id bindings kept; bindings also drop with their task.
REQUEST_KEEP_MAX = 1000


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _resolve_runtime_context(runtime_context: RuntimeContext | None) -> RuntimeContext:
    if runtime_context is None:
        return "worker" if is_worker_context() else "coordinator"
    if runtime_context not in ("coordinator", "worker"):
        raise ValueError(f"unknown runtime_context {runtime_context!r}; use coordinator or worker")
    return runtime_context


def _session_last_active_ts(last_active_at: str) -> float:
    try:
        return datetime.fromisoformat(last_active_at).timestamp()
    except (ValueError, TypeError, OSError, OverflowError):
        return 0.0


def _tail(text: str, limit: int = RESULT_TAIL) -> str:
    if len(text.encode("utf-8")) <= limit:
        return text
    encoded = text.encode("utf-8")
    return encoded[-limit:].decode("utf-8", errors="ignore")


def _request_fingerprint(request: tuple) -> str:
    blob = json.dumps(list(request), ensure_ascii=False, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _read_inbox_state(path: Path, deadline: float | None, *, locked: bool = False) -> dict:
    # On Windows an open during index replacement can surface as bare EACCES
    # without a WinError. This is ambiguous, so bound the re-read even for a
    # permanent denial. Under the writer lock allow only the shortest delay.
    delays = INBOX_READ_DELAYS_SEC[:1] if locked else INBOX_READ_DELAYS_SEC
    for delay in delays:
        try:
            return read_json_strict(path, {})
        except PermissionError as exc:
            winerror = getattr(exc, "winerror", None)
            if winerror not in (32, 33) and not (winerror is None and exc.errno == errno.EACCES):
                raise
            if deadline is not None and time.monotonic() + delay >= deadline:
                raise
            time.sleep(delay)
            if deadline is not None and time.monotonic() >= deadline:
                raise
    return read_json_strict(path, {})


def _unique_receipt_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("ambiguous recovery receipt")
    return fields


def _decode_task(raw: dict) -> Task:
    task = Task.model_validate(raw)
    if task.status in TERMINAL_STATUSES:
        # Unversioned terminal history predates the inbox. Never replay it.
        if "acked" not in raw:
            task.acked = True
        if "settled" not in raw:
            task.settled = True
    return task


class Registry:
    def __init__(
        self,
        home: Path,
        config: AppConfig,
        *,
        owner_pid: int | None = None,
        owner_create_time: float | None = None,
        runtime_context: RuntimeContext | None = None,
        mxc_root: MxcWriteRoot | None = None,
    ) -> None:
        self.home = home
        self.config = config
        self.runtime_context = _resolve_runtime_context(runtime_context)
        self._mxc_root = mxc_root
        storage = load_storage_settings(home)
        self._codex_observed_homes = storage.local_homes(home)
        self._keep_unattributed_codex = storage.invalid or bool(self._codex_observed_homes)
        # Session mode belongs to this launcher, not to recovered state or
        # an adapter cache (idle adapters may be discarded between turns).
        self._mxc_writes: dict[str, bool] = {}
        if mxc_root is not None:
            if home != mxc_root.home or self.runtime_context != "coordinator":
                raise ValueError("MXC requires its dedicated coordinator Home")
            mxc_root.check_launcher(config.get("codex"), config.env)
        self._slot_rotation = any(a.protocol == "agy" and a.agy_slots.enabled for a in config.agents.values())
        self._slot_overlay_stamp: object = object()
        self.sessions: dict[str, Session] = {}
        self.tasks: dict[str, Task] = {}
        # request_id -> (request fingerprint, task_id). Fingerprints instead
        # of request tuples so bindings can persist to state.json compactly.
        self._requests: dict[str, tuple[str, str]] = {}
        self._adapters: dict[str, Adapter] = {}
        self._done: dict[str, asyncio.Event] = {}
        self._idle: dict[str, asyncio.Task[None]] = {}
        self._bg: dict[str, asyncio.Task[None]] = {}
        self._receipt_writes: dict[str, asyncio.Task[None]] = {}
        self._billing_lock = threading.Lock()
        self._billing_queue: deque[dict[str, Any]] = deque()
        self._billing_work: Future[None] | None = None
        self._cancel_requested: set[str] = set()
        self._lock = asyncio.Lock()
        self._launched: set[str] = set()
        self._adopted_sessions: set[str] = set()
        self._adopted_tasks: set[str] = set()
        self._staged_receipts: set[str] = set()
        self._published: set[str] = set()
        self._any_done_event = asyncio.Event()
        self._inbox_home = hashlib.sha256(os.path.normcase(str(home.resolve())).encode("utf-8")).hexdigest()[:24]
        self._last_activity = time.monotonic()
        self._watchdog: asyncio.Task[None] | None = None
        self._owner_pid = os.getpid() if owner_pid is None else owner_pid
        self._owner_create_time = (
            process_create_time(os.getpid()) if owner_create_time is None else owner_create_time
        )
        self.dispatch_enabled = self.runtime_context == "coordinator"
        self._sibling_cache: tuple[float, int] | None = None
        self._quota_cache = QuotaCache(config.quota.cache_sec)
        self._stopping = False
        self._pending_state: dict[str, list[dict]] | None = None
        self._pending_gen = 0
        self._flush_task: asyncio.Task[None] | None = None
        self._save_gen = 0
        self._flushed_gen = 0
        self._state_error: Exception | None = None
        self._state_quarantined = False

    @classmethod
    def create(
        cls,
        home: Path | None = None,
        config: AppConfig | None = None,
        *,
        owner_pid: int | None = None,
        owner_create_time: float | None = None,
        runtime_context: RuntimeContext | None = None,
        mxc_root: MxcWriteRoot | None = None,
    ) -> Registry:
        if mxc_root is not None:
            if home is not None and home != mxc_root.home:
                raise ValueError("MXC requires its dedicated Bridge Home")
            mxc_root.verify_startup()
            home = mxc_root.home
        resolved = ensure_home(home)
        return cls(
            resolved,
            config or load_config(resolved),
            owner_pid=owner_pid,
            owner_create_time=owner_create_time,
            runtime_context=runtime_context,
            mxc_root=mxc_root,
        )

    def _stamp_owner(self, record: Session | Task) -> None:
        record.owner_pid = self._owner_pid
        record.owner_create_time = self._owner_create_time

    def _is_mine(self, owner_pid: int | None, owner_create_time: float | None) -> bool:
        return owner_pid == self._owner_pid and owner_create_time == self._owner_create_time

    def _foreign_live(self, owner_pid: int | None, owner_create_time: float | None) -> bool:
        if owner_pid is None and owner_create_time is None:
            return False
        if self._is_mine(owner_pid, owner_create_time):
            return False
        return owner_alive(owner_pid, owner_create_time) or not owner_exit_confirmed(owner_pid, owner_create_time)

    def _merge_owned(
        self,
        disk_rows: list,
        mine: dict[str, dict],
        id_key: str,
    ) -> list[dict]:
        merged: dict[str, dict] = {}
        # A bound AGY worker cannot acquire a native ID until its queued row is
        # durable. A missing row can therefore be a closure pruned after restart.
        bound_ids = (
            {sid for sid, row in mine.items() if row.get("agy_project_id") and row.get("native_session_id")}
            if id_key == "session_id"
            else set()
        )
        for raw in disk_rows:
            if not isinstance(raw, dict):
                continue
            key = raw.get(id_key)
            if not isinstance(key, str):
                continue
            bound_ids.discard(key)
            owner_pid = raw.get("owner_pid")
            owner_create_time = raw.get("owner_create_time")
            # A dashboard cleanup may have closed a binding held by this long-lived process.
            if id_key == "session_id" and key in mine:
                if raw.get("agy_cleanup_id"):
                    mine[key] = {**raw, **{k: mine[key][k] for k in ("owner_pid", "owner_create_time")}}
                else:
                    for field in ("agy_reused", "agy_native_identity_conflict", "mxc_write_origin"):
                        if raw.get(field):
                            mine[key][field] = True
            if self._is_mine(owner_pid, owner_create_time):
                # A PID is a process identity, not a Registry identity. Rows
                # absent from this snapshot can be newer sibling admissions.
                # Retention removes its own rows explicitly under this lock.
                if key not in mine:
                    merged[key] = raw
                continue
            foreign = self._foreign_live(owner_pid, owner_create_time)
            if foreign and key in mine and (raw.get("agy_project_id") or mine[key].get("agy_project_id")):
                raise SlotGuardError("slot session is owned by a different running Registry")
            if foreign or key not in mine:
                merged[key] = raw
        if bound_ids:
            raise SlotGuardError("bound AGY session is missing from persisted state")
        merged.update(mine)
        return list(merged.values())

    @staticmethod
    def _working_view(task: Task) -> Task:
        """No provisional outcome or result is consumable before the index commits."""
        return task.model_copy(
            update={
                "status": TaskStatus.running
                if task.started_at or task.status != TaskStatus.queued
                else TaskStatus.queued,
                "settled": False,
                "acked": False,
                "acked_at": None,
                "finished_at": None,
                "stop_reason": None,
                "failure": None,
                "error": None,
                "result_text": "",
                "result_chars": 0,
                "result_stored": False,
                "result_bytes": None,
                "result_sha256": None,
                "codex_final": None,
                "codex_commands": None,
                "codex_empty_failure_exit": None,
                "benign_platform_noise": {},
                "requested_permission_mode": None,
                "files_changed_scope": None,
                "usage": {},
                "warnings": [],
                "files_changed_state": FilesChangedState.pending,
                "files_changed": [],
                "files_changed_total": 0,
                "files_changed_truncated": False,
                "files_outside_cwd": [],
                "files_outside_cwd_total": 0,
            }
        )

    def _public_task(self, task: Task) -> Task:
        # Copy before yielding to a peer ack lookup: a local adapter can
        # complete the original in place during that await.
        return self._working_view(task) if self._task_pending(task) else task.model_copy()

    @staticmethod
    def _state_task_row(task: Task) -> dict:
        # A sibling admission may snapshot the writer while its receipt is
        # still a draft. The durable index must describe that as in flight.
        if not task.settled and (task.status in TERMINAL_STATUSES or task.result_stored or task.result_text):
            task = Registry._working_view(task)
        row = task.model_dump(mode="json")
        # Artifact failures retain the only surviving copy. Legacy rows also
        # lack the marker and stay intact on adoption.
        if task.result_stored:
            row["result_text"] = task.result_text[-512:]
        if len(row["message"]) > STATE_MESSAGE_MAX:
            row["message"] = row["message"][:STATE_MESSAGE_MAX]
        return row

    @staticmethod
    def _state_session_row(session: Session) -> dict:
        row = session.model_dump(mode="json", exclude=None if session.mxc_write_origin else {"mxc_write_origin"})
        if session.codex_home_evidence is not None:
            row["codex_home_evidence"] = session.codex_home_evidence.model_dump(mode="json")
        return row

    def _own_rows(self) -> dict[str, list[dict]]:
        request_rows = [
            {
                "request_id": rid,
                "task_id": tid,
                "fingerprint": fp,
                # Owner stamps let _merge_owned drop rows this instance pruned;
                # without them pruned bindings linger on disk forever.
                "owner_pid": self._owner_pid,
                "owner_create_time": self._owner_create_time,
            }
            for rid, (fp, tid) in self._requests.items()
        ]
        return {
            "sessions": [self._state_session_row(session) for session in self.sessions.values()],
            "tasks": [self._state_task_row(t) for t in self.tasks.values()],
            # A generation can be coalesced into a newer save. Include every
            # staged receipt until the corresponding state commit has completed.
            "staged": [{"task_id": tid} for tid in self._staged_receipts],
            "requests": request_rows,
        }

    @staticmethod
    def _check_agy_native_writes(disk_rows: list[dict], own_rows: list[dict]) -> None:
        """Check first native assignments while holding the shared state lock."""
        previous = {
            row["session_id"]: row
            for row in disk_rows
            if isinstance(row, dict) and isinstance(row.get("session_id"), str)
        }
        for row in own_rows:
            cid = row.get("native_session_id")
            prior = previous.get(row["session_id"])
            if not (cid and row.get("agy_project_id") and row.get("agy_first_task_id") and prior):
                continue
            if prior.get("native_session_id") == cid:
                continue
            if (
                prior.get("native_session_id") is not None
                or prior.get("agy_native_identity_conflict")
                or any(prior.get(key) != row[key] for key in ("agy_slot", "agy_project_id", "agy_first_task_id"))
                or any(
                    other.get("session_id") != row["session_id"] and other.get("native_session_id") == cid
                    for other in (*previous.values(), *own_rows)
                )
            ):
                raise SlotGuardError("native AGY identity conflicts with persisted bindings")

    @staticmethod
    def _released_history_ids(sessions: list[dict]) -> set[str]:
        return {
            row["session_id"]
            for row in sessions
            if isinstance(row, dict)
            and isinstance(row.get("session_id"), str)
            and isinstance(row.get("agy_cleanup_id"), str)
            and row["agy_cleanup_id"].startswith(BINDING_RELEASE_PREFIX)
        }

    def _merge_task_history(
        self, disk: dict, own: dict[str, list[dict]], released: set[str]
    ) -> tuple[list[dict], list[dict]]:
        disk_tasks = disk.get("tasks") or []
        own_tasks = {row["task_id"]: row for row in own["tasks"] if row["session_id"] not in released}
        # For a released session, the durable rows at confirmation win over
        # any older in-memory copy, including terminal rows and request links.
        released_tasks = {
            row["task_id"]: row for row in disk_tasks if isinstance(row, dict) and row.get("session_id") in released
        }
        # Ownership is independent of the archived contents. Stamp only rows
        # this Registry loaded, so a new Registry can read its adopted history.
        for row in own["tasks"]:
            if row["task_id"] in released_tasks:
                released_tasks[row["task_id"]] = {
                    **released_tasks[row["task_id"]],
                    "owner_pid": row["owner_pid"],
                    "owner_create_time": row["owner_create_time"],
                }
        # Disk owns the first durable settlement and its acknowledgement.
        # A sibling can ack while our old generation is waiting for this lock.
        for raw in disk_tasks:
            if not isinstance(raw, dict) or raw.get("task_id") not in own_tasks:
                continue
            local = own_tasks[raw["task_id"]]
            if raw.get("status") in TERMINAL_STATUSES and raw.get("settled", True) and "acked" in raw:
                own_tasks[raw["task_id"]] = {
                    **raw,
                    "owner_pid": local["owner_pid"],
                    "owner_create_time": local["owner_create_time"],
                }
        own_tasks.update(released_tasks)
        tasks = self._merge_owned(disk_tasks, own_tasks, "task_id")
        disk_requests = disk.get("requests") or []
        pinned_requests = {
            row["request_id"]: row
            for row in disk_requests
            if isinstance(row, dict) and row.get("task_id") in released_tasks and isinstance(row.get("request_id"), str)
        }
        blocked_request_tasks = released_tasks.keys() | {
            row["task_id"] for row in own["tasks"] if row["session_id"] in released
        }
        ordinary = [row for row in own["requests"] if row["task_id"] not in blocked_request_tasks]
        ordinary_kept = ordinary[-REQUEST_KEEP_MAX:]
        evicted = {row["request_id"] for row in ordinary} - {row["request_id"] for row in ordinary_kept}
        requests = self._merge_owned(
            [
                row
                for row in disk_requests
                if not isinstance(row, dict)
                or row.get("request_id") not in evicted
                or self._foreign_live(row.get("owner_pid"), row.get("owner_create_time"))
            ],
            {**{row["request_id"]: row for row in ordinary_kept}, **pinned_requests},
            "request_id",
        )
        return tasks, requests

    def _write_state(self, own: dict[str, list[dict]]) -> None:
        # The lock covers the complete read-merge-write transaction. Atomic
        # replacement alone prevents partial JSON, but not sibling lost updates.
        path = state_path(self.home)
        lock_path = path.with_name(f"{path.name}.lock")
        deadline = time.monotonic() + STATE_LOCK_TIMEOUT_SEC
        for attempt in range(STATE_WRITE_ATTEMPTS):
            try:
                with file_lock(lock_path, timeout_sec=min(3.0, max(0, deadline - time.monotonic()))):
                    missing = object()
                    disk = read_json_strict(path, missing)
                    if disk is missing and self._slot_rotation:
                        verify_unused_slot_home(self.home)
                    if disk is not missing and (
                        self._slot_rotation
                        or (
                            isinstance(disk, dict)
                            and ("agy_slot_epoch" in disk or "agy_binding_release_epochs" in disk)
                        )
                    ):
                        validate_slot_state(disk)
                    if not isinstance(disk, dict):
                        disk = {}
                    # The state lock orders an admitted bound retry against release.
                    pending_sessions = {
                        row["session_id"]
                        for row in own["tasks"]
                        if row["status"] in (TaskStatus.queued, TaskStatus.running)
                    }
                    if any(
                        isinstance(row, dict)
                        and row.get("agy_cleanup_id")
                        and row.get("session_id") in pending_sessions
                        for row in disk.get("sessions", [])
                    ):
                        raise SlotGuardError("AGY session ended by confirmed slot cleanup or binding release")
                    # A sibling can explicitly prune previously adopted history
                    # between our startup snapshot and this generation. Its
                    # removal must not be reversed by this reader's stop().
                    missing = self._adopted_tasks - {row["task_id"] for row in disk.get("tasks") or []}
                    if missing:
                        own["tasks"] = [row for row in own["tasks"] if row["task_id"] not in missing]
                        own["requests"] = [row for row in own["requests"] if row["task_id"] not in missing]
                    known_tasks = {row["task_id"] for row in own["tasks"]}
                    held_sessions = {
                        row["session_id"]
                        for row in disk.get("tasks") or []
                        if isinstance(row, dict) and row.get("task_id") not in known_tasks and self._unfinished(row)
                    }
                    disk_sessions = {row["session_id"]: row for row in disk.get("sessions") or []}
                    retired = self._adopted_sessions - disk_sessions.keys()
                    # Bound AGY rows must still reach _merge_owned's missing
                    # binding check; quietly forgetting that binding would let a
                    # stale caller proceed past an explicit cleanup.
                    local_sessions = [
                        row
                        for row in own["sessions"]
                        if row["session_id"] not in held_sessions
                        and (
                            row["session_id"] not in retired
                            or (row.get("agy_project_id") and row.get("native_session_id"))
                        )
                    ]
                    for local in local_sessions:
                        prior = disk_sessions.get(local["session_id"], {})
                        if (
                            local["session_id"] in self._adopted_sessions
                            and local["session_id"] not in pending_sessions
                            and (
                                (
                                    prior.get("proc_state") == ProcState.dead
                                    and local.get("proc_state") != ProcState.dead
                                )
                                or prior.get("turns", 0) > local.get("turns", 0)
                            )
                        ):
                            local.update(prior)
                        else:
                            preserve_observed_home(local, prior)
                    self._check_agy_native_writes(disk.get("sessions") or [], local_sessions)
                    sessions = self._merge_owned(
                        disk.get("sessions") or [],
                        {row["session_id"]: row for row in local_sessions},
                        "session_id",
                    )
                    tasks, requests = self._merge_task_history(disk, own, self._released_history_ids(sessions))
                    atomic_write_json(
                        path,
                        {
                            **{
                                key: disk[key]
                                for key in ("agy_slot_epoch", "agy_binding_release_epochs")
                                if key in disk
                            },
                            "sessions": sessions,
                            "tasks": tasks,
                            "requests": requests,
                        },
                    )
                    staged = {row["task_id"] for row in own.get("staged", [])}
                    if staged:
                        published = []
                        for row in tasks:
                            if row["task_id"] in staged and row.get("settled"):
                                receipt = self._publish_receipt(row)
                                if receipt is not None:
                                    published.append(receipt)
                        own["published_receipts"] = published
                    # Publish according to the committed rows. A stale snapshot
                    # can contain records already settled or acked by a sibling.
                    own["tasks"] = [
                        row for row in tasks if self._is_mine(row.get("owner_pid"), row.get("owner_create_time"))
                    ]
                return
            except (PermissionError, FileLockTimeout):
                if attempt + 1 == STATE_WRITE_ATTEMPTS:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(remaining, random.uniform(0.5, 1) * STATE_WRITE_RETRY_BASE_SEC * (2**attempt)))

    def save(self) -> None:
        self._pending_state = self._own_rows()
        self._save_gen += 1
        self._pending_gen = self._save_gen
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            own, self._pending_state = self._pending_state, None
            try:
                self._write_state(own)
            except Exception as exc:
                self._pending_state = own
                self._pending_gen = self._save_gen
                self._state_error = exc
                raise
            self._flushed_gen = self._save_gen
            self._state_error = None
            return
        if self._flush_task is None or self._flush_task.done():
            self._flush_task = loop.create_task(self._flush_state_loop(), name="state-flush")

    async def _flush_state_loop(self) -> None:
        # No await between seeing _pending_state is None and returning, so
        # save() cannot observe a still-running flush task and skip creating
        # a new one after this loop has already decided to exit.
        while self._pending_state is not None:
            own, gen = self._pending_state, self._pending_gen
            self._pending_state = None
            try:
                await asyncio.to_thread(self._write_state, own)
            except Exception as exc:
                # Keep the newest snapshot. A later save or flush can retry it.
                if self._pending_state is None:
                    self._pending_state = own
                    self._pending_gen = gen
                self._state_error = exc
                log.exception("could not write state.json")
                return
            self._flushed_gen = gen
            self._staged_receipts.difference_update(row["task_id"] for row in own.get("staged", []))
            for receipt in own.get("published_receipts", []):
                self._enqueue_billing(receipt)
            committed = {
                row["task_id"] for row in own["tasks"] if row["status"] in TERMINAL_STATUSES and row.get("settled")
            }
            fresh = any(
                row["task_id"] in committed and not row.get("acked") and row["task_id"] not in self._published
                for row in own["tasks"]
            )
            self._published.update(committed)
            if fresh:
                self._any_done_event.set()
                self._any_done_event = asyncio.Event()
            self._state_error = None

    async def flush_state(self) -> bool:
        """Wait until every save() issued so far is on disk.

        Generation-scoped and returns True iff that generation landed on
        disk: a save() issued *after* this call does not block it, so
        concurrent saves can no longer trigger the spurious "could not
        persist state.json" raise. Persistent write failures degrade to a
        logged warning — a broken disk must not kill coordination; the next
        save() retries the same rows because snapshots are cumulative.
        Callers that cannot proceed on stale disk (start, stop) check the
        return value; wait_task reports it as ``persisted``.
        """
        target = self._save_gen
        for _ in range(STATE_FLUSH_ATTEMPTS):
            while self._flushed_gen < target:
                task = self._flush_task
                fresh = False
                if task is None or task.done():
                    if self._pending_state is None:
                        break
                    task = asyncio.create_task(self._flush_state_loop(), name="state-flush")
                    self._flush_task = task
                    fresh = True
                # Poll the shared flusher instead of awaiting it to the end:
                # under steady save() traffic the loop keeps draining newer
                # snapshots, but our target generation is already on disk.
                await asyncio.wait({task}, timeout=STATE_FLUSH_POLL_SEC)
                if fresh and task.done():
                    break  # this attempt's run finished; retry or give up
            if self._flushed_gen >= target:
                return True
            if self._pending_state is None:
                break
        if self._flushed_gen < target:
            log.warning(
                "state.json persistence degraded (flushed %s of %s saves): %s",
                self._flushed_gen,
                target,
                self._state_error,
            )
        return False

    def touch_activity(self) -> None:
        self._last_activity = time.monotonic()

    def idle_exit_due(self) -> bool:
        idle_sec = self.config.server.idle_exit_sec
        if idle_sec <= 0:
            return False
        if time.monotonic() - self._last_activity < idle_sec:
            return False
        return all(
            task.status not in {TaskStatus.queued, TaskStatus.running} for task in self.tasks.values()
        )

    async def _idle_exit_watchdog(self) -> None:
        try:
            while True:
                await asyncio.sleep(60)
                if not self.idle_exit_due():
                    continue
                idle_sec = self.config.server.idle_exit_sec
                log.info(
                    "no MCP activity for %s seconds and no queued/running tasks; self-exiting",
                    idle_sec,
                )
                # Clear before stop() so a CancelledError from stop cancelling
                # this task cannot skip os._exit once the exit decision is made.
                self._watchdog = None
                try:
                    await self.stop()
                finally:
                    os._exit(0)
        except asyncio.CancelledError:
            raise

    @staticmethod
    def _unfinished(row: dict) -> bool:
        return row.get("status") not in TERMINAL_STATUSES or not row.get("settled", True)

    def _interrupted(self, row: dict, *, startup: bool) -> bool:
        if not self._unfinished(row) or row.get("inbox_home") not in (None, self._inbox_home):
            return False
        if not startup and row.get("inbox_home") != self._inbox_home:
            return False
        pid, created = row.get("owner_pid"), row.get("owner_create_time")
        if pid is None and created is None:
            # Only the cold loader adopts pre-ownership records. A missing
            # identity in the live protocol does not prove the writer died.
            return startup and not row.get("inbox_home")
        return not self._is_mine(pid, created) and owner_exit_confirmed(pid, created)

    def _pending_receipt_ids(self) -> set[str]:
        return {f.name.removesuffix(".json.pending") for f in (self.home / "receipts").glob("*.json.pending")}

    def _recover_locked(self, disk: dict, *, startup: bool, candidates: set[str] | None = None) -> set[str]:
        """Recheck ownership on the locked snapshot. No restart or worker action here."""
        sessions = {s["session_id"]: s for s in disk.get("sessions") or [] if isinstance(s, dict)}
        recovered = []
        staged = self._pending_receipt_ids()
        for row in disk.get("tasks") or []:
            if not isinstance(row, dict):
                continue
            if candidates is not None and row.get("task_id") not in candidates:
                continue
            if row.get("inbox_home") not in (None, self._inbox_home):
                continue
            if not self._unfinished(row):
                # Upgrade the old crash shape as well: a restart may already
                # have settled the index while leaving a premature public file.
                if (
                    startup
                    and row.get("error") == "bridge_restarted"
                    and row.get("stop_reason") == "needs_verification"
                ):
                    self._repair_legacy_receipt(row, sessions.get(row["session_id"]))
                if row.get("task_id") in staged:
                    self._publish_receipt(row)
                continue
            if not self._interrupted(row, startup=startup):
                continue
            task = _decode_task(row)
            task.status = TaskStatus.failed
            task.stop_reason = "needs_verification"
            task.acked = False
            task.acked_at = None
            task.settled = True
            task.last_active_step = task.last_active_step or ("running" if task.started_at else "queued")
            task.error = "bridge_restarted"
            # The artifact may be an uncommitted success. Retain the file
            # as evidence but never offer it as a verified result.
            task.result_text = ""
            task.result_chars = 0
            task.result_stored = False
            task.result_bytes = None
            task.result_sha256 = None
            task.codex_final = None
            task.codex_commands = None
            task.codex_empty_failure_exit = None
            task.benign_platform_noise = {}
            task.finished_at = iso()
            if task.files_changed_state == FilesChangedState.pending:
                task.files_changed_state = (
                    FilesChangedState.collected
                    if task.files_changed or task.files_changed_total > 0
                    else FilesChangedState.unavailable
                )
            session_row = sessions.get(task.session_id)
            session = Session.model_validate(session_row) if session_row else None
            self._interrupted_receipt(task, session)
            row.update(self._state_task_row(task))
            recovered.append(row)
        if recovered:
            atomic_write_json(state_path(self.home), disk)
            for row in recovered:
                self._publish_receipt(row)
        return {row["task_id"] for row in recovered}

    def _repair_legacy_receipt(self, row: dict, session_row: dict | None) -> None:
        dest = receipt_path(row["task_id"], self.home)
        try:
            existing = read_json_strict(dest, None)
        except ValueError:
            return
        if not isinstance(existing, dict) or existing.get("task_id") != row["task_id"]:
            return
        if all(existing.get(key) == row.get(key) for key in ("status", "stop_reason")):
            return
        task = _decode_task(row)
        session = Session.model_validate(session_row) if session_row else None
        self._interrupted_receipt(task, session)
        self._publish_receipt(row)

    def _interrupted_receipt(self, task: Task, session: Session | None) -> None:
        # Pre-staging versions may already have exposed success for an
        # unsettled turn. Keep the exact bytes outside the *.json export set.
        dest = receipt_path(task.task_id, self.home)
        for path in (dest, dest.with_suffix(".json.pending")):
            if path.exists():
                os.replace(path, dest.with_suffix(f".uncommitted-{uuid.uuid4().hex}"))
        atomic_write_json(dest.with_suffix(".json.pending"), self._receipt_payload(task, session))

    def _load_state(self, *, startup: bool = False) -> dict[str, Any]:
        """Read state.json, isolating unparsable data instead of deadlocking on it.

        _write_state refuses to treat invalid JSON as empty, so a corrupt file is
        never overwritten. Left in place it also fails every later write, so the
        process would never start again without deleting the file by hand.
        Renaming keeps the evidence and lets startup continue from empty state.
        """
        path = state_path(self.home)
        lock_path = path.with_name(f"{path.name}.lock")
        with file_lock(lock_path, timeout_sec=STATE_LOCK_TIMEOUT_SEC):
            try:
                missing = object()
                payload = read_json_strict(path, missing)
                if payload is missing:
                    if self._slot_rotation:
                        verify_unused_slot_home(self.home)
                    return {}
                if self._slot_rotation:
                    validate_slot_state(payload)
            except (json.JSONDecodeError, UnicodeDecodeError):
                if self._slot_rotation:
                    raise SlotGuardError("Bridge state is unreadable; slot rotation requires recovery") from None
                # The lock only serialises concurrent writers, not a later start
                # that finds a fresh state.json corrupt again within the same
                # second, so the name needs a unique suffix of its own.
                stamp = time.strftime("%Y%m%d-%H%M%S")
                quarantine = path.with_name(
                    f"{path.name}.corrupt-{stamp}-{uuid.uuid4().hex[:8]}"
                )
                os.replace(path, quarantine)
                log.warning("moved unreadable %s to %s; starting from empty state", path, quarantine)
                self._state_quarantined = True
                return {}
            if startup and isinstance(payload, dict):
                if "agy_slot_epoch" in payload or "agy_binding_release_epochs" in payload:
                    validate_slot_state(payload)
                self._recover_locked(payload, startup=True)
        if not isinstance(payload, dict):
            log.warning("ignoring non-object %s; starting from empty state", path)
            return {}
        return payload

    async def start(self) -> None:
        self._stopping = False
        install_host_env(self.config.env)
        reap_orphans(self.home)
        payload = await asyncio.to_thread(self._load_state, startup=True)
        pending_sessions = {
            row["session_id"]
            for row in payload.get("tasks") or []
            if isinstance(row, dict)
            and (self._unfinished(row) or row.get("error") == "bridge_restarted")
            and isinstance(row.get("session_id"), str)
        }
        foreign_task_ids = {
            raw["task_id"]
            for raw in payload.get("tasks") or []
            if isinstance(raw, dict)
            and isinstance(raw.get("task_id"), str)
            and (self._unfinished(raw) or self._foreign_live(raw.get("owner_pid"), raw.get("owner_create_time")))
        }
        held_sessions = {raw["session_id"] for raw in payload.get("tasks") or [] if self._unfinished(raw)}
        for raw in payload.get("sessions") or []:
            session = Session.model_validate(raw)
            if session.session_id in held_sessions or self._foreign_live(session.owner_pid, session.owner_create_time):
                continue
            self._stamp_owner(session)
            if session.proc_state in {ProcState.busy, ProcState.spawning, ProcState.ready}:
                session.proc_state = ProcState.idle_unloaded
            if session.agy_project_id and session.native_session_id and session.session_id in pending_sessions:
                self._restore_agy_conflict(session)
            session.pid = None
            self.sessions[session.session_id] = session
        for raw in payload.get("tasks") or []:
            task = _decode_task(raw)
            if task.task_id in foreign_task_ids:
                continue
            # Retain a legacy veto before startup can prune the last witness.
            if task.requested_permission_mode == "workspace_write_mxc" and task.session_id in self.sessions:
                self.sessions[task.session_id].mxc_write_origin = True
            self._stamp_owner(task)
            if task.files_changed_state == FilesChangedState.pending and task.status in TERMINAL_STATUSES:
                task.files_changed_state = (
                    FilesChangedState.collected
                    if task.files_changed or task.files_changed_total > 0
                    else FilesChangedState.unavailable
                )
            self.tasks[task.task_id] = task
            done = asyncio.Event()
            done.set()
            self._done[task.task_id] = done
        for raw in payload.get("requests") or []:
            if not isinstance(raw, dict):
                continue
            rid = raw.get("request_id")
            tid = raw.get("task_id")
            fp = raw.get("fingerprint")
            if rid and fp and tid in self.tasks:
                self._requests[rid] = (fp, tid)
        self._adopted_sessions = {row["session_id"] for row in payload.get("sessions") or []}
        self._adopted_tasks = {row["task_id"] for row in payload.get("tasks") or []}
        if self._state_quarantined:
            # The tasks map is empty only because state was quarantined, not
            # because the tasks are gone: sweeping now would delete result
            # files whose rows live in the corrupt file (review).
            log.warning("state.json was quarantined; skipping orphan result sweep")
        else:
            self._sweep_orphan_results(foreign_task_ids)
        # Stamp adopted owners onto disk first so a following prune is not
        # undone by _merge_owned treating the old unowned rows as foreign.
        self.save()
        if not await self.flush_state():
            raise RuntimeError("could not persist state.json") from self._state_error
        self._prune()
        self.save()
        if not await self.flush_state():
            raise RuntimeError("could not persist state.json") from self._state_error
        self.touch_activity()
        if self.config.server.idle_exit_sec > 0:
            self._watchdog = asyncio.create_task(
                self._idle_exit_watchdog(),
                name="idle-exit-watchdog",
            )

    def _restore_agy_conflict(self, session: Session) -> None:
        if session.agy_native_identity_conflict:
            return
        # A hard exit can land the conflict in the transcript before its state update.
        try:
            trace = transcript_path(session.session_id, self.home.resolve())
            if trace.resolve() != trace:
                session.agy_native_identity_conflict = True
                return
            for event in read_events_tail(session.session_id, self.home):
                if not isinstance(event, dict):
                    continue
                data = event.get("data")
                payload = data.get("payload") if isinstance(data, dict) else None
                ids = (
                    agy_event_native_ids(payload, session.agy_project_id, allow_empty=True)
                    if isinstance(payload, dict)
                    else set()
                )
                if event.get("type") == "agy_identity_conflict" or ids is None or ids - {session.native_session_id}:
                    session.agy_native_identity_conflict = True
                    return
        except (OSError, RuntimeError):
            session.agy_native_identity_conflict = True
            log.exception("could not verify AGY restart evidence for session %s", session.session_id)

    async def stop(self) -> None:
        self._stopping = True
        await self._quota_cache.close()
        watchdog = self._watchdog
        self._watchdog = None
        if watchdog is not None:
            watchdog.cancel()
        idles = list(self._idle.values())
        for idle in idles:
            idle.cancel()
        self._idle.clear()
        if idles:
            # Await cancellation so an in-flight idle unload finishes
            # unwinding before adapter shutdown — otherwise the loop may close
            # with a worker half-reaped.
            await asyncio.wait(idles, timeout=STOP_TASK_GRACE_SEC)
        finishing = set(self._receipt_writes.values())
        for task in self.tasks.values():
            if task.status == TaskStatus.queued:
                queued = self._bg.pop(task.task_id, None)
                if queued is not None and not queued.done():
                    queued.cancel()
                    finishing.add(queued)
                queued_session = self.sessions[task.session_id]
                self._mark_task_cancelled(task, queued_session)
                finishing.add(self._receipt_writer(task, queued_session))
        for task_id, bg in self._bg.items():
            if not bg.done():
                finishing.add(bg)
                if task_id not in self._receipt_writes:
                    bg.cancel()
        if finishing:
            _done, pending = await asyncio.wait(finishing, timeout=STOP_TASK_GRACE_SEC)
            if pending:
                log.warning(
                    "%d task(s) did not finish cancelling within %ss",
                    len(pending),
                    STOP_TASK_GRACE_SEC,
                )
        for session_id, adapter in list(self._adapters.items()):
            session = self.sessions.get(session_id)
            if session is not None:
                try:
                    await adapter.shutdown(session)
                except Exception:
                    log.exception("shutdown failed for %s", session_id)
                if session.proc_state != ProcState.dead:
                    session.proc_state = ProcState.idle_unloaded
        self._adapters.clear()
        try:
            flush_pending(self.home)
        except OSError:
            log.exception("could not flush transcripts during shutdown")
        self.save()
        if not await self.flush_state():
            raise RuntimeError("could not persist state.json") from self._state_error
        with self._billing_lock:
            billing_work = self._billing_work
        if billing_work is not None:
            _, pending_billing = await asyncio.wait({asyncio.wrap_future(billing_work)}, timeout=BILLING_STOP_GRACE_SEC)
            if pending_billing:
                log.warning("billing ledger still draining at shutdown; saved receipts are available for backfill")

    def _adapter_for(self, session: Session) -> Adapter:
        existing = self._adapters.get(session.session_id)
        if existing is not None:
            return existing
        agent = self.config.get(session.agent)
        adapter: Adapter
        if self._mxc_root is not None and self._mxc_writes.get(session.session_id):
            adapter = CodexAdapter(agent, self.home, self.config.env, mxc_write=True, mxc_root=self._mxc_root)
        else:
            adapter = build_adapter(agent, self.home, self.config.env)
        if isinstance(adapter, AgyAdapter):
            adapter.persist_checkpoint = self._persist_agy_checkpoint
        elif isinstance(adapter, CodexAdapter):
            adapter.observed_homes = self._codex_observed_homes
        self._adapters[session.session_id] = adapter
        return adapter

    async def _persist_agy_checkpoint(self, session: Session, task: Task, native_id: str | None) -> bool:
        if self.sessions.get(session.session_id) is not session or task.status != TaskStatus.running:
            return False
        previous = session.native_session_id
        if native_id is not None:
            if session.agy_native_identity_conflict or previous is not None or task.agy_launch_attempted is not True:
                return False
            session.native_session_id = native_id
        self.save()
        if await self.flush_state():
            return True
        if native_id is not None:
            session.native_session_id = previous
            self.save()  # Replace any failed queued snapshot before it can be retried.
        return False

    def _task_pending(self, task: Task) -> bool:
        return (
            task.status not in TERMINAL_STATUSES
            or not task.settled
            or (task.task_id in self._launched and task.task_id not in self._published)
        )

    def _busy_task(self, session_id: str) -> Task | None:
        for task in self.tasks.values():
            if task.session_id == session_id and self._task_pending(task):
                return task
        return None

    def _active_agents(self) -> dict[str, AgentConfig]:
        enabled = [item.strip() for item in self.config.server.enabled_agents if item.strip()]
        if not enabled:
            return dict(self.config.agents)
        allowed = set(enabled)
        if "fake" in self.config.agents:
            allowed.add("fake")
        return {name: cfg for name, cfg in self.config.agents.items() if name in allowed}

    async def list_agents(self, *, include_models: bool = False) -> list[dict]:
        async def describe(cfg: AgentConfig) -> dict:
            row = await probe_agent(cfg, self.config.env, include_models=include_models)
            if cfg.protocol == "agy":
                row["agy_shell_sandbox"] = agy_shell_config_status(cfg).model_dump(mode="json")
            row["quota"] = await self._quota_for(cfg, available=bool(row.get("available")))
            return row

        return list(await asyncio.gather(*(describe(cfg) for cfg in self._active_agents().values())))

    async def _quota_for(self, cfg: AgentConfig, *, available: bool) -> dict:
        """The ``quota`` block for one ``list_agents`` row. Never raises, never gates ``available``."""
        quota_cfg = self.config.quota
        if not quota_cfg.enabled:
            return unknown_quota("quota lookup is disabled ([quota] enabled = false)").model_dump(mode="json")
        if not available:
            return unknown_quota("worker command not found").model_dump(mode="json")
        try:
            env = await asyncio.to_thread(build_worker_env, cfg.env, config=self.config.env, log_fill=False)
        except Exception as exc:
            log.warning("could not build the worker env for %s quota lookup: %s", cfg.name, exc)
            return unknown_quota(f"worker environment unavailable: {type(exc).__name__}").model_dump(mode="json")
        return await fetch_quota(
            cfg,
            env,
            cache=self._quota_cache,
            timeout_sec=quota_cfg.timeout_sec,
            providers=provider_table(self.config),
        )

    SIBLING_CACHE_SEC = 60

    async def _sibling_count(self, *, refresh: bool = False) -> int:
        now = time.monotonic()
        if not refresh and self._sibling_cache is not None:
            cached_at, count = self._sibling_cache
            if now - cached_at < self.SIBLING_CACHE_SEC:
                return count
        try:
            count = await asyncio.to_thread(count_sibling_servers)
        except (psutil.Error, OSError) as exc:
            log.warning("could not count sibling agent-bridge servers: %s", exc)
            count = 0
        self._sibling_cache = (time.monotonic(), count)
        return count

    async def env_status(self) -> dict:
        status = describe_env(self.config.env)
        if self.config.warnings:
            status.setdefault("warnings", []).extend(self.config.warnings)
        siblings = await self._sibling_count()
        if siblings > 0:
            warnings = status.setdefault("warnings", [])
            warnings.append(
                f"{siblings} other agent-bridge server instance(s) running on this machine "
                "(coordinator threads may each hold an instance; "
                "counts alone do not imply orphaned processes)"
            )
        return status

    def coordinator_status(self) -> dict:
        cfg = self.config.coordinator
        status = {
            "mode": cfg.mode,
            "hint": COORDINATOR_MODE_HINTS.get(cfg.mode, COORDINATOR_MODE_HINTS["auto"]),
            "instructions": cfg.instructions or None,
            "runtime_context": self.runtime_context,
            "dispatch_enabled": self.dispatch_enabled,
        }
        server = self.config.server
        if server.managed_work_root is not None:
            status["managed_work_root"] = str(server.managed_work_root)
            status["managed_volume_id"] = str(server.managed_volume_id)
        return status

    def set_preferences(
        self,
        *,
        mode: str | None = None,
        instructions: str | None = None,
    ) -> dict:
        if not self.dispatch_enabled:
            raise RuntimeError(NESTED_PREFERENCES_ERROR)
        if mode is None and instructions is None:
            raise ValueError("provide mode and/or instructions")
        if mode is not None:
            mode = normalize_coordinator_mode(mode, strict=True)
        path = write_coordinator_overlay(self.home, mode=mode, instructions=instructions)
        # The running instance applies the change immediately; the file makes
        # it stick for every Bridge instance started after this.
        if mode is not None:
            self.config.coordinator.mode = mode
        if instructions is not None:
            self.config.coordinator.instructions = instructions.strip()
        notes = [
            "active in this Bridge instance now; other running instances pick it up at their next start"
        ]
        if mode is not None and os.environ.get("AGENT_BRIDGE_MODE"):
            notes.append(
                "this host pins mode via AGENT_BRIDGE_MODE, which outranks the file "
                "after a restart; the saved mode applies to hosts without that pin"
            )
        return {"coordinator": self.coordinator_status(), "path": str(path), "notes": notes}

    def _refresh_agy_slots(self) -> None:
        """Called under the dispatch lock. Publish all validated slot settings together."""
        path = self.home / "agents.toml"

        def stamp() -> tuple[int, int, int] | None:
            try:
                info = path.stat()
            except FileNotFoundError:
                return None
            return info.st_mtime_ns, info.st_size, info.st_ino

        try:
            current = stamp()
            if current == self._slot_overlay_stamp:
                return
            if current is not None and current[1] == 0 and self._slot_rotation:
                raise SlotGuardError("AGY slot configuration is empty; finish writing agents.toml and retry")
            settings = load_slot_overlays(self.home, [k for k, a in self.config.agents.items() if a.protocol == "agy"])
            if stamp() != current:
                raise SlotGuardError("AGY slot configuration changed during admission; retry")
        except (OSError, ValueError) as exc:
            raise SlotGuardError("AGY slot configuration is unreadable or invalid; fix agents.toml and retry") from exc
        self._slot_rotation = any(slots.enabled for slots in settings.values())
        for name, slots in settings.items():
            agent = self.config.agents[name]
            if agent.agy_slots != slots:
                self.config.agents[name] = agent.model_copy(update={"agy_slots": slots})
        # Equal-length in-place edits can share an NTFS timestamp tick. Cache
        # the stamp only after it has aged beyond filesystem clock granularity.
        self._slot_overlay_stamp = (
            current if current is None or time.time_ns() - current[0] >= 1_000_000_000 else object()
        )

    async def _admit_agy_turn(
        self, admissions: contextlib.AsyncExitStack, agent: AgentConfig, session: Session
    ) -> bool:
        if agent.protocol != "agy":
            return False
        if session.agy_native_identity_conflict:
            raise SlotGuardError("AGY binding has conflicting native identity evidence")
        if session.agy_project_id and not session.native_session_id and session.agy_first_task_id:
            attempts = [task for task in self.tasks.values() if task.session_id == session.session_id]
            if (
                not any(task.task_id == session.agy_first_task_id for task in attempts)
                or (session.agy_reused and len(attempts) < 2)
                or any(not agy_launch_excluded(task) for task in attempts)
            ):
                raise SlotGuardError(
                    "AGY first turn may have started without a saved identity; keep the binding for review"
                )
        self._refresh_agy_slots()
        agent = self.config.get(session.agent)
        # Capture this turn's settings even on the ordinary cwd route. A later
        # admission can reload the config while this session's worker is starting.
        adapter = self._adapter_for(session)
        adapter.agent = agent
        if not agent.agy_slots.enabled and session.agy_slot is None and session.agy_project_id is None:
            return False

        prepared = session.model_copy()
        try:
            adapter.prepare_turn(prepared)
            slot = bound_slot(prepared, agent.agy_slots)
            if slot is not None:
                targets = [slot]
            elif prepared.native_session_id:
                # A legacy continuation has no project metadata. Protect its queued
                # turn against every configured slot until the native turn finishes.
                targets = agent.agy_slots.slots
            else:
                raise SlotGuardError("AGY session has no provable project binding")
            prior_slot = bound_slot(session, agent.agy_slots)
            for target in sorted(targets, key=lambda s: s.project_id):
                await admit_slot_turn(
                    admissions,
                    self.home,
                    target,
                    agy_projects_dir(),
                    resume_session_id=(
                        session.session_id if slot and (prepared.native_session_id or slot == prior_slot) else None
                    ),
                    resume_id_after_opt_out=(
                        prepared.native_session_id
                        if not agent.agy_slots.enabled or target not in agent.agy_slots.slots
                        else None
                    ),
                )
        except (OSError, SlotGuardError, asyncio.CancelledError):
            if session.session_id not in self.sessions:
                self._adapters.pop(session.session_id, None)
            raise
        session.agy_slot, session.agy_project_id = prepared.agy_slot, prepared.agy_project_id
        return True

    async def dispatch_task(
        self,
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
        readonly: bool = False,
    ) -> dict:
        if not self.dispatch_enabled:
            raise RuntimeError(NESTED_DISPATCH_ERROR)
        if self.config.coordinator.mode == "manual" and not user_requested:
            raise RuntimeError(
                "coordinator mode is manual: dispatch only when the user explicitly "
                "asked for a worker on this task. If they did, retry with "
                "user_requested=true; otherwise do the work yourself."
            )
        if request_id is not None:
            try:
                request_id = str(uuid.UUID(request_id))
            except ValueError:
                raise ValueError("request_id must be a UUID") from None
        cwd_path = Path(cwd)
        if not isinstance(readonly, bool):
            raise ValueError("readonly must be a boolean")
        agent_cfg = self.config.get(agent)
        scope = self._mxc_root if agent_cfg.protocol == "codex" else None
        if scope is not None and not readonly:
            scope.verify(cwd_path)
            scope.check_launcher(agent_cfg, self.config.env)
        server = self.config.server
        resolved_cwd, managed = resolve_dispatch_workspace(cwd_path, server.managed_work_root)
        if server.enabled_agents and agent not in self._active_agents():
            enabled = ", ".join(sorted(self._active_agents())) or "(none)"
            raise KeyError(f"agent {agent!r} is disabled by server.enabled_agents; enabled: {enabled}")
        if agent_cfg.protocol == "agy" and (issue := agy_shell_config_issue(agent_cfg)):
            raise AgyShellConfigError(issue)
        if readonly and agent_cfg.protocol != "codex":
            raise ValueError("readonly requires the codex protocol")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("metadata must be a string map")
        if metadata is not None and any(isinstance(key, str) and key.casefold() == "readonly" for key in metadata):
            raise ValueError("metadata.readonly is reserved; use the top-level readonly boolean")
        envelope = Task.freeze_metadata(dict(metadata or {}))
        allow_xhigh = agent_cfg.protocol in {"agy", "codex"}
        effort = normalize_effort(effort, agent=agent, allow_xhigh=allow_xhigh)
        # Compare supplied arguments, not selections inherited from a mutable session.
        request: tuple = (agent, message, str(resolved_cwd), session_id, model, effort, title, user_requested)
        if envelope or readonly:
            request += (sorted(envelope.items()), readonly)
        async with self._lock, contextlib.AsyncExitStack() as admissions:
            if request_id is not None and request_id in self._requests:
                previous_fp, task_id = self._requests[request_id]
                if previous_fp != _request_fingerprint(request):
                    raise ValueError("request_id is already bound to a different dispatch request")
                task = self.tasks[task_id]
                return {
                    "task_id": task.task_id,
                    "session_id": task.session_id,
                    "agent": task.agent,
                    "metadata": dict(task.metadata),
                    "readonly": task.readonly,
                    "model": task.model,
                    "effort": task.effort,
                    "request_id": request_id,
                    "reused": True,
                    "persisted": await self.flush_state(),
                }
            if self._flush_task is not None and not self._flush_task.done():
                await self.flush_state()
            if self._stopping:
                raise RuntimeError("Bridge is stopping")
            if managed and server.managed_volume_id is not None:
                validate_managed_volume(resolved_cwd, server.managed_volume_id)
            if session_id:
                session = self.sessions.get(session_id)
                if session is None:
                    raise KeyError(f"unknown session {session_id}")
                if session.agent != agent:
                    raise ValueError(f"session {session_id} belongs to agent {session.agent}, not {agent}")
                if scope is None and session.mxc_write_origin:
                    raise ValueError("MXC session cannot resume in ordinary mode; start a fresh session")
                if scope is not None and self._mxc_writes.get(session_id) != (not readonly):
                    raise ValueError("MXC requires a fresh session or the same mode in this process")
                if scope is not None and not readonly and not session.native_session_id:
                    raise ValueError("MXC follow-up requires an established thread")
                if session.agy_cleanup_id:
                    raise SlotGuardError("AGY session ended by confirmed slot cleanup or binding release")
                bound_cwd = Path(session.cwd)
                if scope is not None and not readonly and bound_cwd != cwd_path:
                    raise ValueError("MXC follow-up requires the same startup workspace")
                # Check any different spelling of the stored path as well. A
                # moved managed path must not resume via its external target.
                bound_resolved = resolved_cwd
                if bound_cwd != cwd_path:
                    if server.managed_work_root is None:
                        bound_resolved = bound_cwd.resolve()
                    else:
                        bound_resolved, _ = resolve_dispatch_workspace(bound_cwd, server.managed_work_root)
                if bound_resolved != resolved_cwd:
                    raise ValueError(
                        f"session {session.session_id} is bound to {session.cwd}; "
                        "follow-up cwd must be the same project folder"
                    )
                busy = self._busy_task(session.session_id)
                if busy is not None:
                    raise RuntimeError(
                        f"session {session.session_id} is busy with {busy.task_id}; call wait_task first"
                    )
            else:
                session = Session(
                    session_id=_new_id("sess"),
                    agent=agent,
                    cwd=str(resolved_cwd),
                    mxc_write_origin=scope is not None and not readonly,
                    model=model,
                    effort=effort,
                    title=title,
                    proc_state=ProcState.spawning,
                )
                self._stamp_owner(session)
            previous_binding = (session.agy_slot, session.agy_project_id)
            guarded = await self._admit_agy_turn(admissions, agent_cfg, session)
            if session_id is None:
                self.sessions[session.session_id] = session
                if scope is not None:
                    self._mxc_writes[session.session_id] = not readonly
            if model:
                session.model = model
            if effort:
                session.effort = effort
            if title:
                session.title = title
            session.last_active_at = iso()
            task = Task(
                task_id=_new_id("task"),
                session_id=session.session_id,
                agent=agent,
                message=message,
                cwd=session.cwd,
                model=model or session.model,
                effort=effort or session.effort,
                status=TaskStatus.queued,
                settled=False,
                metadata=envelope,
                inbox_home=self._inbox_home,
                readonly=readonly,
                agy_shell_sandbox=agy_shell_config_status(agent_cfg) if agent_cfg.protocol == "agy" else None,
            )
            if agent_cfg.protocol == "agy":
                if guarded and session.agy_project_id:
                    task.agy_launch_attempted = False
                    task.agy_launch_persistence_required = True
                if session_id is None:
                    session.agy_first_task_id = task.task_id
                else:
                    session.agy_reused = True
            self._stamp_owner(task)
            self.tasks[task.task_id] = task
            self._launched.add(task.task_id)
            session._latest_local_task = task.task_id
            if request_id is not None:
                self._requests[request_id] = (_request_fingerprint(request), task.task_id)
            self._done[task.task_id] = asyncio.Event()
            self._cancel_idle(session.session_id)
            self._prune()
            self.save()
            # The task row and request_id binding must reach disk before the
            # worker starts: a crash between them would otherwise replay the
            # dispatch as a duplicate. Failure degrades to persisted=False,
            # never a rejected dispatch.
            log.info(
                "task_dispatched task_id=%s session_id=%s agent=%s",
                task.task_id,
                session.session_id,
                agent,
            )
            persisted = False
            try:
                persisted = await self.flush_state()
            finally:
                if task.status == TaskStatus.queued:
                    if guarded and not persisted:
                        task.agy_launch_attempted = False
                        task.status = TaskStatus.failed
                        task.error = "AGY slot admission was not persisted; worker was not started"
                        task.finished_at = iso()
                        session.proc_state = ProcState.idle_unloaded
                        session.agy_slot, session.agy_project_id = previous_binding
                        await self._finish_receipt(task, session)
                    elif self._stopping:
                        self._mark_task_cancelled(task, session)
                        await self._finish_receipt(task, session)
                    else:
                        # A dropped dispatch caller does not cancel an accepted turn.
                        self._bg[task.task_id] = asyncio.create_task(
                            self._run_task(task.task_id), name=f"task-{task.task_id}"
                        )
        return {
            "task_id": task.task_id,
            "session_id": session.session_id,
            "agent": agent,
            "metadata": dict(task.metadata),
            "readonly": task.readonly,
            "model": session.model,
            "effort": session.effort,
            "persisted": persisted,
            **({"request_id": request_id, "reused": False} if request_id is not None else {}),
        }

    async def _run_task(self, task_id: str) -> None:
        started_monotonic = time.monotonic()
        task = self.tasks[task_id]
        if task.status != TaskStatus.queued:
            return
        session = self.sessions[task.session_id]
        adapter = self._adapter_for(session)
        agent_cfg = self.config.get(session.agent)
        task.status = TaskStatus.running
        task.last_active_step = "preparing"
        task.started_at = iso()
        session.proc_state = ProcState.busy
        session.last_active_at = iso()
        self.save()
        watch = None
        before: dict[str, tuple[int, int]] | None = None
        try:
            if self._mxc_root is not None and agent_cfg.protocol == "codex":
                if self._mxc_writes.get(session.session_id) != (not task.readonly):
                    raise ValueError("MXC turn lost its session binding")
                if not task.readonly:
                    if not isinstance(adapter, CodexAdapter) or not adapter.bound_to_mxc(self._mxc_root):
                        raise ValueError("MXC requires the controlled Codex adapter")
                    self._mxc_root.verify(Path(task.cwd))
            if agent_cfg.protocol == "agy":
                if adapter.agent.agy_slots.enabled and not (session.agy_project_id or session.native_session_id):
                    raise SlotGuardError("AGY worker has no persisted slot binding")
            else:
                adapter.prepare_turn(session)
            mark_worker_activity(session.session_id, self.home)
            if not task.readonly:
                before = await asyncio.to_thread(snapshot_workspace, task.cwd)
            else:
                task.files_changed_state = FilesChangedState.unavailable
            limit = agent_cfg.stall_timeout_sec
            turn_cap = agent_cfg.turn_timeout_sec
            watch = (
                asyncio.create_task(
                    self._stall_watch(task, session, adapter, limit, turn_cap),
                    name=f"stall-{task_id}",
                )
                if limit > 0 or turn_cap > 0
                else None
            )
            if task.settled or task.status != TaskStatus.running:
                return
            task.last_active_step = "worker"
            # ToolWatch emits only sanitized progress. save coalesces bursts
            # and the writer still serializes with admission/ack checkpoints.
            task._progress = self.save
            result = await adapter.run_turn(session, task)
            if task.settled:
                return
            if result.native_session_id:
                session.native_session_id = result.native_session_id
            if result.observed_model:
                task.observed_model = result.observed_model
            if result.observed_permission_mode:
                task.observed_permission_mode = result.observed_permission_mode
            if result.agy_shell_sandbox is not None:
                task.agy_shell_sandbox = result.agy_shell_sandbox
            task.result_chars = len(result.text)
            # Worker-derived text crosses the trust boundary here: scrub
            # before it lands in state.json/transcripts/MCP replies.
            task.warnings = [redact_diagnostic(w) for w in result.warnings]
            try:
                raw_result = result.text.encode("utf-8")
                byte_count, digest = len(raw_result), hashlib.sha256(raw_result).hexdigest()
                del raw_result
                atomic_write_text(result_path(task.task_id, self.home), result.text, newline="")
                task.result_bytes = byte_count
                task.result_sha256 = digest
                task.result_stored = True
                task.result_text = _tail(result.text)
            except (OSError, UnicodeError) as exc:
                task.result_stored = False
                task.result_text = _tail(result.text, RESULT_STORE_MAX)
                if isinstance(exc, UnicodeError):
                    task.result_text = task.result_text.encode("utf-8", "replace").decode("utf-8")
                task.warnings.append(f"full result persistence failed: {type(exc).__name__}: {exc}")
                log.exception("could not persist full result for task %s", task.task_id)
            if before is not None:
                inside_changed, outside_changed = await asyncio.to_thread(
                    merge_files_changed, task.cwd, result.files_changed, before
                )
                if task.settled:
                    return
                self._set_files_changed(task, inside_changed, outside_changed)
            if agent_cfg.protocol == "codex":
                task.codex_commands = result.codex_commands
                task.codex_empty_failure_exit = result.codex_empty_failure_exit
                source = result.codex_final
                if (
                    task.result_stored
                    and source
                    and (source.task_id, source.session_id) == (task.task_id, task.session_id)
                ):
                    task.codex_final = source
            task.usage = result.usage
            if session.agent == "grok":
                observed = await asyncio.to_thread(observe_grok_session, session.cwd, session.native_session_id)
                task.observed_model = observed["model"]
                task.observed_effort = observed["effort"]
            elif session.agent == "kimi":
                observed = await asyncio.to_thread(observe_kimi_session, session.native_session_id)
                task.observed_model = observed["model"]
                task.observed_effort = observed["effort"]
                if observed["failure"]:
                    # Kimi answered end_turn, so nothing above this line knows
                    # the turn failed. Say so where the coordinator looks.
                    task.warnings.append(
                        "kimi reported end_turn but the turn failed: "
                        + redact_diagnostic(str(observed["failure"]))
                    )
            else:
                # OpenCode (and any later ACP worker) has no on-disk sampler
                # log. Report the last model/effort the adapter applied.
                task.observed_model = result.observed_model or task.observed_model
                task.observed_effort = result.observed_effort
            # cancel_task's timeout path may already have finalized this task
            # as cancelled; a late turn result must not overwrite that.
            if task.status not in TERMINAL_STATUSES:
                task.stop_reason = result.stop_reason
                if result.error or result.stop_reason in {"needs_verification", "tool_loop_aborted"}:
                    if task_id in self._cancel_requested:
                        task.status = TaskStatus.cancelled
                        task.stop_reason = "cancelled"
                    else:
                        task.status = TaskStatus.failed
                        task.error = redact_diagnostic(result.error or result.stop_reason)
                elif result.stop_reason == "cancelled":
                    task.status = TaskStatus.cancelled
                else:
                    task.status = TaskStatus.completed
                    if agent_cfg.protocol == "codex":
                        task.benign_platform_noise = result.benign_platform_noise
            session.turns += 1
        except ToolLoopAborted as exc:
            if task.status not in TERMINAL_STATUSES:
                task.status = TaskStatus.failed
                task.stop_reason = "tool_loop_aborted"
                task.error = str(exc)
        except asyncio.CancelledError:
            if task.status not in TERMINAL_STATUSES:
                task.status = TaskStatus.cancelled
                task.stop_reason = "cancelled"
        except Exception as exc:
            if isinstance(exc, (AcpError, AgyCheckpointError, AgyShellConfigError)):
                log.warning("task %s failed: %s; failure=%s", task_id, exc, exc.failure.model_dump())
            else:
                log.exception("task %s failed", task_id)
            if task.status not in TERMINAL_STATUSES:
                if task_id in self._cancel_requested:
                    task.status = TaskStatus.cancelled
                    task.stop_reason = "cancelled"
                    task.error = None
                    task.failure = None
                else:
                    task.status = TaskStatus.failed
                    task.error = redact_diagnostic(str(exc))
                    task.failure = (
                        exc.failure if isinstance(exc, (AcpError, AgyCheckpointError, AgyShellConfigError)) else None
                    )
                    if isinstance(exc, AgyShellConfigError):
                        task.agy_shell_sandbox = AgyShellSandboxStatus(state="configuration_conflict", detail=str(exc))
                    task.stop_reason = (
                        "error"
                        if task.failure and not task.failure.prompt_may_have_been_sent
                        else "needs_verification"
                        if agent_cfg.protocol in {"codex", "agy"}
                        and task.last_active_step not in {"preparing", "worker"}
                        else "error"
                    )
        finally:
            task._progress = None
            self._cancel_requested.discard(task_id)
            if watch is not None:
                watch.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watch
            if task.files_changed_state == FilesChangedState.pending:
                if before is None:
                    task.files_changed_state = FilesChangedState.unavailable
                else:
                    try:
                        inside_changed, outside_changed = await asyncio.to_thread(
                            merge_files_changed, task.cwd, [], before
                        )
                        self._set_files_changed(task, inside_changed, outside_changed)
                        task.files_changed_scope = "cwd_snapshot_only"
                    except Exception as exc:
                        task.files_changed_state = FilesChangedState.unavailable
                        task.warnings.append(
                            f"final files_changed collection failed: {type(exc).__name__}: {exc}"
                        )
                        log.exception(
                            "could not collect final workspace changes for task %s",
                            task.task_id,
                        )
            if task.finished_at is None:
                task.finished_at = iso()
            if task.status in {TaskStatus.completed, TaskStatus.failed}:
                cooldown = retry_after_seconds("\n".join([task.error or "", *task.warnings]))
                if cooldown is not None:
                    if task.status == TaskStatus.failed:
                        task.failure = task.failure or TaskFailure(
                            operation="turn", kind="quota", prompt_may_have_been_sent=True
                        )
                        task.failure.retry_after_sec = cooldown
                    task.warnings.append(f"retry_after_sec={cooldown}")
            # A Kimi quota failure arrives as a warning on a "completed" turn.
            if (task.status == TaskStatus.failed and looks_like_quota_error(task.error)) or any(
                looks_like_quota_error(w) for w in task.warnings
            ):
                # The cached "ok" is now a lie; make the next list_agents re-read it.
                self._quota_cache.invalidate(session.agent)
            session.last_active_at = iso()
            if session.proc_state != ProcState.dead:
                session.proc_state = ProcState.ready if adapter.resident else ProcState.idle_unloaded
            try:
                flush_session(session.session_id, self.home)
            except OSError:
                log.exception("could not flush transcript for task %s", task.task_id)
            # The worker and final snapshot are finished. Transfer ownership
            # to the shielded receipt writer before signalling any waiter.
            self._bg.pop(task_id, None)
            await self._finish_receipt(task, session)
            duration_ms = int((time.monotonic() - started_monotonic) * 1000)
            log_method = log.warning if task.status == TaskStatus.failed else log.info
            log_method(
                "task_finished task_id=%s session_id=%s agent=%s status=%s "
                "duration_ms=%s stop_reason=%s error=%r",
                task.task_id,
                task.session_id,
                task.agent,
                task.status.value,
                duration_ms,
                task.stop_reason,
                (task.error or "")[:500],
            )
            self._schedule_idle(session.session_id)

    @staticmethod
    def _set_files_changed(task: Task, paths: list[str], outside: list[str] | None = None) -> None:
        task.files_changed_scope = "cwd_snapshot_and_reports"
        task.files_changed_total = len(paths)
        task.files_changed = paths[:FILES_CHANGED_MAX]
        task.files_changed_truncated = len(paths) > FILES_CHANGED_MAX
        outside = outside or []
        task.files_outside_cwd_total = len(outside)
        task.files_outside_cwd = outside[:FILES_CHANGED_MAX]
        task.files_changed_state = FilesChangedState.collected

    async def _stall_watch(
        self,
        task: Task,
        session: Session,
        adapter: Adapter,
        limit: int,
        turn_cap: int = 0,
    ) -> None:
        """Dual watchdog: ``limit`` bounds worker silence, ``turn_cap`` bounds
        total turn wall-clock. Silence counts worker events and attributable
        adapter activity, so a heartbeat-spamming worker still needs the cap (H-16)."""
        started = time.monotonic()
        while True:
            silence = worker_silence_sec(session.session_id, self.home) or 0.0
            elapsed = time.monotonic() - started
            if limit > 0 and silence >= limit:
                reason = "stalled"
                break
            if turn_cap > 0 and elapsed >= turn_cap:
                reason = "timed_out"
                break
            waits: list[float] = [STALL_POLL_SEC]
            if limit > 0:
                waits.append(limit - silence)
            if turn_cap > 0:
                waits.append(turn_cap - elapsed)
            await asyncio.sleep(max(min(waits), 0.05))
        if task.status in TERMINAL_STATUSES:
            return
        log.warning(
            "task %s %s: cancelling the turn (silence=%.0fs, elapsed=%.0fs)",
            task.task_id,
            reason,
            silence,
            elapsed,
        )
        task.status = TaskStatus.failed
        task.stop_reason = reason
        task.error = (
            f"worker produced no output for {limit}s (stall_timeout_sec); "
            "Bridge cancelled the turn"
            if reason == "stalled"
            else f"turn exceeded turn_timeout_sec={turn_cap}s; Bridge cancelled the turn"
        )
        append_event(
            session.session_id,
            "error",
            {
                "error": task.error,
                "stalled": reason == "stalled",
                "timed_out": reason == "timed_out",
                "stall_timeout_sec": limit,
                "turn_timeout_sec": turn_cap,
            },
            self.home,
        )
        # The turn normally returns (and _run_task tears this watch down)
        # while cancel() is still reaping the worker; shield so that
        # cleanup runs to completion instead of dying with the watch.
        await asyncio.shield(self._cancel_stalled(adapter, session, task.task_id))
        try:
            await asyncio.wait_for(self._done[task.task_id].wait(), timeout=STALL_CANCEL_GRACE_SEC)
        except TimeoutError:
            bg = self._bg.get(task.task_id)
            if bg is not None:
                bg.cancel()

    async def _cancel_stalled(self, adapter: Adapter, session: Session, task_id: str) -> None:
        try:
            await adapter.cancel(session)
        except Exception:
            log.exception("stall cancel failed for task %s", task_id)

    def _sweep_orphan_results(self, foreign_task_ids: set[str]) -> None:
        """Remove result files whose task never reached state.json.

        A crash between the result write and the final save() leaves a file
        no task row ever references (A1). Rows owned by a live sibling
        instance are not in self.tasks, so their files are kept via
        foreign_task_ids.
        """
        results_dir = self.home / "results"
        if not results_dir.is_dir():
            return
        # Re-read state under the same lock writers use: a sibling may have
        # written a task row between the startup snapshot and this sweep —
        # deleting its result file would destroy a live artifact (review).
        path = state_path(self.home)
        lock_path = path.with_name(f"{path.name}.lock")
        try:
            with file_lock(lock_path, timeout_sec=STATE_LOCK_TIMEOUT_SEC):
                disk = read_json_strict(path, {})
        except (OSError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError):
            # Unknown task set — deleting on a stale view risks live results.
            # FileLockTimeout is a TimeoutError: a slow sibling writer must not
            # abort startup over an optional sweep.
            log.warning("could not re-read %s; skipping orphan result sweep", path)
            return
        known = set(self.tasks) | foreign_task_ids
        if isinstance(disk, dict):
            for row in disk.get("tasks") or []:
                if isinstance(row, dict) and isinstance(row.get("task_id"), str):
                    known.add(row["task_id"])
        # task ids are "task_<hex>" (_new_id); narrowing the glob avoids
        # touching unrelated .txt files dropped in results/.
        for orphan in results_dir.glob("task_*.txt"):
            task_id = orphan.stem
            if task_id in known:
                continue
            try:
                if time.time() - orphan.stat().st_mtime < ORPHAN_RESULT_MIN_AGE_SEC:
                    # Recent file: a sibling may have written the artifact
                    # before its task row reached disk (the write lock does
                    # not cover it), so keep it for the next boot's sweep.
                    continue
                orphan.unlink()
            except OSError:
                log.warning("could not remove orphan result %s", orphan)
            else:
                log.info("removed orphan result %s (no task row)", orphan.name)

    def _receipt_observations(self, task: Task) -> dict[str, Any]:
        # No out-of-workspace scan. An empty list cannot establish absence of writes.
        outside = "unknown"
        if task.files_changed_scope == "cwd_snapshot_and_reports":
            outside = "reported_only"
        elif (
            task.files_changed_scope == "cwd_snapshot_only" or task.files_changed_state == FilesChangedState.unavailable
        ):
            outside = "unavailable"
        fields: dict[str, Any] = {
            "requested_permission_mode": task.requested_permission_mode,
            "files_changed_state": task.files_changed_state.value,
            "files_changed_scope": task.files_changed_scope,
            "files_outside_cwd_state": outside,
        }
        if task.inbox_home != self._inbox_home or task.error == "bridge_restarted":
            fields["requested_permission_mode"] = None
            return fields
        if task.status == TaskStatus.completed and task.result_stored and task.benign_platform_noise:
            fields["benign_platform_noise"] = dict(task.benign_platform_noise)
        summary = task.codex_commands
        if summary and (summary.task_id, summary.session_id) == (task.task_id, task.session_id):
            fields["command_summary"] = summary.model_dump(mode="json")
        return fields

    def _codex_projection(self, task: Task, *, artifact: bool) -> dict[str, Any]:
        """The receipt records a locator. Live pages must still match the committed artifact."""
        if task.inbox_home != self._inbox_home or task.error == "bridge_restarted":
            return {}
        fields: dict[str, Any] = {}
        source = task.codex_final
        if (
            source
            and artifact
            and task.result_stored
            and task.status in (TaskStatus.failed, TaskStatus.cancelled)
            and (source.task_id, source.session_id) == (task.task_id, task.session_id)
        ):
            fields["final_answer"] = source.model_dump(mode="json")
        return fields

    def _result_file(self, task: Task) -> Path | None:
        if (
            task.result_stored is False
            or task.error == "bridge_restarted"
            or task.inbox_home not in (None, self._inbox_home)
        ):
            return None
        return result_path(task.task_id, self.home)

    @staticmethod
    def _result_digest(task: Task) -> dict[str, int | str | None]:
        return {"result_bytes": task.result_bytes, "result_sha256": task.result_sha256}

    def _receipt_payload(self, task: Task, session: Session | None) -> dict[str, Any]:
        res_file = self._result_file(task)
        artifact = res_file is not None and res_file.is_file()
        return {
            "task_id": task.task_id,
            "session_id": task.session_id,
            "native_session_id": session.native_session_id if session else None,
            "agent": task.agent,
            "cwd": task.cwd,
            "title": session.title if session else None,
            "status": task.status.value,
            "stop_reason": task.stop_reason,
            "metadata": dict(task.metadata),
            "readonly": task.readonly,
            "acked": task.acked,
            "acked_at": task.acked_at,
            "last_active_step": task.last_active_step,
            "last_tool": task.last_tool,
            "model": task.model,
            "effort": task.effort,
            "observed_model": task.observed_model,
            "observed_effort": task.observed_effort,
            "observed_permission_mode": task.observed_permission_mode,
            **self._receipt_observations(task),
            **({"agy_shell_sandbox": task.agy_shell_sandbox.model_dump(mode="json")} if task.agy_shell_sandbox else {}),
            "files_changed": list(task.files_changed),
            "files_changed_total": task.files_changed_total,
            "files_outside_cwd": list(task.files_outside_cwd),
            "files_outside_cwd_total": task.files_outside_cwd_total,
            "result_chars": task.result_chars,
            **self._result_digest(task),
            "result_preview": _tail(task.result_text),
            **self._codex_projection(task, artifact=artifact),
            "failure": task.failure.model_dump(mode="json") if task.failure else None,
            "result_file": str(res_file) if artifact else None,
            "usage": dict(task.usage),
            "warnings": list(task.warnings),
            "error": task.error,
            "created_at": task.created_at,
            "started_at": task.started_at,
            "finished_at": task.finished_at,
        }

    async def _finish_receipt(self, task: Task, session: Session) -> None:
        if not self._done[task.task_id].is_set():
            # Both the turn and cancellation can reach this point. A cancelled
            # caller must leave the one receipt writer running.
            await asyncio.shield(self._receipt_writer(task, session))

    def _receipt_writer(self, task: Task, session: Session) -> asyncio.Task[None]:
        writer = self._receipt_writes.get(task.task_id)
        if writer is None:
            writer = asyncio.create_task(self._persist_and_signal(task, session), name=f"receipt-{task.task_id}")
            self._receipt_writes[task.task_id] = writer
        return writer

    async def _persist_and_signal(self, task: Task, session: Session) -> None:
        try:
            payload = await self._persist_receipt(task, session)
            if payload is not None:
                self._staged_receipts.add(task.task_id)
            task.settled = True
            self.save()
            self._done[task.task_id].set()
            # Direct finalizers (including cancellation) must also wait for
            # the canonical receipt before returning to their caller.
            await self.flush_state()
        finally:
            self._receipt_writes.pop(task.task_id, None)

    async def _persist_receipt(self, task: Task, session: Session) -> dict[str, Any] | None:
        if task.status not in TERMINAL_STATUSES:
            return None
        # Only state.json can commit a terminal outcome. Receipt readers
        # and the ledger must not see success between staging and that commit.
        dest = receipt_path(task.task_id, self.home).with_suffix(".json.pending")
        try:
            payload = self._receipt_payload(task, session)
            await asyncio.to_thread(atomic_write_json, dest, payload)
        except (OSError, TypeError, ValueError):
            log.exception("could not persist receipt for task %s", task.task_id)
            return None
        return payload

    def _publish_receipt(self, row: dict) -> dict[str, Any] | None:
        """Finish the committed generation, including a restart after state replacement."""
        dest = receipt_path(row["task_id"], self.home)
        staged = dest.with_suffix(".json.pending")
        try:
            payload = read_json_strict(staged, None)
            if payload is None:
                return None
            if (
                not isinstance(payload, dict)
                or dest.exists()
                or any(payload.get(key) != row.get(key) for key in _RECEIPT_GENERATION_KEYS)
            ):
                # A different settlement won. Never export the losing draft.
                os.replace(staged, dest.with_suffix(f".uncommitted-{uuid.uuid4().hex}"))
                return None
            os.replace(staged, dest)
            return payload
        except (OSError, ValueError):
            log.exception("could not publish receipt for task %s", row["task_id"])
            return None

    def _enqueue_billing(self, payload: dict[str, Any]) -> None:
        # Receipt order is also turn order for a session. Only one ledger
        # writer consumes this queue, so cumulative usage sees each baseline.
        with self._billing_lock:
            self._billing_queue.append(payload)
            if self._billing_work is not None:
                return
            finished: Future[None] = Future()
            self._billing_work = finished
            # Keep ledger lock waits out of the executor used by receipts and
            # state. A daemon can finish while the host is alive, without
            # making interpreter shutdown join a blocked ledger write.
            try:
                threading.Thread(
                    target=self._drain_billing, args=(finished,), daemon=True, name="billing-ledger"
                ).start()
            except RuntimeError:
                self._billing_work = None
                self._billing_queue.pop()
                log.warning("could not start billing ledger writer for task %s", payload.get("task_id"), exc_info=True)

    def _drain_billing(self, finished: Future[None]) -> None:
        while True:
            with self._billing_lock:
                if not self._billing_queue:
                    self._billing_work = None
                    break
                payload = self._billing_queue.popleft()
            try:
                record_receipt_to_ledger(self.home, payload)
            except Exception:
                log.warning("billing ledger writer failed for task %s", payload.get("task_id"), exc_info=True)
        finished.set_result(None)

    def _drop_task(self, task_id: str) -> None:
        self._launched.discard(task_id)
        self._published.discard(task_id)
        self.tasks.pop(task_id, None)
        self._requests = {
            key: binding for key, binding in self._requests.items() if binding[1] != task_id
        }
        self._done.pop(task_id, None)
        try:
            result_path(task_id, self.home).unlink(missing_ok=True)
        except OSError:
            log.warning("could not remove pruned result for task %s", task_id)
        try:
            receipt_path(task_id, self.home).unlink(missing_ok=True)
        except OSError:
            log.warning("could not remove pruned receipt for task %s", task_id)

    def _expired_sessions(self, keep: set[str]) -> set[str]:
        now = time.time()
        candidates = [
            session
            for session in self.sessions.values()
            if session.session_id not in keep
            and session.proc_state in {ProcState.dead, ProcState.idle_unloaded}
            and not (session.agy_project_id and session.proc_state == ProcState.idle_unloaded)
            and session.session_id not in self._adapters
            and self._busy_task(session.session_id) is None
        ]
        candidates.sort(key=lambda item: _session_last_active_ts(item.last_active_at), reverse=True)
        return {
            session.session_id
            for index, session in enumerate(candidates)
            if index >= SESSION_KEEP_INACTIVE
            or now - _session_last_active_ts(session.last_active_at) > SESSION_RETAIN_SEC
        }

    def _expired_tasks(self, keep: set[str], drop_sessions: set[str], foreign_tasks: set[str]) -> set[str]:
        drop: set[str] = set()
        by_session: dict[str, list[Task]] = {}
        for task in self.tasks.values():
            if task.session_id in keep or task.task_id in foreign_tasks:
                continue
            if task.session_id in drop_sessions:
                drop.add(task.task_id)
            elif not self._task_pending(task):
                by_session.setdefault(task.session_id, []).append(task)
        for terminal in by_session.values():
            terminal.sort(key=lambda item: item.created_at)
            if len(terminal) > TASK_KEEP_PER_SESSION:
                drop.update(task.task_id for task in terminal[: len(terminal) - TASK_KEEP_PER_SESSION])
        terminal_ids = {task.task_id for terminal in by_session.values() for task in terminal}
        remaining = sorted(
            (task for task in self.tasks.values() if task.task_id in terminal_ids and task.task_id not in drop),
            key=lambda item: item.created_at,
        )
        if len(remaining) > TASK_KEEP_TOTAL:
            drop.update(task.task_id for task in remaining[: len(remaining) - TASK_KEEP_TOTAL])
        return drop

    def _prune(self) -> None:
        # Remember visible legacy retries before retention can hide an attempt.
        seen: set[str] = set()
        for task in self.tasks.values():
            sid = task.session_id
            session = self.sessions.get(sid)
            if session is not None and (session.agy_project_id or session.agy_first_task_id):
                if sid in seen:
                    session.agy_reused = True
                seen.add(sid)

        # There must be no older snapshot waiting to write back rows we remove.
        if self._pending_state is not None or (self._flush_task is not None and not self._flush_task.done()):
            return
        path = state_path(self.home)
        try:
            with file_lock(path.with_name(f"{path.name}.lock"), timeout_sec=0):
                disk = read_json_strict(path, {})
                if not isinstance(disk, dict):
                    raise ValueError("Bridge state is not a JSON object")
                disk_sessions = disk.get("sessions", [])
                disk_tasks = disk.get("tasks", [])
                disk_requests = disk.get("requests", [])
                if not all(isinstance(rows, list) for rows in (disk_sessions, disk_tasks, disk_requests)):
                    raise ValueError("Bridge history indexes are invalid")
                released = self._released_history_ids(disk_sessions)
                released.update(
                    session.session_id
                    for session in self.sessions.values()
                    if (session.agy_cleanup_id or "").startswith(BINDING_RELEASE_PREFIX)
                )
                foreign_tasks = set()
                foreign_sessions = {
                    row["session_id"]
                    for row in disk_tasks
                    if self._unfinished(row) and row["task_id"] not in self.tasks
                }
                for index, rows in (("session_id", disk_sessions), ("task_id", disk_tasks)):
                    for row in rows:
                        if not isinstance(row, dict):
                            continue
                        if index == "session_id" and row["session_id"] in released:
                            current = self.sessions.get(row["session_id"])
                            if current is not None:
                                current.proc_state = ProcState.dead
                                current.agy_cleanup_id = row["agy_cleanup_id"]
                        if self._foreign_live(row.get("owner_pid"), row.get("owner_create_time")):
                            foreign_sessions.add(row["session_id"])
                            if index == "task_id":
                                foreign_tasks.add(row["task_id"])

                # Retain only the outstanding deliveries, not all turns of
                # every session that ever had an inbox envelope.
                cutoff = time.time() - INBOX_RETAIN_SEC
                waiting = {
                    row["task_id"]
                    for row in disk_tasks
                    if row["task_id"] in self.tasks and self._delivery_open(row, cutoff)
                }
                waiting_sessions = {self.tasks[tid].session_id for tid in waiting}
                drop_sessions = self._expired_sessions(released | foreign_sessions | waiting_sessions)
                drop_tasks = self._expired_tasks(released, drop_sessions, foreign_tasks | waiting)
                affected = drop_sessions | {self.tasks[tid].session_id for tid in drop_tasks}
                saved = {row["session_id"]: row for row in disk_sessions if isinstance(row, dict)}
                codex = {
                    sid: session
                    for sid in affected
                    if (session := self.sessions.get(sid)) is not None
                    and session.native_session_id
                    and (
                        session.codex_home_evidence is not None
                        or saved.get(sid, {}).get("codex_home_evidence")
                        or (
                            self._keep_unattributed_codex
                            and (agent := self.config.agents.get(session.agent)) is not None
                            and agent.protocol == "codex"
                        )
                    )
                }
                if codex:
                    related: dict[str, list[Task]] = {sid: [] for sid in codex}
                    for task in self.tasks.values():
                        if task.session_id in related:
                            related[task.session_id].append(task)
                    retain = protect_before_prune(
                        self.home,
                        [(session, related[sid]) for sid, session in codex.items()],
                        saved,
                        guarding_legacy=self._keep_unattributed_codex,
                    )
                    if retain:
                        log.warning(
                            "Codex hot-protection evidence is incomplete for %d prunable session(s)", len(retain)
                        )
                        drop_sessions -= retain
                        drop_tasks = {tid for tid in drop_tasks if self.tasks[tid].session_id not in retain}
                if not (drop_sessions or drop_tasks):
                    return

                # Order retention and release under the same lock. Publish the
                # loss of the task/session indexes before removing attachments,
                # so a later release cannot confirm history we just removed.
                retained = {
                    **disk,
                    "sessions": [row for row in disk_sessions if row.get("session_id") not in drop_sessions],
                    "tasks": [row for row in disk_tasks if row.get("task_id") not in drop_tasks],
                    "requests": [row for row in disk_requests if row.get("task_id") not in drop_tasks],
                }
                if disk and retained != disk:
                    atomic_write_json(path, retained)

                for session_id in drop_sessions:
                    session = self.sessions.pop(session_id)
                    self._mxc_writes.pop(session_id, None)
                    forget_session(session_id, self.home)
                    self._cancel_idle(session_id)
                    log.info(
                        "pruned session %s (%s, last active %s)",
                        session_id,
                        session.proc_state.value,
                        session.last_active_at,
                    )
                for task_id in drop_tasks:
                    self._drop_task(task_id)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.warning("could not safely prune Bridge history: %s", exc)

    def _cancel_idle(self, session_id: str) -> None:
        idle = self._idle.pop(session_id, None)
        if idle:
            idle.cancel()

    def _schedule_idle(self, session_id: str) -> None:
        if self._stopping:
            return
        session = self.sessions.get(session_id)
        if session is None:
            return
        adapter = self._adapters.get(session_id)
        if adapter is not None and not adapter.resident:
            return
        try:
            cfg = self.config.get(session.agent)
        except KeyError:
            return
        if cfg.idle_unload_sec <= 0:
            return
        self._cancel_idle(session_id)

        async def _idle() -> None:
            await asyncio.sleep(cfg.idle_unload_sec)
            current = self.sessions.get(session_id)
            if current is None or self._busy_task(session_id):
                return
            adapter = self._adapters.get(session_id)
            if adapter is not None:
                try:
                    await adapter.shutdown(current)
                except Exception:
                    log.exception("idle unload failed for %s", session_id)
                else:
                    # Drop the dead adapter mapping: keeping it excludes the
                    # session from inactive pruning (the filter requires
                    # `not in _adapters`); revival rebuilds via _adapter_for.
                    self._adapters.pop(session_id, None)
            current.proc_state = ProcState.idle_unloaded
            self.save()

        self._idle[session_id] = asyncio.create_task(_idle(), name=f"idle-{session_id}")

    def _task_from_disk(self, task_id: str) -> Task | None:
        """Last-persisted row for a task this instance does not own.

        _merge_owned keeps sibling instances' rows in state.json, so a task
        unknown in memory can still answer read calls from its persisted
        state (F5). Lifecycle calls deliberately stay memory-only.
        """
        try:
            # State replacement is atomic. A read must not block behind a
            # writer which is still staging or saving a final generation.
            rows = read_json_strict(state_path(self.home), {}).get("tasks") or []
        except Exception:
            return None
        for raw in rows:
            if isinstance(raw, dict) and raw.get("task_id") == task_id:
                try:
                    return _decode_task(raw)
                except ValueError:
                    return None
        return None

    def _require_task(self, task_id: str, *, allow_disk: bool = False) -> Task:
        task = self.tasks.get(task_id)
        if task is None and allow_disk:
            task = self._task_from_disk(task_id)
        if task is None:
            raise KeyError(f"unknown task {task_id}")
        return task

    @staticmethod
    def _result_hint(task: Task, prefix: str) -> str:
        hint = prefix
        if task.stop_reason == "needs_verification":
            hint += " Worker outcome is uncertain. Verify external changes before deciding on any retry."
        if task.agent == "grok":
            hint += (
                " Grok system-prompt identity is not the selected model; "
                "use observed_model from this payload."
            )
        if task.agent == "kimi":
            hint += (
                " Kimi reports a failed turn as end_turn with empty text; "
                "an empty result is only clean if warnings is empty."
            )
        if task.agent == "opencode":
            hint += (
                " OpenCode observed_model/effort are the last values Bridge "
                "successfully set on the session after mapping, not a live sampler."
            )
        if task.agent == "claude":
            hint += (
                " Claude Code observed_model/effort are the last values Bridge "
                "successfully set on the session after mapping, not a live sampler."
            )
        if task.agent == "cursor":
            hint += (
                " Cursor observed_model is the requested ID after Cursor confirmed "
                "its mapped ACP options; observed_effort is Cursor's confirmed thought "
                "level. Neither is a live sampler."
            )
        if task.agent == "devin":
            hint += (
                " Devin observed_model is the last id Bridge set on the session; "
                "observed_effort is always null because the level is part of the model id."
            )
        if task.agent == "zcode":
            hint += (
                " ZCode observed_model is the slug Bridge matched to an advertised "
                "provider\\model option; observed_effort is the thought level it set."
            )
        if task.agent == "minimax":
            hint += (
                " MiniMax Code observed_model is the provider/model slug Bridge matched; "
                "observed_effort is the thinkingEffort it set. Neither is a live sampler."
            )
        if task.files_changed_truncated:
            hint += (
                f" files_changed lists the first {FILES_CHANGED_MAX} of "
                f"{task.files_changed_total} paths; run git status in cwd for the full set."
            )
        if task.stop_reason == "stalled":
            hint += (
                " The worker produced no output for stall_timeout_sec and Bridge cancelled the turn; "
                "read get_transcript for its last activity, then either dispatch a narrower "
                f"task on the same session_id or raise [agents.{task.agent}] stall_timeout_sec "
                "if that step was legitimately long."
            )
        if task.stop_reason == "timed_out":
            hint += (
                " The turn hit turn_timeout_sec and Bridge cancelled it; "
                f"raise [agents.{task.agent}] turn_timeout_sec if turns legitimately "
                "need more wall-clock time."
            )
        return hint

    def _task_snapshot(self, task: Task, include_result: bool = False) -> dict:
        task = self._public_task(task)
        events = read_events_tail(task.session_id, self.home)
        payload: dict[str, Any] = {
            "task_id": task.task_id,
            "session_id": task.session_id,
            "agent": task.agent,
            "status": task.status.value,
            "stop_reason": task.stop_reason,
            "metadata": dict(task.metadata),
            "readonly": task.readonly,
            "acked": task.acked,
            "acked_at": task.acked_at,
            "last_active_step": task.last_active_step,
            "last_tool": task.last_tool,
            "error": task.error,
            "failure": task.failure.model_dump(mode="json") if task.failure else None,
            "warnings": task.warnings,
            "files_changed": task.files_changed,
            "files_changed_total": task.files_changed_total,
            "files_changed_truncated": task.files_changed_truncated,
            **self._receipt_observations(task),
            "files_outside_cwd": task.files_outside_cwd,
            "files_outside_cwd_total": task.files_outside_cwd_total,
            "model": task.model,
            "effort": task.effort,
            "observed_model": task.observed_model,
            "observed_effort": task.observed_effort,
            "observed_permission_mode": task.observed_permission_mode,
            "created_at": task.created_at,
            "started_at": task.started_at,
            "finished_at": task.finished_at,
            "recent_activity": recent_activity(events)
            if task.status in TERMINAL_STATUSES
            else [e.get("type", "event") for e in events[-5:]],
        }
        if task.agy_shell_sandbox:
            payload["agy_shell_sandbox"] = task.agy_shell_sandbox.model_dump(mode="json")
        if task.task_id not in self.tasks:
            # Read via the disk fallback: values are the other instance's
            # last-persisted state, not live data.
            payload["from_state"] = True
        if task.started_at:
            start = datetime.fromisoformat(task.started_at)
            end = datetime.fromisoformat(task.finished_at) if task.finished_at else datetime.fromisoformat(iso())
            payload["elapsed_sec"] = max(0, int((end - start).total_seconds()))
        else:
            payload["elapsed_sec"] = 0
        if include_result and task.status in TERMINAL_STATUSES:
            preview = _tail(task.result_text)
            total_chars = task.result_chars or len(task.result_text)
            payload["result_text"] = preview
            payload["result_total_chars"] = total_chars
            payload["result_truncated"] = total_chars > len(preview)
            payload["usage"] = task.usage
            payload["hint"] = self._result_hint(
                task,
                "Use get_result for the complete final result and get_transcript "
                "for the detailed turn log.",
            )
        payload["silent_for_sec"] = (
            int(worker_silence_sec(task.session_id, self.home) or 0)
            if task.status == TaskStatus.running and task.task_id in self.tasks
            else None
        )
        cfg = self.config.agents.get(task.agent)
        payload["stall_timeout_sec"] = cfg.stall_timeout_sec if cfg is not None else None
        return payload

    async def _persisted(self, task: Task) -> bool | None:
        """A provisional outcome must never cause an opportunistic closing save."""
        if task.status not in TERMINAL_STATUSES:
            return None
        if not task.settled:
            return False
        if task.task_id not in self.tasks:
            return True
        return await self.flush_state()

    async def _with_persisted(self, task: Task, payload: dict) -> dict:
        persisted = await self._persisted(task)
        if persisted is not None:
            payload["persisted"] = persisted
        return payload

    async def dispatch_ticket(
        self,
        agent: str,
        message: str,
        cwd: str,
        *,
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
        readonly: bool = False,
    ) -> dict:
        if timeout_sec <= 0:
            raise ValueError("timeout_sec must be positive")
        if not 1 <= max_chars <= RESULT_PAGE_MAX_CHARS:
            raise ValueError(f"max_chars must be between 1 and {RESULT_PAGE_MAX_CHARS}")
        dispatched = await self.dispatch_task(
            agent=agent,
            message=message,
            cwd=cwd,
            session_id=session_id,
            model=model,
            effort=effort,
            title=title or ticket_id,
            user_requested=user_requested,
            request_id=request_id,
            metadata=metadata,
            readonly=readonly,
        )
        waited = await self.wait_task(dispatched["task_id"], timeout_sec=timeout_sec)
        session = self.sessions.get(dispatched["session_id"])
        native_session_id = session.native_session_id if session is not None else None
        extra: dict[str, Any] = {
            "ticket_id": ticket_id,
            "reused": dispatched.get("reused", False),
            "native_session_id": native_session_id,
        }
        if "request_id" in dispatched:
            extra["request_id"] = dispatched["request_id"]
        if not waited["timed_out"]:
            result = await self.get_result(dispatched["task_id"], cursor=0, max_chars=max_chars)
            rcpt = receipt_path(dispatched["task_id"], self.home)
            return {
                **result,
                **extra,
                "timed_out": False,
                "receipt_path": str(rcpt) if rcpt.is_file() else None,
            }
        return {
            **waited,
            **extra,
            "receipt_path": None,
            "hint": "Ticket is still running; call wait_task and then get_result with task_id to collect the receipt.",
        }

    async def wait_task(self, task_id: str, timeout_sec: float = DEFAULT_WAIT_SEC) -> dict:
        task = self._require_task(task_id, allow_disk=True)
        local = task_id in self.tasks
        if not local and (task.inbox_home != self._inbox_home or task.agent not in self._active_agents()):
            raise KeyError(f"unknown task {task_id}")
        deadline = time.monotonic() + timeout_sec
        try:
            async with asyncio.timeout(timeout_sec):
                if local:
                    if self._task_pending(task):
                        await self._done.setdefault(task_id, asyncio.Event()).wait()
                else:
                    # Current-home peers can observe a turn. They never acquire
                    # cancellation, process or session ownership by waiting.
                    while self._task_pending(task):
                        changed = self._any_done_event
                        await self._read_inbox(task.agent, deadline=deadline)
                        task = self._require_task(task_id, allow_disk=True)
                        if not self._task_pending(task):
                            break
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(changed.wait(), min(1.0, max(0, deadline - time.monotonic())))
                persisted = await self._persisted(task)
                if not self._task_pending(task):
                    await self._refresh_ack(task)
                    return {
                        "timed_out": False,
                        "persisted": persisted is True,
                        **self._task_snapshot(task, include_result=True),
                    }
        except TimeoutError:
            pass
        return {"timed_out": True, "persisted": False, **self._task_snapshot(self._working_view(task))}

    async def _refresh_ack(self, task: Task) -> None:
        """Refresh the only mutable inbox fields after another owner has signed."""
        if task.settled and not task.acked:
            durable = await asyncio.to_thread(self._task_from_disk, task.task_id)
            if durable and durable.acked:
                task.acked, task.acked_at = True, durable.acked_at

    async def _read_task_view(self, task_id: str) -> Task:
        task = self._require_task(task_id, allow_disk=True)
        if task_id in self.tasks or task.inbox_home != self._inbox_home or task.agent not in self._active_agents():
            return self._public_task(task)
        # A status or result reader can be the first surviving collector.
        # Reuse the locked inbox transition, including draft promotion.
        if self._task_pending(task):
            recover = owner_exit_confirmed(task.owner_pid, task.owner_create_time)
        else:
            recover = receipt_path(task_id, self.home).with_suffix(".json.pending").is_file()
        if recover:
            await self._read_inbox(task.agent)
            task = self._require_task(task_id, allow_disk=True)
        return self._public_task(task)

    async def check_task(self, task_id: str) -> dict:
        task = await self._read_task_view(task_id)
        if task.status not in TERMINAL_STATUSES:
            return {"persisted": False, **self._task_snapshot(task)}
        await self._refresh_ack(task)
        return await self._with_persisted(task, self._task_snapshot(task))

    async def get_result(
        self,
        task_id: str,
        cursor: int = 0,
        max_chars: int = RESULT_PAGE_MAX_CHARS,
    ) -> dict:
        if cursor < 0:
            raise ValueError("cursor must be non-negative")
        if not 1 <= max_chars <= RESULT_PAGE_MAX_CHARS:
            raise ValueError(f"max_chars must be between 1 and {RESULT_PAGE_MAX_CHARS}")
        task = await self._read_task_view(task_id)
        if task.status not in TERMINAL_STATUSES:
            return {
                **self._task_snapshot(task),
                "persisted": False,
                "result_text": "",
                "result_offset": cursor,
                "result_total_chars": 0,
                "next_cursor": None,
                "has_more": False,
                "result_truncated": False,
                "result_complete": False,
                "result_source": "pending",
                "usage": {},
                "hint": "Settlement pending. Continue with wait_task and get_result before treating output as final.",
            }
        await self._refresh_ack(task)
        text, integrity = self._read_result_artifact(task)
        artifact = integrity in ("verified", "legacy_unverified")
        if not artifact and cursor and task.result_sha256 is not None:
            # A cursor from an earlier verified page cannot address a fallback
            # tail after the file disappears or changes.
            text = ""
        elif cursor > len(text):
            raise ValueError(f"cursor exceeds result length ({len(text)})")
        end = min(len(text), cursor + max_chars)
        has_more = end < len(text)
        payload = self._task_snapshot(task)
        payload.update(self._codex_projection(task, artifact=artifact))
        payload.update(
            {
                "result_text": text[cursor:end],
                "result_offset": cursor,
                "result_total_chars": len(text) if artifact else (task.result_chars or len(text)),
                "next_cursor": end if has_more else None,
                "has_more": has_more,
                "result_truncated": has_more,
                "result_complete": integrity == "verified",
                "result_source": "artifact" if artifact else "legacy_state",
                "result_integrity": integrity,
                **self._result_digest(task),
                "usage": task.usage,
                "hint": self._result_hint(
                    task,
                    "Continue with next_cursor while has_more is true. "
                    "Use get_transcript for the detailed turn log.",
                ),
            }
        )
        payload = await self._with_persisted(task, payload)
        if retry := self._retry_evidence(task, payload):
            payload["retry_evidence"] = retry
        return payload

    def _retry_evidence(self, task: Task, result: dict) -> dict[str, Any] | None:
        # This snapshot only attests to Bridge's local, settled turn. It grants
        # no reservation, retry authority, provider status or write guarantee.
        session = self.sessions.get(task.session_id)
        if (
            task.codex_empty_failure_exit is None
            or task.status != TaskStatus.failed
            or not task.settled
            or task.inbox_home != self._inbox_home
            or not result["persisted"]
            or result["result_integrity"] != "verified"
            or result["result_bytes"] != 0
            or task.files_changed_total
            or task.files_outside_cwd_total
            or task.files_changed
            or task.files_outside_cwd
            or not task.requested_permission_mode
            or session is None
            or (session.agent, session.cwd, session.model, session.effort)
            != (task.agent, task.cwd, task.model, task.effort)
            or not session.native_session_id
            or session._latest_local_task != task.task_id
            or session.proc_state != ProcState.idle_unloaded
            or not self.dispatch_enabled
            or self._stopping
            or (self._mxc_root is not None and self._mxc_writes.get(task.session_id) != (not task.readonly))
        ):
            return None
        route = {
            "task_id": task.task_id,
            "session_id": task.session_id,
            "native_session_id": session.native_session_id,
            "cwd": task.cwd,
            "agent": task.agent,
            "requested_permission_mode": task.requested_permission_mode,
            "readonly": task.readonly,
            "model": task.model,
            "effort": task.effort,
        }
        # A missing field is not an explicit null, and JSON bools and floats
        # must not stand in for integers that compare equal in Python.
        expected = {
            **{key: result[key] for key in _RECEIPT_GENERATION_KEYS},
            **route,
            "observed_model": task.observed_model,
            "observed_effort": task.observed_effort,
            "observed_permission_mode": task.observed_permission_mode,
            "files_changed_total": task.files_changed_total,
            "files_outside_cwd_total": task.files_outside_cwd_total,
            "files_changed": task.files_changed,
            "files_outside_cwd": task.files_outside_cwd,
            "result_file": str(result_path(task.task_id, self.home)),
        }
        try:
            formal_text = receipt_path(task.task_id, self.home).read_text(encoding="utf-8")
            receipt = json.loads(formal_text, object_pairs_hook=_unique_receipt_fields)
        except (OSError, ValueError, RecursionError):
            return None
        if not isinstance(receipt, dict) or any(
            key not in receipt or type(receipt[key]) is not type(value) or receipt[key] != value
            for key, value in expected.items()
        ):
            return None
        return {
            **route,
            "source": "codex_exec_empty_terminal_failure",
            "original_request_id": next((rid for rid, (_, tid) in self._requests.items() if tid == task.task_id), None),
            "worker_exit_code": task.codex_empty_failure_exit,
        }

    def _read_result_artifact(self, task: Task) -> tuple[str, str]:
        """Verify the original bytes before decoding or serving any page."""
        path = self._result_file(task)
        if path is None:
            return task.result_text, "unavailable"
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return task.result_text, "missing"
        except OSError as exc:
            log.warning("could not read full result for task %s: %s", task.task_id, exc)
            return task.result_text, "unavailable"
        bound = task.result_bytes is not None or task.result_sha256 is not None
        if bound and (len(raw) != task.result_bytes or hashlib.sha256(raw).hexdigest() != task.result_sha256):
            return task.result_text, "mismatch"
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return task.result_text, "mismatch"
        # New writers preserve original newline bytes. Legacy writers used
        # text mode; retain the old logical text for their pagination/locator.
        if not bound:
            text = text.replace("\r\n", "\n").replace("\r", "\n")
        if task.codex_final and not task.codex_final.matches(text, verified_sha256=task.result_sha256):
            return task.result_text, "mismatch"
        return text, "verified" if bound or task.codex_final else "legacy_unverified"

    def get_transcript(self, session_id: str, offset: int = 0, limit: int = 50, kinds: list[str] | None = None) -> dict:
        if session_id not in self.sessions and not transcript_path(session_id, self.home).is_file():
            raise KeyError(f"unknown session {session_id}")
        events = read_events(session_id, self.home)
        return page_events(events, offset=offset, limit=limit, kinds=kinds)

    def _mark_task_cancelled(self, task: Task, session: Session) -> None:
        if task.status in TERMINAL_STATUSES:
            return
        task.status = TaskStatus.cancelled
        task.stop_reason = "cancelled"
        task.finished_at = iso()
        task.files_changed_state = FilesChangedState.unavailable
        if task.started_at is None:
            self._cancel_requested.discard(task.task_id)
            if session.proc_state == ProcState.spawning:
                session.proc_state = ProcState.idle_unloaded

    async def cancel_task(self, task_id: str) -> dict:
        if not self.dispatch_enabled:
            raise RuntimeError(NESTED_CANCEL_ERROR)
        task = self._require_task(task_id)
        if task.status in TERMINAL_STATUSES:
            return await self.check_task(task_id)
        self._cancel_requested.add(task_id)
        session = self.sessions[task.session_id]
        adapter = self._adapters.get(session.session_id)
        if adapter is not None:
            await adapter.cancel(session)
        bg = self._bg.get(task_id)
        if bg is not None:
            if task_id not in self._receipt_writes:
                bg.cancel()
            await asyncio.wait({bg}, timeout=15)
        if not self._done[task_id].is_set() and task_id not in self._receipt_writes:
            # A registered dispatch can still be flushing its queued state.
            # Closing it here prevents that dispatch from starting later.
            self._mark_task_cancelled(task, session)
            self._bg.pop(task_id, None)
        await self._finish_receipt(task, session)
        return await self.check_task(task_id)

    def list_sessions(self, active_only: bool = False) -> list[dict]:
        # A separate dashboard process can close unloaded sessions between turns.
        if not active_only and any(
            s.agy_project_id and s.proc_state == ProcState.idle_unloaded for s in self.sessions.values()
        ):
            try:
                disk = read_json_strict(state_path(self.home), {})
                for raw in disk.get("sessions", []) if isinstance(disk, dict) else []:
                    if isinstance(raw, dict) and raw.get("agy_cleanup_id"):
                        current = self.sessions.get(raw["session_id"])
                        if current and current.proc_state == ProcState.idle_unloaded:
                            current.proc_state = ProcState.dead
                            current.agy_cleanup_id = raw["agy_cleanup_id"]
            except (OSError, ValueError, KeyError, TypeError):
                log.warning("could not refresh AGY cleanup status for session list")
        rows = []
        for session in self.sessions.values():
            if active_only and session.proc_state in {ProcState.dead, ProcState.idle_unloaded}:
                continue
            rows.append(
                {
                    "session_id": session.session_id,
                    "agent": session.agent,
                    "cwd": session.cwd,
                    "native_session_id": session.native_session_id,
                    "proc_state": session.proc_state.value,
                    "turns": session.turns,
                    "title": session.title,
                    "model": session.model,
                    "effort": session.effort,
                    "last_active_at": session.last_active_at,
                }
            )
        return rows

    async def session_scope(self) -> dict:
        return {
            "scope": "current_instance",
            "other_live_instances": await self._sibling_count(refresh=True),
        }

    def _delivery_open(self, raw: dict, cutoff: float) -> bool:
        """Use the same delivery horizon for history retention and the inbox."""
        if self._unfinished(raw) or raw.get("acked", True):
            return False
        if raw.get("inbox_home") not in (None, self._inbox_home):
            return False
        interrupted = raw.get("stop_reason") == "needs_verification"
        if raw["task_id"] not in self._launched and not raw.get("metadata") and not interrupted:
            return False
        # An old in-flight turn was only made deliverable when recovery ran.
        since = raw.get("finished_at") if interrupted else raw.get("created_at")
        return _session_last_active_ts(since or raw.get("created_at", "")) >= cutoff

    async def _read_inbox(self, filter_agent: str | None = None, *, deadline: float | None = None) -> list[Task]:
        rows, recovered = await asyncio.to_thread(self._inbox_rows, filter_agent, deadline=deadline)
        if recovered:
            self._published.update(recovered)
            self._any_done_event.set()
            self._any_done_event = asyncio.Event()
        return rows

    def _inbox_rows(
        self, filter_agent: str | None = None, *, deadline: float | None = None
    ) -> tuple[list[Task], set[str]]:
        # Read the atomically replaced index, not an old owner's cached ack.
        path = state_path(self.home)
        disk = _read_inbox_state(path, deadline)
        enabled = self._active_agents()
        # Keep ordinary reads lock-free. A snapshot is only a hint: the
        # writer may settle, the PID may change or a sibling may win the lock.
        pending = self._pending_receipt_ids()
        candidates = {
            raw["task_id"]
            for raw in disk.get("tasks", [])
            if raw["agent"] in enabled
            and (filter_agent is None or raw["agent"] == filter_agent)
            and (self._interrupted(raw, startup=False) or (raw["task_id"] in pending and not self._unfinished(raw)))
        }
        recovered: set[str] = set()
        if candidates:
            timeout = STATE_LOCK_TIMEOUT_SEC
            if deadline is not None:
                timeout = min(timeout, max(0.0, deadline - time.monotonic()))
            with file_lock(path.with_name(f"{path.name}.lock"), timeout_sec=timeout):
                disk = _read_inbox_state(path, deadline, locked=True)
                if self._slot_rotation or "agy_slot_epoch" in disk or "agy_binding_release_epochs" in disk:
                    validate_slot_state(disk)
                recovered = self._recover_locked(disk, startup=False, candidates=candidates)
        rows = []
        cutoff = time.time() - INBOX_RETAIN_SEC
        for raw in disk.get("tasks", []):
            if raw.get("inbox_home") not in (None, self._inbox_home):
                continue
            if raw["agent"] not in enabled or (filter_agent is not None and raw["agent"] != filter_agent):
                continue
            if not self._unfinished(raw) and not self._delivery_open(raw, cutoff):
                continue
            task = _decode_task(raw)
            rows.append(self._working_view(task) if self._unfinished(raw) else task)
        return rows, recovered

    @staticmethod
    def _inbox_item(task: Task) -> dict:
        now = time.time()
        start = _session_last_active_ts(task.started_at or task.created_at)
        end = _session_last_active_ts(task.finished_at) if task.finished_at else now
        return {
            "task_id": task.task_id,
            "session_id": task.session_id,
            "agent": task.agent,
            "status": task.status.value,
            "metadata": dict(task.metadata),
            "acked": task.acked,
            "elapsed_sec": max(0, int(end - start)),
            "silent_for_sec": None,
        }

    async def list_active_tasks(self, include_unacked: bool = True) -> dict:
        rows = await self._read_inbox()
        items = []
        for task in rows:
            if task.status in TERMINAL_STATUSES and not include_unacked:
                continue
            item = self._inbox_item(task)
            if task.status == TaskStatus.running and task.task_id in self.tasks:
                item["silent_for_sec"] = int(worker_silence_sec(task.session_id, self.home) or 0)
            items.append(item)
        return {"tasks": items}

    async def wait_next_event(
        self,
        timeout_sec: float = 45.0,
        filter_agent: str | None = None,
        exclude_task_ids: list[str] | None = None,
    ) -> dict:
        if not 1.0 <= timeout_sec <= 300.0:
            raise ValueError("timeout_sec must be between 1 and 300")
        if exclude_task_ids is None:
            excluded: frozenset[str] = frozenset()
        elif isinstance(exclude_task_ids, str):
            raise TypeError("exclude_task_ids must be a list of task IDs")
        else:
            excluded = frozenset(exclude_task_ids)
        deadline = time.monotonic() + timeout_sec
        while True:
            # Capture the generation before yielding. A completion during the
            # disk read sets this event even if another waiter already woke up.
            changed = self._any_done_event
            self.touch_activity()
            rows = await self._read_inbox(filter_agent, deadline=deadline)
            ready = [t for t in rows if t.status in TERMINAL_STATUSES]
            active = len(rows) - len(ready)
            candidates = [t for t in ready if t.task_id not in excluded]
            if candidates:
                task = min(
                    candidates,
                    key=lambda t: (_session_last_active_ts(t.finished_at or t.created_at), t.task_id),
                )
                return {
                    "event": "task_done",
                    **self._inbox_item(task),
                    "stop_reason": task.stop_reason,
                    "error": task.error,
                    "result_preview": task.result_text[-512:],
                    "warnings": task.warnings[-3:],
                    "failure": task.failure.model_dump(mode="json") if task.failure else None,
                    "last_active_step": task.last_active_step,
                    "last_tool": task.last_tool,
                    "files_changed_total": task.files_changed_total,
                    "unacked_remaining": len(candidates) - 1,
                    "active_count": active,
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"event": "timeout", "active_count": active, "unacked_remaining": 0}
            # In-process signals are immediate. Sibling processes share only
            # the state file and cannot set this Registry's asyncio.Event.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(changed.wait(), min(remaining, 1.0))

    def _ack_on_disk(self, task_id: str) -> tuple[Task, bool, bool]:
        path = state_path(self.home)
        with file_lock(path.with_name(f"{path.name}.lock"), timeout_sec=STATE_LOCK_TIMEOUT_SEC):
            disk = read_json_strict(path, {})
            for row in disk.get("tasks", []):
                if row.get("inbox_home") not in (None, self._inbox_home):
                    continue
                if row["task_id"] != task_id or row["agent"] not in self._active_agents():
                    continue
                task = _decode_task(row)
                if task.status not in TERMINAL_STATUSES or not task.settled:
                    raise ValueError("task has not settled")
                if task.acked:
                    return task, True, False
                # The disk owner or a guarded follow-up may have changed
                # while an old local adapter was still around.
                session = next((s for s in disk.get("sessions", []) if s["session_id"] == task.session_id), None)
                may_close = (
                    session is not None
                    and self._is_mine(session.get("owner_pid"), session.get("owner_create_time"))
                    and not any(
                        t.get("session_id") == task.session_id
                        and (t.get("status") not in TERMINAL_STATUSES or not t.get("settled", True))
                        for t in disk["tasks"]
                    )
                )
                if self._slot_rotation or "agy_slot_epoch" in disk or "agy_binding_release_epochs" in disk:
                    validate_slot_state(disk)
                task.acked = True
                task.acked_at = iso()
                row.update(acked=True, acked_at=task.acked_at)
                atomic_write_json(path, disk)
                return task, False, may_close
        raise KeyError(f"unknown task {task_id}")

    async def ack_task(self, task_id: str, end_session: bool = False) -> dict:
        if not self.dispatch_enabled:
            raise RuntimeError(NESTED_END_SESSION_ERROR)
        async with self._lock:
            current = self.tasks.get(task_id)
            if current is None:
                observed = await asyncio.to_thread(self._task_from_disk, task_id)
                if observed is not None and self._task_pending(observed):
                    raise ValueError("task has not settled")
            elif current.status in TERMINAL_STATUSES and self._task_pending(current):
                raise RuntimeError("cannot acknowledge before durable settlement")
            if current is not None and current.settled and not await self.flush_state():
                raise RuntimeError("cannot acknowledge before durable settlement")
            task, already, may_close = await asyncio.to_thread(self._ack_on_disk, task_id)
            local = self.tasks.get(task_id)
            if local is not None:
                local.acked, local.acked_at = True, task.acked_at
            ended = False
            sid = task.session_id
            # Dispatch holds this lock too. Close only an idle local adapter,
            # never a sibling's connection or an already admitted follow-up.
            if (
                end_session
                and may_close
                and local is not None
                and sid in self.sessions
                and self._busy_task(sid) is None
            ):
                await self._close_session(self.sessions[sid])
                ended = await self.flush_state()
            return {
                "task_id": task_id,
                "already_acked": already,
                "acked_at": task.acked_at,
                "ok": True,
                "session_ended": ended,
            }

    async def end_session(self, session_id: str) -> dict:
        if not self.dispatch_enabled:
            raise RuntimeError(NESTED_END_SESSION_ERROR)
        session = self.sessions.get(session_id)
        if session is None:
            raise KeyError(f"unknown session {session_id}")
        busy = self._busy_task(session_id)
        if busy is not None:
            await self.cancel_task(busy.task_id)
        return await self._close_session(session)

    async def _close_session(self, session: Session) -> dict:
        session_id = session.session_id
        self._mxc_writes.pop(session_id, None)
        adapter = self._adapters.pop(session_id, None)
        if adapter is not None:
            await adapter.shutdown(session)
        self._cancel_idle(session_id)
        forget_worker_activity(session_id, self.home)
        session.proc_state = ProcState.dead
        session.pid = None
        self.save()
        return {"session_id": session_id, "proc_state": session.proc_state.value}
