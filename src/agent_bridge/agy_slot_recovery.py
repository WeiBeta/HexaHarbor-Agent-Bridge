"""Manual recovery of the Bridge slot guards. Worker history stays factual."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from uuid import uuid4

from agent_bridge import agy_slots as slots
from agent_bridge.adapters.antigravity import agy_projects_dir
from agent_bridge.config import AgySlotSpec, load_config
from agent_bridge.models import iso
from agent_bridge.persist import atomic_write_json, file_lock, read_json_strict


def inspect_or_reconcile(
    home: Path,
    *,
    apply: bool = False,
    force: bool = False,
    before_apply: Callable[[list[dict[str, Any]]], None] | None = None,
) -> dict[str, Any]:
    cfg = load_config(home)
    agent = cfg.get("antigravity")
    specs = sorted((s.with_canonical_id() for s in agent.agy_slots.slots), key=lambda s: s.project_id)
    if not specs:
        raise slots.SlotGuardError("no configured AGY slots")
    state_file = home / "state.json"
    receipt_file = home / "agy_slots" / "cleanup_receipts.json"
    with ExitStack() as locks:
        if apply:
            # Never wait for a running cleaner to finish and then misdiagnose it as idle.
            for spec in specs:
                locks.enter_context(file_lock(slots._owner_path(spec).with_suffix(".lock"), timeout_sec=0))
            locks.enter_context(file_lock(state_file.with_suffix(".json.lock"), timeout_sec=0))
            locks.enter_context(file_lock(receipt_file.with_suffix(".lock"), timeout_sec=0))
        state = read_json_strict(state_file, None)
        sessions, tasks = slots.validate_slot_state(state)
        receipts = slots._load_cleanup_receipts(home)
        released = slots._released_operations(receipts)
        agy_agents = frozenset(k for k, a in cfg.agents.items() if a.protocol == "agy")
        blocked = []
        processes, complete = slots._running_agy_cli_processes()
        if processes or not complete:
            blocked.append("agy.exe is running or process inventory is incomplete")
        owners = {}
        rows = {r["operation_id"]: r for r in slots.receipt_rows(receipts) if "operation_id" in r}
        operations = {}
        pending = {
            oid: r
            for oid, r in rows.items()
            if r["outcome"] in ("unknown", "unconfirmed") and (r["project_id"], oid) not in released
        }
        used_projects = {row["project_id"] for row in slots.receipt_rows(receipts)}
        used_projects.update(s.agy_project_id for s in sessions if s.agy_project_id)
        unclaimed = []
        for spec in specs:
            if err := slots.inspect_slot_project_file(spec.project_id, agy_projects_dir())[2]:
                blocked.append(f"{spec.name}: {err}")
            if busy := slots.find_blocking_sessions(spec, sessions, tasks, agy_agents):
                blocked.append(f"{spec.name}: blocking Bridge session {busy[0]['session_id']}")
            owner = slots.read_slot_owner(spec, home)
            if owner is None:
                if spec.project_id in used_projects:
                    blocked.append(f"{spec.name}: prior use but no ownership record for this home")
                unclaimed.append(spec.project_id)
                continue
            owners[spec.project_id] = owner
            ids = {k for k, r in pending.items() if r["project_id"] == spec.project_id}
            if oid := owner.get("operation_id"):
                ids.add(oid)
            for oid in sorted(ids):
                row = rows.get(oid)
                if row and row["project_id"] != spec.project_id:
                    blocked.append(f"{spec.name}: conflicting operation identity")
                operations[oid] = {
                    "operation_id": oid,
                    "project_id": spec.project_id,
                    "slot": spec.name,
                    "outcome": row["outcome"] if row else "no_receipt",
                }
        if not owners:
            blocked.append("no configured slot is owned by this home")
        configured = {s.project_id for s in specs}
        retired = {r["project_id"]: r for r in pending.values() if r["project_id"] not in configured}
        for project_id, row in sorted(retired.items()):
            old = AgySlotSpec(name=row["slot"], project_id=project_id)
            if apply:
                locks.enter_context(file_lock(slots._owner_path(old).with_suffix(".lock"), timeout_sec=0))
            if slots.find_blocking_sessions(old, sessions, tasks, agy_agents):
                blocked.append(f"{old.name}: displaced slot has a blocking Bridge session")
        epoch = state.get("agy_slot_epoch")
        epochs = {o["epoch"] for o in owners.values()}
        chosen = epoch or next((o["epoch"] for o in owners.values()), None)
        fork = bool(epochs - {chosen})
        unknown = [op for op in operations.values() if op["outcome"] in ("unknown", "unconfirmed", "no_receipt")]
        if apply and force and (fork or unknown) and not blocked:
            chosen = str(uuid4())
        changed = fork or chosen != epoch or bool(operations)
        result: dict[str, Any] = {
            "ok": not blocked,
            "state_epoch": epoch,
            "target_epoch": chosen,
            "owners": owners,
            "unclaimed_project_ids": unclaimed,
            "untouched_pending_operations": [r["operation_id"] for r in pending.values() if r["project_id"] in retired],
            "operations": list(operations.values()),
            "blocked": blocked,
            "force_required": fork or bool(unknown),
            "needs_repair": changed,
            "applied": False,
        }
        if not apply:
            return result
        if (fork or unknown) and not force:
            blocked.append("epoch fork or unconfirmed operation requires --force-reset")
        if load_config(home).get("antigravity").agy_slots != agent.agy_slots:
            blocked.append("slot configuration changed during reconciliation")
        if blocked or not changed:
            result["ok"] = not blocked
            return result
        if before_apply is not None:
            before_apply(unknown)
        # Write the authorization and original evidence before changing any guard.
        # If a later atomic write fails, the owner marker continues to block admission.
        audit = {
            "mode": "force_reset" if force else "reconcile",
            "recorded_at": iso(),
            "state_epoch": epoch,
            "target_epoch": chosen,
            "owners_before": owners,
            "operations": [{**op, "original_receipt": rows.get(oid)} for oid, op in operations.items()],
        }
        receipts.setdefault("reconciliations", []).append(audit)
        atomic_write_json(receipt_file, receipts)
        if epoch != chosen:
            atomic_write_json(state_file, {**state, "agy_slot_epoch": chosen})
        for spec in specs:
            owner = owners.get(spec.project_id)
            if owner and (owner["epoch"] != chosen or "operation_id" in owner):
                atomic_write_json(slots._owner_path(spec), {"home": owner["home"], "epoch": chosen})
        result["applied"] = True
        return result
