from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, PrivateAttr, field_validator

from agent_bridge.diagnostics import PlatformNoise


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime | None = None) -> str:
    return (dt or utcnow()).isoformat()


class TaskStatus(StrEnum):
    queued = "queued"
    running = "running"
    completed = "completed"
    failed = "failed"
    cancelled = "cancelled"


class FilesChangedState(StrEnum):
    pending = "pending"
    collected = "collected"
    unavailable = "unavailable"


class ProcState(StrEnum):
    spawning = "spawning"
    ready = "ready"
    busy = "busy"
    idle_unloaded = "idle_unloaded"
    dead = "dead"


TERMINAL_STATUSES = {TaskStatus.completed, TaskStatus.failed, TaskStatus.cancelled}
DEFAULT_WAIT_SEC = 180.0
EFFORTS = ("off", "low", "medium", "high", "max")
AGY_EFFORTS = ("off", "low", "medium", "high", "xhigh", "max")


def normalize_effort(
    raw: str | None,
    *,
    agent: str | None = None,
    allow_xhigh: bool = False,
) -> str | None:
    if raw is None:
        return None
    value = raw.strip().lower()
    aliases = {"l": "low", "m": "medium", "med": "medium", "h": "high"}
    value = aliases.get(value, value)
    allowed = AGY_EFFORTS if allow_xhigh else EFFORTS
    if value not in allowed:
        if value == "xhigh" and not allow_xhigh:
            target = f" for agent {agent!r}" if agent else ""
            raise ValueError(
                f"effort='xhigh' is only supported for antigravity (agy) and codex{target}; "
                f"effort must be one of off, low, medium, high, max (got {raw!r})"
            )
        options = ", ".join(allowed)
        raise ValueError(f"effort must be one of {options} (got {raw!r})")
    return value


def agy_effort(effort: str | None) -> str | None:
    if effort in {None, "low", "medium", "high", "xhigh", "max"}:
        return effort
    if effort == "off":
        return "low"
    return None


def dsh_effort(effort: str | None) -> str | None:
    if effort in {None, "off", "low", "high", "max"}:
        return effort
    if effort == "medium":
        return "high"
    return None


def grok_effort(effort: str | None) -> str | None:
    """Map Bridge effort onto Grok `_meta.reasoningEffort` wire values.

    Grok Build (`ReasoningEffort::from_str`) accepts
    ``none|minimal|low|medium|high|xhigh|max``. Bridge ``off`` is Grok
    ``none``. Bridge ``max`` maps to ``xhigh``: that is the top tier the
    grok-4.6 catalog actually advertises, whereas ``max`` is not listed for
    any current model and gets clamped by the worker.
    """
    if effort in {None, "low", "medium", "high"}:
        return effort
    if effort == "max":
        return "xhigh"
    if effort == "off":
        return "none"
    return None


class CodexHomeEvidence(BaseModel):
    state: Literal["registered", "untracked", "unverified", "conflict"]
    home_sha256: str | None = None
    first_seen_at: str
    last_seen_at: str
    last_task_id: str
    origin_mode: Literal["ordinary", "mxc_write", "readonly"]
    ignore_user_config: bool = False


