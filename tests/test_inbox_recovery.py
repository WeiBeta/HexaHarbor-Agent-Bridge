"""Crash boundaries, cross-process collection and inbox retention, without a CLI."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

import psutil
import pytest

from agent_bridge.models import Session, Task, TaskStatus, iso, utcnow
from agent_bridge.paths import receipt_path, result_path, state_path
from agent_bridge.persist import atomic_write_json
from agent_bridge.processes import owner_exit_confirmed
from agent_bridge.registry import Registry


async def _child(home, boundary):
    driver = Path(__file__).with_name("inbox_crash_driver.py")
    return await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        str(driver),
        str(home),
        boundary,
        env={**os.environ, "PYTHONPATH": str(driver.parents[1] / "src")},
        cwd=home.parent,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


def _read(path):
    return json.loads(path.read_bytes())


async def test_online_peer_recovers_dead_owner_once(bridge_home):
    a = Registry.create(bridge_home)
    b = Registry.create(bridge_home)
    await asyncio.gather(a.start(), b.start())
    proc = await _child(bridge_home, "running")
    try:
        tid = (await asyncio.wait_for(proc.stdout.readline(), timeout=12)).decode().strip()
        assert tid, await proc.stderr.read()
        snapshot = _read(state_path(bridge_home))
        stale = {**snapshot, "staged": []}
        (row,) = snapshot["tasks"]
        # A Windows venv launcher can interpose its own PID.
        assert row["owner_pid"] and row["owner_pid"] != os.getpid() and row["status"] == "running"
        assert (await a.list_active_tasks())["tasks"][0]["status"] == "running"
        other = Registry.create(bridge_home)
        await other.start()
        try:
            assert (await other.list_active_tasks())["tasks"][0]["status"] == "running"
        finally:
            await other.stop()
        observations = [asyncio.create_task(r.wait_next_event(8)) for r in (a, b)]
        proc.stdin.close()
        assert await asyncio.wait_for(proc.wait(), timeout=8) == 73
        events = await asyncio.gather(*observations)
        assert events[0]["task_id"] == events[1]["task_id"] == tid
        assert all(e["stop_reason"] == "needs_verification" and e["last_tool"] == "fixture" for e in events)
        evidence = receipt_path(tid, bridge_home)
        first = evidence.read_bytes()
        assert json.loads(first)["status"] == "failed"
        acked = await asyncio.gather(a.ack_task(tid), b.ack_task(tid))
        assert sorted(entry["already_acked"] for entry in acked) == [False, True]
        await asyncio.to_thread(a._write_state, stale)
        assert (await b.list_active_tasks())["tasks"] == []
        (only,) = _read(state_path(bridge_home))["tasks"]
        assert only["status"] == "failed" and only["settled"] and only["acked"]
        assert first == evidence.read_bytes()
    finally:
        if proc.returncode is None:
            proc.stdin.close()
            await asyncio.wait_for(proc.wait(), 10)
        await asyncio.gather(a.stop(), b.stop())


@pytest.mark.parametrize("boundary", ["before", "staged", "legacy", "committed"])
async def test_receipt_only_exports_the_durable_settlement(bridge_home, boundary):
    proc = await _child(bridge_home, "staged" if boundary == "legacy" else boundary)
    _, err = await asyncio.wait_for(proc.communicate(), timeout=15)
    assert proc.returncode == 73, err
    (row,) = _read(state_path(bridge_home))["tasks"]
    tid = row["task_id"]
    dest = receipt_path(tid, bridge_home)
    pending = dest.with_suffix(".json.pending")
    assert not dest.exists()
    draft = pending.read_bytes() if boundary != "before" else None
    if boundary == "legacy":
        os.replace(pending, dest)
    assert (row["status"] == "completed" and row["settled"]) == (boundary == "committed")
    status, reason = ("completed", "end_turn") if boundary == "committed" else ("failed", "needs_verification")
    for first in (True, False):
        reader = Registry.create(bridge_home)
        await reader.start()
        try:
            evts = (await reader.list_active_tasks())["tasks"]
            assert len(evts) == int(first)
            if first:
                event = await reader.wait_next_event(2)
                assert (event["status"], event["stop_reason"]) == (status, reason)
            result = await reader.get_result(tid)
            receipt = _read(dest)
            assert result["status"] == receipt["status"] == status
            assert result["stop_reason"] == receipt["stop_reason"] == reason
            assert not pending.exists()
            if boundary in {"legacy", "staged"}:
                [conflict] = dest.parent.glob(f"{tid}.uncommitted-*")
                assert conflict.read_bytes() == draft
            elif boundary == "committed":
                assert dest.read_bytes() == draft
            assert (await reader.ack_task(tid))["already_acked"] is (not first)
        finally:
            await reader.stop()


def _fixture(home, status=TaskStatus.running):
    session = Session(session_id="sess_sample", agent="fake", cwd=str(home))
    task = Task(
        task_id="task_sample",
        session_id=session.session_id,
        agent="fake",
        cwd=str(home),
        message="fixture",
        status=status,
        created_at=iso(utcnow() - timedelta(days=15)),
    )
    return session.model_dump(mode="json"), task.model_dump(mode="json")


async def test_legacy_recovery_window_starts_now_no_history_replay(bridge_home):
    session, turn = _fixture(bridge_home)
    old = {**turn, "status": "completed", "task_id": "task_history"}
    for row in (turn, old):
        for k in ("acked", "acked_at", "settled", "inbox_home", "metadata"):
            row.pop(k)
    atomic_write_json(state_path(bridge_home), {"sessions": [session], "tasks": [old, turn]})
    r = Registry.create(bridge_home)
    await r.start()
    try:
        event = await r.wait_next_event(1)
        assert event["task_id"] == turn["task_id"] and event["stop_reason"] == "needs_verification"
        assert r.tasks["task_history"].acked
        assert not (await r.ack_task(turn["task_id"]))["already_acked"]
        assert (await r.list_active_tasks())["tasks"] == []
    finally:
        await r.stop()


async def test_unknown_owner_identity_and_recheck_under_lock(bridge_home, monkeypatch):
    import agent_bridge.registry as module

    r = Registry.create(bridge_home)
    await r.start()
    session, turn = _fixture(bridge_home)
    turn.update(inbox_home=r._inbox_home, owner_pid=1234, owner_create_time=10.0, settled=False)
    disk = {"sessions": [session], "tasks": [turn]}
    path = state_path(bridge_home)
    atomic_write_json(path, disk)

    def inaccessible(pid):
        raise psutil.AccessDenied(pid)

    try:
        with monkeypatch.context() as m:
            m.setattr("agent_bridge.processes.psutil.Process", inaccessible)
            assert (await r.list_active_tasks())["tasks"][0]["status"] == "running"

        def raced(pid, created):
            if pid == 1234:
                turn.update(owner_pid=r._owner_pid, owner_create_time=r._owner_create_time)
                atomic_write_json(path, disk)
                return True
            return False

        monkeypatch.setattr(module, "owner_exit_confirmed", raced)
        assert (await r.list_active_tasks())["tasks"][0]["status"] == "running"
        assert _read(path)["tasks"] == [turn]
        assert not receipt_path(turn["task_id"], bridge_home).exists()
    finally:
        await r.stop()


async def test_unacked_local_turns_keep_results_beyond_session_cap(bridge_home, tmp_path):
    r = Registry.create(bridge_home)
    await r.start()
    try:
        ids = []
        sid = None
        for n in range(23):
            sent = await r.dispatch_task("fake", f"fixture {n}", str(tmp_path), session_id=sid)
            sid = sent["session_id"]
            ids.append(sent["task_id"])
            assert (await r.wait_task(ids[-1], timeout_sec=4))["persisted"]
        r._prune()
        assert [row["task_id"] for row in (await r.list_active_tasks())["tasks"]] == ids
        first = await r.wait_next_event(1)
        assert first["task_id"] == ids[0] and first["unacked_remaining"] == 22
        assert all(receipt_path(t, bridge_home).is_file() and result_path(t, bridge_home).is_file() for t in ids)
        for tid in ids:
            assert not (await r.ack_task(tid))["already_acked"]
        r._prune()
        assert len(r.tasks) == 20 and ids[0] not in r.tasks
        assert not result_path(ids[0], bridge_home).exists()
        assert not receipt_path(ids[0], bridge_home).exists()
    finally:
        await r.stop()


async def test_delivery_beats_global_cap_and_preserves_artifacts(bridge_home, tmp_path):
    r = Registry.create(bridge_home)
    await r.start()
    try:
        start = utcnow() - timedelta(minutes=20)
        for n in range(221):
            sid = f"sess_bulk_{n // 17}"
            tid = f"task_bulk_{n:04}"
            if sid not in r.sessions:
                session = Session(session_id=sid, agent="fake", cwd=str(tmp_path))
                r._stamp_owner(session)
                r.sessions[sid] = session
            stamp = iso(start + timedelta(seconds=n))
            row = Task(
                task_id=tid,
                session_id=sid,
                agent="fake",
                message="synthetic",
                cwd=str(tmp_path),
                status=TaskStatus.completed,
                created_at=stamp,
                finished_at=stamp,
                settled=True,
                acked=False,
                metadata={"route": "demo"} if n % 2 else {},
                inbox_home=r._inbox_home,
            )
            r._stamp_owner(row)
            r.tasks[tid] = row
            r._launched.add(tid)
        ids = list(r.tasks)
        for tid in ids[:2]:
            atomic_write_json(receipt_path(tid, bridge_home), {"task_id": tid})
            result_path(tid, bridge_home).write_text("fixture", encoding="utf8")
        r.save()
        assert await r.flush_state()
        r._prune()
        assert len((await r.list_active_tasks())["tasks"]) == 221
        assert (await r.wait_next_event(1))["task_id"] == ids[0]
        assert len(_read(state_path(bridge_home))["tasks"]) == 221
        for tid in ids[:2]:
            assert receipt_path(tid, bridge_home).is_file()
            assert result_path(tid, bridge_home).read_text("utf8") == "fixture"
        with pytest.MonkeyPatch.context() as m:
            m.setattr("agent_bridge.registry.TASK_KEEP_TOTAL", 1)
            for tid in ids[:2]:
                await r.ack_task(tid)
            r._prune()
            assert ids[0] not in r.tasks and ids[1] in r.tasks
            assert (await r.wait_next_event(1))["task_id"] == ids[2]
    finally:
        await r.stop()


async def test_already_recovered_legacy_conflict_keeps_ack_and_original(bridge_home):
    session, row = _fixture(bridge_home, TaskStatus.failed)
    row.update(acked=True, settled=True, stop_reason="needs_verification", error="bridge_restarted", finished_at=iso())
    task_id = row["task_id"]
    atomic_write_json(state_path(bridge_home), {"sessions": [session], "tasks": [row]})
    public = receipt_path(task_id, bridge_home)
    atomic_write_json(
        public, {"task_id": task_id, "session_id": row["session_id"], "status": "completed", "stop_reason": "end_turn"}
    )
    old = public.read_bytes()
    for _ in range(2):
        reader = Registry.create(bridge_home)
        await reader.start()
        try:
            assert (await reader.list_active_tasks())["tasks"] == []
            assert (await reader.ack_task(task_id))["already_acked"]
            assert _read(public)["stop_reason"] == "needs_verification"
            [original] = public.parent.glob(f"{task_id}.uncommitted-*")
            assert original.read_bytes() == old
        finally:
            await reader.stop()


async def test_committed_receipt_can_be_finished_by_an_online_reader(bridge_home):
    reader = Registry.create(bridge_home)
    await reader.start()
    try:
        proc = await _child(bridge_home, "committed")
        _, err = await asyncio.wait_for(proc.communicate(), timeout=20)
        assert proc.returncode == 73, err
        (row,) = _read(state_path(bridge_home))["tasks"]
        dest = receipt_path(row["task_id"], bridge_home)
        assert not dest.exists()
        preview = dest.with_suffix(".json.pending").read_bytes()
        event = await reader.wait_next_event(3)
        assert event["status"] == "completed" and event["stop_reason"] == "end_turn"
        assert dest.read_bytes() == preview
    finally:
        await reader.stop()


@pytest.mark.parametrize("stamp,dead", [(10.0, False), (10.1, False), (12.0, True), (0, False), (None, False)])
def test_pid_reuse_needs_a_confirmed_identity(monkeypatch, stamp, dead):
    from types import SimpleNamespace

    monkeypatch.setattr("agent_bridge.processes.psutil.Process", lambda pid: SimpleNamespace(create_time=lambda: stamp))
    assert owner_exit_confirmed(1234, 10.0) is dead
    assert not owner_exit_confirmed(1234, None)
    assert not owner_exit_confirmed(None, 10.0)
