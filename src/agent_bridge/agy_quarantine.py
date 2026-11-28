"""Inventory and retention for the account's fixed AGY residual quarantine."""

from __future__ import annotations

import os
import shutil
import stat
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent_bridge import agy_slots as slots
from agent_bridge.agy_slot_worker import is_canonical_uuid
from agent_bridge.config import AgySlotSpec, load_config
from agent_bridge.persist import atomic_write_json, file_lock


def _root() -> Path:
    return Path.home() / ".agent-bridge" / "agy_slot_quarantine"


def _measure(root: Path, allowed: dict[tuple[str, ...], bool] | None = None) -> tuple[int, int, bool]:
    """Count regular files without following any links. An incomplete walk cannot authorize removal."""
    size = count = 0
    complete = True
    todo: list[tuple[Path, tuple[str, ...], bool]] = [(root, (), False)]
    try:
        info = slots._checked_entry(root, directory=True, optional=True, missing_tree_ok=True)
        if info is None:
            return 0, 0, True
        while todo:
            path, parts, in_brain = todo.pop()
            try:
                with os.scandir(slots._extended_path(path)) as entries:
                    for entry in entries:
                        sub = (*parts, entry.name)
                        # Windows DirEntry.stat omits volume and hard-link identity.
                        item = os.lstat(entry.path)
                        directory = stat.S_ISDIR(item.st_mode)
                        if (
                            stat.S_ISLNK(item.st_mode)
                            or getattr(item, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                            or item.st_dev != info.st_dev
                            or (allowed is not None and not in_brain and allowed.get(sub) != directory)
                        ):
                            complete = False
                        elif directory:
                            todo.append((path / entry.name, sub, in_brain or len(sub) == 3))
                        elif stat.S_ISREG(item.st_mode) and item.st_nlink == 1:
                            size += item.st_size
                            count += 1
                        else:
                            complete = False
            except OSError:
                complete = False
    except OSError:
        complete = False
    return size, count, complete


def quarantine_stats() -> dict[str, Any]:
    size, count, complete = _measure(_root())
    return {"quarantine_bytes": size, "quarantine_entries": count, "quarantine_complete": complete}


def owned_layout(row: dict[str, Any]) -> dict[tuple[str, ...], bool]:
    """Accept only artifacts witnessed by a terminal parent receipt (including older releases)."""
    layout: dict[tuple[str, ...], bool] = {}
    if (
        row["dry_run"]
        or row.get("outcome") not in ("completed", "partial", "failed")
        or row.get("pending_batch_number")
    ):
        return layout
    for batch in row.get("batches", []):
        if not batch["process_exited"] or not batch["worker_receipt_valid"]:
            continue
        for item in batch["residuals"]:
            cid = item["id"]
            if (
                not is_canonical_uuid(cid)
                or item["moved"] is None
                or (not item["moved"] and item["reason"] != "move_failed")
            ):
                continue
            prefix = (f"batch-{batch['batch_number']:02d}", cid)
            layout[prefix[:1]] = layout[prefix] = True
            names = {"db": cid + ".db", "wal": cid + ".db-wal", "shm": cid + ".db-shm", "brain": cid}
            for kind in item["moved"]:
                layout[(*prefix, names[kind])] = kind == "brain"
    return layout


def prune_quarantine(home: Path, *, manual: bool = False, now: datetime | None = None) -> dict[str, Any]:
    config = load_config(home).get("antigravity").agy_slots
    result: dict[str, Any] = {"removed_operations": [], "kept": {}, "removed_files": 0, "removed_bytes": 0}
    if not manual and config.quarantine_retention_days == 0:
        return result
    root = _root()
    if slots._checked_entry(root, directory=True, optional=True, missing_tree_ok=True) is None:
        return result
    current = (now or datetime.now(UTC)).timestamp()
    store = slots._load_cleanup_receipts(home)
    archive = store.get("quarantine_receipts", {})
    rows = {r["operation_id"]: r for r in slots.receipt_rows(store) if "operation_id" in r}
    with ExitStack() as pins:
        slots._pin_entry(pins, root.parent, directory=True)
        slots._pin_entry(pins, root, directory=True)
        for item in slots._extended_path(root).iterdir():
            oid = item.name
            path = root / oid
            row = rows.get(oid) or archive.get(oid)
            if not is_canonical_uuid(oid) or row is None or not (allowed := owned_layout(row)):
                result["kept"][oid] = "unattributed_or_unfinished"
                continue
            spec = AgySlotSpec(name=row["slot"], project_id=row["project_id"])
            try:
                with file_lock(slots._owner_path(spec).with_suffix(".lock"), timeout_sec=0):
                    owner = slots.read_slot_owner(spec, home)
                    if (
                        owner is None
                        or owner.get("operation_id")
                        or slots._unconfirmed_operation(slots._load_cleanup_receipts(home), spec.project_id)
                    ):
                        result["kept"][oid] = "owner_unavailable_or_busy"
                        continue
                    info = slots._checked_entry(path, directory=True)
                    assert info is not None
                    age = current - max(info.st_mtime, datetime.fromisoformat(row["executed_at"]).timestamp())
                    if not manual and age < config.quarantine_retention_days * 86400:
                        result["kept"][oid] = "within_retention"
                        continue
                    size, count, complete = _measure(path, allowed)
                    if not complete:
                        result["kept"][oid] = "unverified_contents"
                        continue
                    try:
                        shutil.rmtree(slots._extended_path(path))
                    except OSError:
                        left_size, left_count, known = _measure(path, allowed)
                        result["kept"][oid] = "remove_failed" if known else "remaining_unknown"
                        if known:
                            result["removed_bytes"] += max(0, size - left_size)
                            result["removed_files"] += max(0, count - left_count)
                        continue
                    result["removed_bytes"] += size
                    result["removed_files"] += count
                    result["removed_operations"].append(oid)
            except (OSError, slots.SlotGuardError):
                result["kept"][oid] = "guard_or_path_unavailable"
    if archive.keys() & set(result["removed_operations"]):
        receipt_file = home / "agy_slots" / "cleanup_receipts.json"
        with file_lock(receipt_file.with_suffix(".lock")):
            store = slots._load_cleanup_receipts(home)
            for oid in result["removed_operations"]:
                store.get("quarantine_receipts", {}).pop(oid, None)
            atomic_write_json(receipt_file, store)
    return result
