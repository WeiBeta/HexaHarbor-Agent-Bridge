"""Opt-in dashboard metadata for dedicated Codex homes and managed storage."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import threading
import time
import tomllib
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from agent_bridge.codex_refs import dedicated_home, home_digest, protected_refs
from agent_bridge.persist import atomic_write_text
from agent_bridge.storage_paths import direct_directory, is_indirect, is_local_absolute, read_direct_bytes
from agent_bridge.workspace import validate_managed_volume

log = logging.getLogger(__name__)

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")
OBSERVATION_LIMIT = 16
READ_LIMIT = 1024 * 1024
MAX_ENTRIES = 25_000
MAX_SAMPLE_SECONDS = 3.0
TREND_DAYS = 30
REFRESH_SECONDS = 60.0
TREND_READ_LIMIT = 64 * 1024

DIRECTORY_CATEGORIES = ("sessions", "archived_sessions", "shell_snapshots", "memories")
FILE_CATEGORIES = {
    "state_sqlite": re.compile(r"state_.+\.sqlite(?:-wal|-shm|-journal)?"),
    "logs_sqlite": re.compile(r"logs_.+\.sqlite(?:-wal|-shm|-journal)?"),
    "history": re.compile(r"history\.jsonl"),
    "session_index": re.compile(r"session_index\.jsonl"),
}
CATEGORIES = (*DIRECTORY_CATEGORIES, *FILE_CATEGORIES)
AGE_BUCKETS = ("under_1d", "days_1_to_7", "days_7_to_30", "at_least_30d")
_DAY_SECONDS = 86_400


@dataclass(frozen=True)
class StorageTarget:
    name: str
    path: Path
    bridge_home: Path | None = None
    volume_id: UUID | None = None


@dataclass(frozen=True)
class StorageSettings:
    codex_homes: tuple[StorageTarget, ...] = ()
    volumes: tuple[StorageTarget, ...] = ()
    mxc_workspaces: tuple[StorageTarget, ...] = ()
    invalid: bool = False

    @property
    def enabled(self) -> bool:
        return bool(self.codex_homes or self.volumes or self.mxc_workspaces)

    def local_homes(self, bridge_home: Path) -> tuple[Path, ...]:
        return tuple(item.path for item in self.codex_homes if (item.bridge_home or bridge_home) == bridge_home)


def _parse_targets(raw: Any, *, home_group: bool) -> tuple[StorageTarget, ...]:
    if not isinstance(raw, list) or len(raw) > OBSERVATION_LIMIT:
        raise ValueError("invalid storage targets")
    output: list[StorageTarget] = []
    names: set[str] = set()
    paths: set[Path] = set()
    optional_key = "bridge_home" if home_group else "volume_id"
    for row in raw:
        if not isinstance(row, dict) or not {"name", "path"} <= row.keys() <= {"name", "path", optional_key}:
            raise ValueError("invalid storage target")
        if (
            not isinstance(row["name"], str)
            or not NAME.fullmatch(row["name"])
            or not isinstance(row["path"], str)
            or (optional_key in row and not isinstance(row[optional_key], str))
        ):
            raise ValueError("invalid storage target")
        name, path = row["name"], Path(row["path"])
        if name in names or path in paths or not is_local_absolute(path):
            raise ValueError("storage targets must be unique local paths")
        bridge_home = Path(row["bridge_home"]) if home_group and "bridge_home" in row else None
        if home_group and (
            not dedicated_home(path)
            or (bridge_home is not None and (not is_local_absolute(bridge_home) or not bridge_home.name))
        ):
            raise ValueError("invalid dedicated Home registration")
        volume_id = UUID(row["volume_id"]) if not home_group and "volume_id" in row else None
        names.add(name)
        paths.add(path)
        output.append(StorageTarget(name, path, bridge_home, volume_id))
    return tuple(output)


def load_storage_settings(home: Path) -> StorageSettings:
    try:
        raw = tomllib.loads(read_direct_bytes(home / "agents.toml", READ_LIMIT).decode("utf-8"))
        block = raw.get("storage_observation", {})
        if not isinstance(block, dict) or block.keys() - {"codex_homes", "volumes", "mxc_workspaces"}:
            raise ValueError("invalid storage observation section")
        return StorageSettings(
            codex_homes=_parse_targets(block.get("codex_homes", []), home_group=True),
            volumes=_parse_targets(block.get("volumes", []), home_group=False),
            mxc_workspaces=_parse_targets(block.get("mxc_workspaces", []), home_group=False),
        )
    except FileNotFoundError:
        return StorageSettings()
    except (OSError, ValueError, TypeError, RecursionError):
        return StorageSettings(invalid=True)


@dataclass
class SampleBudget:
    deadline: float
    remaining: int

    def step(self) -> None:
        if self.remaining <= 0 or time.monotonic() >= self.deadline:
            raise OSError("metadata sample budget exhausted")
        self.remaining -= 1


def _entries(
    directory: Path,
    budget: SampleBudget,
    select: Callable[[str], bool],
    root_dev: int,
) -> list[tuple[str, os.stat_result]]:
    budget.step()
    output = []
    with direct_directory(directory) as (handle, info):
        if info.st_dev != root_dev:
            raise OSError("metadata tree left its original volume")
        with os.scandir(handle) as children:
            for entry in children:
                budget.step()
                if select(entry.name):
                    entry_info = entry.stat(follow_symlinks=False)
                    if is_indirect(entry_info):
                        raise OSError("indirect entry in metadata tree")
                    output.append((entry.name, entry_info))
        after = directory.lstat() if isinstance(handle, Path) else os.fstat(handle)
        if after.st_mtime_ns != info.st_mtime_ns:
            raise OSError("metadata directory changed while sampling")
    return output


def _walk_files(root: Path, budget: SampleBudget, root_dev: int) -> tuple[list[tuple[str, os.stat_result]], bool]:
    pending = [root]
    files = []
    nonempty = False
    while pending:
        directory = pending.pop()
        for name, info in _entries(directory, budget, lambda _: True, root_dev):
            nonempty = True
            path = directory / name
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
            elif stat.S_ISREG(info.st_mode):
                files.append((path.relative_to(root).as_posix(), info))
            else:
                raise OSError("unsupported metadata file type")
    return files, nonempty


def _summarize_files(files: list[tuple[str, os.stat_result]], now: datetime) -> dict[str, Any]:
    counts = dict.fromkeys(AGE_BUCKETS, 0)
    revision = hashlib.sha256()
    sizes = 0
    for name, info in sorted(files, key=lambda item: item[0]):
        days = (now.timestamp() - info.st_mtime) / _DAY_SECONDS
        bucket = 0 if days < 1 else 1 if days < 7 else 2 if days < 30 else 3
        counts[AGE_BUCKETS[bucket]] += 1
        sizes += info.st_size
        revision.update(json.dumps((name, info.st_mtime_ns, info.st_size), ensure_ascii=True).encode("ascii"))
    return {
        "state": "ok",
        "files": len(files),
        "bytes": sizes,
        "age_buckets": counts,
        "metadata_revision": revision.hexdigest(),
    }


def _unknown_category() -> dict[str, Any]:
    return dict(state="unknown", files=None, bytes=None, age_buckets=None, metadata_revision=None)


def _home_categories(path: Path, now: datetime, budget: SampleBudget) -> dict[str, dict[str, Any]]:
    categories = {key: _unknown_category() for key in CATEGORIES}
    with direct_directory(path) as (_, info):
        dev = info.st_dev
    entries = _entries(
        path,
        budget,
        lambda name: name in DIRECTORY_CATEGORIES or any(p.fullmatch(name) for p in FILE_CATEGORIES.values()),
        dev,
    )
    for key, selector in FILE_CATEGORIES.items():
        matches = [(name, info) for name, info in entries if selector.fullmatch(name)]
        if any(not stat.S_ISREG(info.st_mode) for _, info in matches):
            continue
        categories[key] = _summarize_files(matches, now)
    present = {name for name, _ in entries}
    for key in DIRECTORY_CATEGORIES:
        try:
            files, _nonempty = _walk_files(path / key, budget, dev) if key in present else ([], False)
            categories[key] = _summarize_files(files, now)
        except OSError:
            continue
    with direct_directory(path) as (_, after):
        if not os.path.samestat(info, after) or info.st_mtime_ns != after.st_mtime_ns:
            raise OSError("Codex Home changed while sampling")
    return categories


def _sqlite_config_state(path: Path) -> str:
    try:
        config = tomllib.loads(read_direct_bytes(path / "config.toml", READ_LIMIT).decode("utf-8"))
    except FileNotFoundError:
        return "not_set"
    except (OSError, ValueError, RecursionError):
        return "unknown"
    if "sqlite_home" not in config:
        return "not_set"
    target = config["sqlite_home"]
    if not isinstance(target, str) or not target:
        return "unknown"
    return "present" if Path(target) == path else "conflict"


def _home_sample(
    target: StorageTarget, home: Path, now: datetime, budget: SampleBudget
) -> tuple[str | None, dict[str, Any]]:
    digest = None
    try:
        budget.step()
        digest = home_digest(target.path)
        categories = _home_categories(target.path, now, budget)
        sqlite = _sqlite_config_state(target.path) if time.monotonic() < budget.deadline else "unknown"
        if home_digest(target.path) != digest:
            raise OSError("Codex Home identity changed while sampling")
    except (OSError, ValueError):
        digest = None
        categories = {key: _unknown_category() for key in CATEGORIES}
        sqlite = "unknown"
    known_threads = None
    ignore = "unknown"
    if digest and time.monotonic() < budget.deadline:
        with suppress(OSError, ValueError, TypeError, OverflowError, RecursionError):
            known_threads, ignore = protected_refs(target.bridge_home or home, digest)
    complete = all(row["state"] == "ok" for row in categories.values())
    total = sum(row["bytes"] for row in categories.values()) if complete else None
    return digest, {
        "name": target.name,
        "state": "ok"
        if complete and sqlite != "unknown" and known_threads is not None
        else "partial"
        if digest
        else "unknown",
        "total_bytes": total,
        "categories": categories,
        "trend": [],
        "sqlite_home": {
            "config_state": sqlite,
            "ignore_user_config": ignore,
            "effective_location": "unknown",
        },
        "hot_protection": {
            "state": "ok" if known_threads is not None else "unknown",
            "known_threads": known_threads,
            "untracked_threads": "unknown_protected",
        },
    }


def _volume_sample(target: StorageTarget, deadline: float) -> dict[str, Any]:
    row: dict[str, Any] = dict(name=target.name, state="unknown", total_bytes=None, used_bytes=None, free_bytes=None)
    if time.monotonic() >= deadline:
        return row
    try:
        with direct_directory(target.path):
            if target.volume_id is not None:
                validate_managed_volume(target.path, target.volume_id)
            total, used, free = shutil.disk_usage(target.path)
        row.update(state="ok", total_bytes=total, used_bytes=used, free_bytes=free)
    except (OSError, ValueError):
        pass
    return row


def _mxc_sample(target: StorageTarget, budget: SampleBudget) -> dict[str, Any]:
    row: dict[str, Any] = dict(name=target.name, state="unknown", nonempty_temp_dirs=None, total_bytes=None)
    try:
        budget.step()
        with direct_directory(target.path) as (_, info):
            if target.volume_id is not None:
                validate_managed_volume(target.path, target.volume_id)
        count = total = 0
        for name, entry in _entries(target.path, budget, lambda name: name.startswith(".bridge-tmp-"), info.st_dev):
            if not stat.S_ISDIR(entry.st_mode):
                raise OSError("unexpected temporary entry type")
            files, nonempty = _walk_files(target.path / name, budget, info.st_dev)
            if nonempty:
                count += 1
                total += sum(file_info.st_size for _, file_info in files)
        with direct_directory(target.path) as (_, after):
            if not os.path.samestat(info, after) or info.st_mtime_ns != after.st_mtime_ns:
                raise OSError("MXC workspace changed while sampling")
        row.update(state="ok", nonempty_temp_dirs=count, total_bytes=total)
    except (OSError, ValueError):
        pass
    return row


def _valid_history_point(raw: Any, day: str) -> bool:
    if not isinstance(raw, dict) or raw.keys() != {"date", "total_bytes", "categories"} or raw["date"] != day:
        return False
    categories = raw["categories"]
    if not isinstance(categories, dict) or categories.keys() != set(CATEGORIES):
        return False
    counts = [value for value in categories.values() if value is not None]
    if not counts or any(type(value) is not int or value < 0 for value in counts):
        return False
    total = raw["total_bytes"]
    return total is None if len(counts) < len(CATEGORIES) else type(total) is int and total == sum(counts)


def _day_points(path: Path, day: date) -> tuple[dict[str, Any], bool]:
    try:
        raw = read_direct_bytes(path, TREND_READ_LIMIT)
    except FileNotFoundError:
        return {}, False
    try:
        disk = json.loads(raw)
        date_text = disk["date"]
        stored_day = date.fromisoformat(date_text)
        if date_text != stored_day.isoformat() or not isinstance(disk["homes"], dict):
            raise ValueError("invalid observation day")
    except (ValueError, KeyError, TypeError, RecursionError):
        return {}, True
    if stored_day != day:
        return {}, (stored_day.toordinal() - day.toordinal()) % TREND_DAYS != 0
    previous = disk["homes"]
    valid = {
        digest: point
        for digest, point in previous.items()
        if re.fullmatch(r"[a-f0-9]{64}", digest) and _valid_history_point(point, date_text)
    }
    return valid, len(valid) != len(previous)


def _record_trends(home: Path, samples: list[tuple[str | None, dict[str, Any]]], now: datetime) -> bool:
    named = {digest: row for digest, row in samples if digest}
    if not named:
        return True
    healthy = True
    today = now.date()
    # Keep the 30-day ring and existing records for temporarily absent Homes.
    for age in reversed(range(TREND_DAYS)):
        day = today - timedelta(days=age)
        day_text = day.isoformat()
        path = home / f"codex_storage_trend_{day.toordinal() % TREND_DAYS:02d}.json"
        try:
            previous, invalid = _day_points(path, day)
        except (OSError, ValueError):
            healthy = False
            continue
        healthy &= not invalid
        retained = previous.copy()
        for digest, row in named.items():
            known = previous.get(digest)
            if age == 0:
                values = {key: item["bytes"] for key, item in row["categories"].items()}
                complete_as_before = known is None or all(
                    values[key] is not None or value is None for key, value in known["categories"].items()
                )
                if complete_as_before and any(value is not None for value in values.values()):
                    known = retained[digest] = {
                        "date": day_text,
                        "total_bytes": row["total_bytes"],
                        "categories": values,
                    }
            if known is not None:
                row["trend"].append(known)
        if age == 0 and retained and (invalid or retained != previous):
            try:
                payload = json.dumps({"date": day_text, "homes": retained}, separators=(",", ":")) + "\n"
                if len(payload) > TREND_READ_LIMIT:
                    raise ValueError("observation trend exceeds size limit")
                with direct_directory(home):
                    atomic_write_text(path, payload, newline="\n")
            except (OSError, ValueError):
                healthy = False
    return healthy


def _directory_budgets(deadline: float, targets: int) -> Iterator[SampleBudget]:
    remaining = MAX_ENTRIES
    for count in range(targets, 0, -1):
        start = time.monotonic()
        allocation = remaining // count
        budget = SampleBudget(start + (deadline - start) / count, allocation)
        yield budget
        remaining -= allocation - budget.remaining


def _empty_report(state: str, *warnings: str) -> dict[str, Any]:
    return dict(
        ok=True,
        state=state,
        sampled_at=None,
        warnings=list(warnings),
        homes=[],
        volumes=[],
        mxc_workspaces=[],
    )


def sample_storage(home: Path, *, now: datetime | None = None) -> dict[str, Any]:
    settings = load_storage_settings(home)
    if settings.invalid:
        return _empty_report("unknown", "invalid_observation_config")
    if not settings.enabled:
        return _empty_report("disabled")
    now = (now or datetime.now(UTC)).astimezone(UTC)
    deadline = time.monotonic() + MAX_SAMPLE_SECONDS
    volumes = [_volume_sample(target, deadline) for target in settings.volumes]
    budgets = _directory_budgets(deadline, len(settings.codex_homes) + len(settings.mxc_workspaces))
    homes = [_home_sample(target, home, now, next(budgets)) for target in settings.codex_homes]
    workspaces = [_mxc_sample(target, next(budgets)) for target in settings.mxc_workspaces]
    warnings: list[str] = []
    if not _record_trends(home, homes, now):
        log.debug("Codex storage trend unavailable")
        warnings.append("trend_unavailable")
    rows = [*(row for _, row in homes), *volumes, *workspaces]
    state = "ok" if not warnings and all(row["state"] == "ok" for row in rows) else "partial"
    if all(row["state"] == "unknown" for row in rows):
        state = "unknown"
    return dict(
        ok=True,
        state=state,
        sampled_at=now.isoformat(),
        warnings=warnings,
        homes=[row for _, row in homes],
        volumes=volumes,
        mxc_workspaces=workspaces,
    )


class StorageObserver:
    """At most one bounded sample per dashboard per minute."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self._lock = threading.Lock()
        self._sample: dict[str, Any] | None = None
        self._refresh_at = 0.0

    def read(self) -> dict[str, Any]:
        if not self._lock.acquire(blocking=False):
            return _empty_report("unknown", "sample_in_progress")
        try:
            if self._sample is None or time.monotonic() >= self._refresh_at:
                self._sample = sample_storage(self.home)
                self._refresh_at = time.monotonic() + REFRESH_SECONDS
            return self._sample
        finally:
            self._lock.release()