class Session(BaseModel):
    # Continuation evidence is process-local and expires on the next admission.
    _latest_local_task: str | None = PrivateAttr(default=None)
    session_id: str
    agent: str
    cwd: str
    native_session_id: str | None = None
    proc_state: ProcState = ProcState.idle_unloaded
    model: str | None = None
    effort: str | None = None
    title: str | None = None
    turns: int = 0
    created_at: str = Field(default_factory=iso)
    last_active_at: str = Field(default_factory=iso)
    pid: int | None = None
    pid_create_time: float | None = None
    image_name: str | None = None
    owner_pid: int | None = None
    owner_create_time: float | None = None
    agy_slot: str | None = None
    agy_project_id: str | None = None
    agy_cleanup_id: str | None = None
    agy_first_task_id: str | None = None
    agy_reused: bool = False
    agy_native_identity_conflict: bool = False
    # Deny ordinary resume for the lifetime of this session. This is
    # not a grant: MXC admission still needs the launcher's live binding.
    mxc_write_origin: bool = False
    # Only the private state writer includes this in its snapshot.
    codex_home_evidence: CodexHomeEvidence | None = Field(default=None, exclude=True)

    @field_validator("codex_home_evidence", mode="before")
    @classmethod
    def _optional_storage_evidence(cls, value: Any) -> CodexHomeEvidence | None:
        if value is None:
            return None
        try:
            return CodexHomeEvidence.model_validate(value)
        except ValueError:
            # Malformed optional evidence cannot prevent opening the already
            # persisted session. The original state row blocks unsafe pruning.
            return None


class TaskFailure(BaseModel):
    operation: str
    kind: str
    prompt_may_have_been_sent: bool
    exit_code: int | None = None
    stderr_summary: str | None = None
    retry_after_sec: int | None = None


class AgyShellSandboxStatus(BaseModel):
    """Bridge's Shell request and CLI observations, without a claim of OS isolation."""

    state: Literal["off", "requested", "configuration_conflict", "unknown"]
    actual: Literal["unknown", "reported_unavailable"] | None = None
    requested_tool_permission: Literal["proceed-in-sandbox"] | None = None
    notices: list[str] = Field(default_factory=list)
    detail: str | None = None


