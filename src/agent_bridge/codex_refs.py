"""Bridge-owned Codex hot-protection references, without native content access."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from agent_bridge.models import CodexHomeEvidence, Session, Task, TaskStatus, iso
from agent_bridge.persist import atomic_write_json
from agent_bridge.storage_paths import direct_directory, is_local_absolute, read_direct_bytes

REFS_NAME = "codex_thread_refs.json"
REFS_LIMIT = 10_000
REFS_MAX_BYTES = 8 * 1024 * 1024
RETENTION_DAYS = 30
_BINDING_DIGEST = re.compile(r"[0-9a-f]{64}")
_SESSION_ID = re.compile(r"sess_[0-9a-f]{10}")
_TASK_ID = re.compile(r"task_[0-9a-f]{10}")
_MODES = {"ordinary", "mxc_write", "readonly"}
_HOLDS = {"active", "unacked", "disputed", "mxc_origin"}
_REF_FIELDS = {
    "native_thread_id",
    "codex_home_sha256",
    "first_seen_at",
    "last_seen_at",
    "last_session_id",
    "last_task_id",
    "origin_mode",
    "ignore_user_config",
    "hold_reasons",
    "pruned_from_state_at",
}


def dedicated_home(path: Path) -> bool:
    default = Path.home() / ".codex"
    return (
        is_local_absolute(path)
        and bool(path.name)
        and not path.is_relative_to(default)
        and not default.is_relative_to(path)
    )


def home_digest(path: Path) -> str:
    if not dedicated_home(path):
        raise OSError("dedicated Codex Home is unavailable")
    with direct_directory(path) as (_, info):
        if not info.st_ino:
            raise OSError("Codex Home identity unavailable")
        identity = f"{os.path.normcase(str(path))}\0{info.st_dev}\0{info.st_ino}"
    try:
        with direct_directory(Path.home() / ".codex") as (_, default):
            if os.path.samestat(default, info):
                raise OSError("default Codex Home is outside observation")
    except FileNotFoundError:
        pass
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _thread_key(raw: Any) -> str | None:
    try:
        return str(UUID(raw)) if isinstance(raw, str) else None
    except ValueError:
        return None


def _timestamp(raw: Any) -> datetime:
    if not isinstance(raw, str):
        raise ValueError("invalid Codex reference timestamp")
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        raise ValueError("Codex reference timestamp must be aware")
    return parsed.astimezone(UTC)


def launch_home(env: Mapping[str, str], registered: Sequence[Path]) -> tuple[Path | None, str | None]:
    """Match the final child env to a registered root and capture its identity."""
    keys = [k for k in env if (k.upper() if os.name == "nt" else k) == "CODEX_HOME"]
    if len(keys) == 1:
        selected = Path(env[keys[0]])
        if selected in registered:
            try:
                return selected, home_digest(selected)
            except (OSError, ValueError):
                return selected, None
    if len(keys) > 1:
        # An ambiguous Windows environment cannot establish the destination.
        return next((Path(env[k]) for k in keys if Path(env[k]) in registered), None), None
    return None, None


def observe_codex_thread(
    session: Session,
    task: Task,
    picked: tuple[Path | None, str | None],
    *,
    mode: Literal["ordinary", "mxc_write", "readonly"],
    ignore_user_config: bool,
) -> None:
    path, digest = picked
    previous = session.codex_home_evidence
    if digest and path is not None:
        try:
            if home_digest(path) != digest:
                digest = None
        except (OSError, ValueError):
            digest = None
    state: Literal["registered", "untracked", "unverified", "conflict"]
    state = "registered" if digest else "unverified" if path is not None else "untracked"
    if previous and (
        previous.state in {"conflict", "unverified"} or (previous.state != state or previous.home_sha256 != digest)
    ):
        # Keep the earlier witness. An observed or possible move cannot be
        # flattened into a single later Home claim.
        session.codex_home_evidence = previous.model_copy(update={"state": "conflict"})
        return
    now = iso()
    session.codex_home_evidence = CodexHomeEvidence(
        state=state,
        home_sha256=digest,
        first_seen_at=previous.first_seen_at if previous else now,
        last_seen_at=now,
        last_task_id=task.task_id,
        origin_mode=mode,
        ignore_user_config=ignore_user_config,
    )


def preserve_observed_home(local: dict, prior: dict) -> None:
    """Keep the persisted veto even when another Registry held a stale row."""
    saved = prior.get("codex_home_evidence")
    if not saved or local.get("native_session_id") != prior.get("native_session_id"):
        return
    current = local.get("codex_home_evidence")
    if not isinstance(saved, dict) or not isinstance(current, dict) or saved.get("state") == "conflict":
        local["codex_home_evidence"] = saved
    elif current.get("state") != "conflict" and (
        current.get("state") != saved.get("state") or current.get("home_sha256") != saved.get("home_sha256")
    ):
        local["codex_home_evidence"] = {**saved, "state": "conflict"}


def load_refs(home: Path) -> dict[str, dict[str, Any]]:
    try:
        refs = json.loads(read_direct_bytes(home / REFS_NAME, REFS_MAX_BYTES))
    except FileNotFoundError:
        return {}
    if not isinstance(refs, dict) or len(refs) > REFS_LIMIT:
        raise ValueError("invalid Codex reference index")
    for key, row in refs.items():
        if not isinstance(row, dict) or row.keys() != _REF_FIELDS:
            raise ValueError("invalid Codex reference row")
        thread = row.get("native_thread_id")
        digest = row.get("codex_home_sha256")
        holds = row.get("hold_reasons")
        if (
            not isinstance(digest, str)
            or not _BINDING_DIGEST.fullmatch(digest)
            or not isinstance(thread, str)
            or _thread_key(thread) != thread
            or key != f"{digest}/{thread}"
            or not isinstance(row.get("last_session_id"), str)
            or not _SESSION_ID.fullmatch(row["last_session_id"])
            or not isinstance(row.get("last_task_id"), str)
            or not _TASK_ID.fullmatch(row["last_task_id"])
            or not isinstance(row.get("origin_mode"), str)
            or row["origin_mode"] not in _MODES
            or type(row.get("ignore_user_config")) is not bool
            or not isinstance(holds, list)
            or any(not isinstance(hold, str) or hold not in _HOLDS for hold in holds)
            or _timestamp(row.get("first_seen_at")) > _timestamp(row.get("last_seen_at"))
        ):
            raise ValueError("invalid Codex reference row")
        _timestamp(row.get("pruned_from_state_at"))
    return refs


def can_expire_ref(
    row: dict[str, Any], *, now: datetime, no_live_or_unacked: bool, native_retirement_confirmed: bool
) -> bool:
    """Expiry needs positive native and Bridge evidence, unavailable to v0.2.1."""
    return (
        not row["hold_reasons"]
        and no_live_or_unacked
        and native_retirement_confirmed
        and now.astimezone(UTC) - _timestamp(row["last_seen_at"]) > timedelta(days=RETENTION_DAYS)
    )


def protected_refs(home: Path, digest: str) -> tuple[int, str]:
    with direct_directory(home):
        pass
    matches = [row for row in load_refs(home).values() if row["codex_home_sha256"] == digest]
    latest = max(matches, key=lambda row: _timestamp(row["last_seen_at"]), default=None)
    return len(matches), "requested" if latest and latest["ignore_user_config"] else "unknown"


def _prune_ref(session: Session, tasks: Sequence[Task], now: str) -> dict[str, Any] | None:
    source = session.codex_home_evidence
    thread = _thread_key(session.native_session_id)
    if (
        source is None
        or source.state != "registered"
        or source.home_sha256 is None
        or not _BINDING_DIGEST.fullmatch(source.home_sha256)
        or thread is None
        or not _SESSION_ID.fullmatch(session.session_id)
        or not _TASK_ID.fullmatch(source.last_task_id)
    ):
        return None
    holds = set()
    if session.mxc_write_origin:
        holds.add("mxc_origin")
    if any(t.status in {TaskStatus.queued, TaskStatus.running} or not t.settled for t in tasks):
        holds.add("active")
    if any(not t.acked for t in tasks):
        holds.add("unacked")
    if any(t.stop_reason == "needs_verification" or t.error == "bridge_restarted" for t in tasks):
        holds.add("disputed")
    if _timestamp(source.last_seen_at) < _timestamp(source.first_seen_at):
        return None
    return {
        "native_thread_id": thread,
        "codex_home_sha256": source.home_sha256,
        "first_seen_at": source.first_seen_at,
        "last_seen_at": source.last_seen_at,
        "last_session_id": session.session_id,
        "last_task_id": source.last_task_id,
        "origin_mode": source.origin_mode,
        "ignore_user_config": source.ignore_user_config,
        "hold_reasons": sorted(holds),
        "pruned_from_state_at": now,
    }


def protect_before_prune(
    home: Path,
    candidates: Sequence[tuple[Session, Sequence[Task]]],
    persisted_sessions: Mapping[str, dict],
    *,
    guarding_legacy: bool,
) -> set[str]:
    """Return the affected session IDs whose original associations must stay.

    Called under the Registry state lock. Protection is committed before
    state replacement, so a crash between writes leaves extra protection.
    """
    retain: set[str] = set()
    pending: dict[str, dict[str, Any]] = {}
    now = iso()
    for session, tasks in candidates:
        source = session.codex_home_evidence
        persisted = persisted_sessions.get(session.session_id)
        if source is None and not guarding_legacy and not (persisted or {}).get("codex_home_evidence"):
            continue
        if source and not session.native_session_id and source.state == "untracked":
            continue
        if persisted is None or (
            persisted.get("codex_home_evidence") != (source.model_dump(mode="json") if source else None)
            or persisted.get("native_session_id") != session.native_session_id
        ):
            retain.add(session.session_id)
            continue
        if source and source.state == "untracked":
            continue
        try:
            row = _prune_ref(session, tasks, now)
        except (ValueError, OverflowError):
            row = None
        if row is None:
            retain.add(session.session_id)
        else:
            pending[session.session_id] = row
    if not pending:
        return retain
    try:
        refs = load_refs(home)
        # Refuse to coalesce records that claim the same Home/thread through
        # different Bridge sessions. Keep both original associations visible.
        by_key: dict[str, list[str]] = {}
        for sid, row in pending.items():
            key = f"{row['codex_home_sha256']}/{row['native_thread_id']}"
            by_key.setdefault(key, []).append(sid)
        peers: dict[str, set[str]] = {}
        for sid, saved in persisted_sessions.items():
            source = saved.get("codex_home_evidence")
            if isinstance(source, dict) and isinstance(digest := source.get("home_sha256"), str):
                peers.setdefault(f"{digest}/{_thread_key(saved.get('native_session_id'))}", set()).add(sid)
        changed = False
        for key, ids in by_key.items():
            prior = refs.get(key)
            sid = ids[0]
            row = pending[sid]
            if len(ids) > 1 or peers.get(key, set()) - {sid} or (prior and prior["last_session_id"] != sid):
                retain.update(ids)
                continue
            if prior:
                last = max((prior, row), key=lambda item: _timestamp(item["last_seen_at"]))
                row = {**row, **last, "pruned_from_state_at": now}
                row["first_seen_at"] = min(prior["first_seen_at"], pending[sid]["first_seen_at"], key=_timestamp)
                row["hold_reasons"] = sorted(set(prior["hold_reasons"]) | set(pending[sid]["hold_reasons"]))
            refs[key] = row
            changed = True
        if changed:
            if len(refs) > REFS_LIMIT:
                raise OSError("Codex reference limit reached")
            atomic_write_json(home / REFS_NAME, refs)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        # Optional index failures never fail dispatch or the unrelated prune.
        retain.update(pending)
    return retain