class FrozenMetadata(dict[str, str]):
    """A JSON-serializable envelope, detached from the caller at admission."""

    def _frozen(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("task metadata is immutable")

    __setitem__ = __delitem__ = clear = pop = popitem = setdefault = update = __ior__ = _frozen


class CodexCommandIssue(BaseModel):
    """Allowlisted observations only. The worker does not identify the deciding authority."""

    event_index: int
    kind: Literal["reported_denial", "nonzero_exit", "inconsistent", "unknown"]
    exit_code: int | None


class CodexCommandSummary(BaseModel):
    task_id: str
    session_id: str
    total: int
    failed: int
    pending: int
    last_exit: int | None
    first_failure: CodexCommandIssue | None
    first_identified: CodexCommandIssue | None
    incomplete: bool
    output_truncated: bool
    authority: Literal["unknown"] = "unknown"
    # Legacy summaries and incomplete streams cannot establish exact counts.
    nonzero_exit: int | None = None
    reported_denial: int | None = None
    first_denial_event: int | None = None
    # No command frame currently distinguishes a pre-launch fault from an
    # execution error. Neither the sentinel exit nor a denial proves one.
    pre_launch_error: Literal["unknown"] | None = None


class CodexFinalAnswer(BaseModel):
    """Half-open character range in the existing aggregate, never a second body."""

    task_id: str
    session_id: str
    item_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    event_index: int = Field(ge=1)
    result_offset: int = Field(ge=0)
    chars: int = Field(gt=0)
    result_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    phase: Literal["final_answer"] = "final_answer"
    event_type: Literal["item.completed"] = "item.completed"
    item_complete: Literal[True] = True

    @staticmethod
    def digest(text: str, start: int = 0, end: int | None = None) -> str:
        """Bound temporary UTF-8 allocations even when the answer spans many pages."""
        h = hashlib.sha256()
        stop = len(text) if end is None else end
        for pos in range(start, stop, 65536):
            h.update(text[pos : min(pos + 65536, stop)].encode("utf-8"))
        return h.hexdigest()

    def matches(self, text: str, *, verified_sha256: str | None = None) -> bool:
        end = self.result_offset + self.chars
        return (
            end <= len(text)
            and (verified_sha256 or self.digest(text)) == self.result_sha256
            and self.digest(text, self.result_offset, end) == self.sha256
        )


class Task(BaseModel):
    metadata: dict[str, str] = Field(default_factory=FrozenMetadata, frozen=True)
    acked: bool = False
    acked_at: str | None = None
    settled: bool = True
    readonly: bool = False
    last_active_step: str | None = None
    last_tool: str | None = None
    inbox_home: str | None = None
    _progress: Callable[[], None] | None = PrivateAttr(default=None)

    @field_validator("metadata")
    @classmethod
    def freeze_metadata(cls, value: dict[str, str]) -> dict[str, str]:
        if any(not isinstance(k, str) or not isinstance(v, str) for k, v in value.items()):
            raise ValueError("metadata keys and values must be strings")
        if len(value) > 16 or any(len(v) > 512 or len(k) > 512 for k, v in value.items()):
            raise ValueError("metadata allows up to 16 string pairs of at most 512 characters each")
        return FrozenMetadata(value)

    task_id: str
    session_id: str
    agent: str
    message: str
    cwd: str
    model: str | None = None
    effort: str | None = None
    observed_model: str | None = None
    observed_effort: str | None = None
    observed_permission_mode: str | None = None
    requested_permission_mode: Literal["read_only", "approve_for_me", "yolo", "workspace_write_mxc"] | None = None
    agy_shell_sandbox: AgyShellSandboxStatus | None = None
    status: TaskStatus = TaskStatus.queued
    stop_reason: str | None = None
    result_text: str = ""
    result_chars: int = 0
    # None distinguishes history from an attempted result write that failed.
    result_stored: bool | None = None
    result_bytes: int | None = None
    result_sha256: str | None = None
    codex_final: CodexFinalAnswer | None = None
    codex_commands: CodexCommandSummary | None = None
    codex_empty_failure_exit: int | None = None
    benign_platform_noise: PlatformNoise = Field(default_factory=dict)
    files_changed: list[str] = Field(default_factory=list)
    files_changed_total: int = 0
    files_changed_truncated: bool = False
    files_changed_state: FilesChangedState = FilesChangedState.pending
    files_changed_scope: Literal["cwd_snapshot_and_reports", "cwd_snapshot_only"] | None = None
    # Paths the worker REPORTED that resolve outside task.cwd. Kept separate
    # so an escape is never silently folded into an in-workspace path (E3).
    files_outside_cwd: list[str] = Field(default_factory=list)
    files_outside_cwd_total: int = 0
    usage: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    failure: TaskFailure | None = None
    # False establishes no spawn attempt. True is recorded before spawn, so
    # a restarted turn with True may have launched even if no ID was saved.
    agy_launch_attempted: bool | None = None
    # Guarded first turns require the True checkpoint to reach disk before spawn.
    agy_launch_persistence_required: bool = False
    warnings: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=iso)
    started_at: str | None = None
    finished_at: str | None = None
    owner_pid: int | None = None
    owner_create_time: float | None = None


class TranscriptEvent(BaseModel):
    ts: str = Field(default_factory=iso)
    type: str
    data: dict[str, Any] = Field(default_factory=dict)


class TurnResult(BaseModel):
    text: str = ""
    codex_final: CodexFinalAnswer | None = None
    codex_commands: CodexCommandSummary | None = None
    codex_empty_failure_exit: int | None = None
    benign_platform_noise: PlatformNoise = Field(default_factory=dict)
    files_changed: list[str] = Field(default_factory=list)
    stop_reason: str = "end_turn"
    usage: dict[str, Any] = Field(default_factory=dict)
    native_session_id: str | None = None
    error: str | None = None
    warnings: list[str] = Field(default_factory=list)
    # Last model/effort the adapter successfully applied this turn. Grok and
    # Kimi observers in Registry overwrite these with on-disk sampler truth.
    observed_model: str | None = None
    observed_effort: str | None = None
    observed_permission_mode: str | None = None
    agy_shell_sandbox: AgyShellSandboxStatus | None = None
