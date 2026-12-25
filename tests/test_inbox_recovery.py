"""Crash boundaries, cross-process collection and inbox retention, without a CLI."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import uuid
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


@pytest.fixture
def windows_index(monkeypatch):
    import agent_bridge.registry as module

    # Inject the Windows retry schedule on POSIX CI without changing global os.name.
    if os.name != "nt":
        monkeypatch.setattr(module, "INBOX_READ_DELAYS_SEC", (0.005, 0.01, 0.02), raising=False)
    return module


async def test_event_read_denial_does_not_cancel_or_replay_accepted_turn(
    bridge_home, tmp_path, monkeypatch, windows_index
):
    from types import SimpleNamespace

    from agent_bridge import server
    from agent_bridge.adapters.fake import FakeAdapter
    from agent_bridge.models import TurnResult

    registry = Registry.create(bridge_home)
    live, finish = asyncio.Event(), asyncio.Event()
    launches = []
    sample = tmp_path / "synthetic-writeback.txt"
    proof = uuid.uuid4().hex

    async def controlled(self, session, task):
        launches.append(task.task_id)
        live.set()
        await finish.wait()
        assert not task.readonly
        with sample.open("x", encoding="ascii") as handle:
            handle.write(proof)
        return TurnResult(text=sample.read_text(encoding="ascii"))

    monkeypatch.setattr(FakeAdapter, "run_turn", controlled)
    await registry.start()
    try:
        posted = await registry.dispatch_task("fake", "ordinary write", str(tmp_path), request_id=str(uuid.uuid4()))
        tid = posted["task_id"]
        await asyncio.wait_for(live.wait(), 5)
        assert await registry.flush_state()
        path = state_path(bridge_home)
        original = windows_index.read_json_strict
        failures = []

        def denied(p, default):
            if p == path:
                failure = PermissionError(13, "Permission denied", str(path))
                assert getattr(failure, "winerror", None) is None
                failures.append(failure)
                raise failure
            return original(p, default)

        ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=registry))
        with monkeypatch.context() as m:
            m.setattr(windows_index, "read_json_strict", denied)
            error = await asyncio.wait_for(server.wait_next_event(ctx, 1), timeout=2)
            assert error["error_type"] == "PermissionError" and "[Errno 13]" in error["error"]
            assert 1 < len(failures) <= 4
            assert registry.tasks[tid].status == TaskStatus.running
            assert not _read(path)["tasks"][0]["acked"] and launches == [tid] and not sample.exists()
        # Keep the original client and task alive; only the synthetic read fault changes.
        finish.set()
        event = await server.wait_next_event(ctx, 3)
        assert event["event"] == "task_done" and event["task_id"] == tid and not event["acked"]
        assert (await server.get_result(ctx, tid))["result_text"] == sample.read_text("ascii") == proof
        assert not (await server.ack_task(ctx, tid))["already_acked"]
        assert (await registry.list_active_tasks())["tasks"] == []
        assert launches == [tid] and _read(path)["tasks"][0]["acked"]
    finally:
        finish.set()
        await registry.stop()


async def test_event_observes_generation_during_index_retry(bridge_home, tmp_path, monkeypatch, windows_index):
    from agent_bridge.adapters.fake import FakeAdapter
    from agent_bridge.models import TurnResult

    r = Registry.create(bridge_home)
    release = asyncio.Event()
    committed = threading.Event()
    path = state_path(bridge_home)
    original = windows_index.read_json_strict
    launches = []

    async def commit(self, session, task):
        launches.append(task.task_id)
        await release.wait()
        return TurnResult(text="committed during read")

    monkeypatch.setattr(FakeAdapter, "run_turn", commit)
    await r.start()
    try:
        posted = await r.dispatch_task("fake", "fixture", str(tmp_path))
        tid = posted["task_id"]
        assert await r.flush_state()
        generation = r._any_done_event
        loop = asyncio.get_running_loop()
        reads = 0

        def overlap(p, default):
            nonlocal reads
            if p != path or (reads and not committed.is_set()):
                return original(p, default)
            reads += 1
            if reads == 1:
                # Deliver the completion while the event reader still owns the old snapshot.
                snapshot = original(p, default)
                assert snapshot["tasks"][0]["status"] in ("queued", "running")
                loop.call_soon_threadsafe(release.set)
                assert committed.wait(5)
                return snapshot
            if reads == 2:
                raise PermissionError(13, "Permission denied", str(path))
            return original(p, default)

        async def observe_commit():
            await generation.wait()
            committed.set()

        observer = asyncio.create_task(observe_commit())
        try:
            with monkeypatch.context() as m:
                m.setattr(windows_index, "read_json_strict", overlap)
                event = await asyncio.wait_for(r.wait_next_event(3), timeout=0.9)
            assert event["task_id"] == tid and event["status"] == "completed"
            assert event["result_preview"] == "committed during read" and event["unacked_remaining"] == 0
            assert launches == [tid] and reads >= 3
            assert not (await r.ack_task(tid))["already_acked"]
        finally:
            committed.set()
            observer.cancel()
            await asyncio.gather(observer, return_exceptions=True)
    finally:
        release.set()
        await r.stop()


async def test_locked_inbox_recheck_retries_only_read_before_recovery(bridge_home, monkeypatch, windows_index):
    r = Registry.create(bridge_home)
    await r.start()
    session, row = _fixture(bridge_home)
    row.update(inbox_home=r._inbox_home, owner_pid=1234, owner_create_time=10.0, settled=False)
    path = state_path(bridge_home)
    atomic_write_json(path, {"sessions": [session], "tasks": [row]})
    strict = windows_index.read_json_strict
    recover = r._recover_locked
    attempts, recoveries = [], []

    def transient(p, default):
        if p == path:
            attempts.append(p)
            if len(attempts) == 2:
                raise PermissionError(13, "Permission denied", str(path))
        return strict(p, default)

    def publish(*args, **kwargs):
        recoveries.append(kwargs["candidates"])
        return recover(*args, **kwargs)

    try:
        with monkeypatch.context() as m:
            m.setattr(windows_index, "owner_exit_confirmed", lambda pid, birth: pid == 1234)
            m.setattr(windows_index, "read_json_strict", transient)
            m.setattr(r, "_recover_locked", publish)
            first = await r.wait_next_event(2)
            assert first["task_id"] == row["task_id"] and first["stop_reason"] == "needs_verification"
            assert len(attempts) == 3 and recoveries == [{row["task_id"]}]
            assert not (await r.ack_task(row["task_id"]))["already_acked"]
            assert (await r.list_active_tasks())["tasks"] == []
            assert recoveries == [{row["task_id"]}]
    finally:
        await r.stop()


@pytest.mark.parametrize(
    "denial", [PermissionError(13, "access denied"), OSError(5, "I/O"), json.JSONDecodeError("bad", "", 0)]
)
async def test_inbox_does_not_retry_other_errors(bridge_home, monkeypatch, windows_index, denial):
    r = Registry.create(bridge_home)
    await r.start()
    try:
        # The explicit access-denied code must not be labelled a sharing violation.
        if isinstance(denial, PermissionError):
            denial.winerror = 5
        attempts = []

        def fault(path, default):
            attempts.append(path)
            raise denial

        with monkeypatch.context() as m, pytest.raises(type(denial)) as caught:
            m.setattr(windows_index, "read_json_strict", fault)
            await r.wait_next_event(1)
        assert caught.value is denial and attempts == [state_path(bridge_home)]
    finally:
        await r.stop()


async def test_inbox_retry_respects_deadline_and_preserves_read_error(bridge_home, monkeypatch, windows_index):
    from types import SimpleNamespace

    r = Registry.create(bridge_home)
    await r.start()
    calls = []
    failure = PermissionError(13, "index denied")

    def deny(path, default):
        calls.append(path)
        raise failure

    try:
        # Exhaust the remaining event budget in the executor before the first retry.
        with monkeypatch.context() as m, pytest.raises(PermissionError) as caught:
            clock = SimpleNamespace(monotonic=lambda: 0.9999 if calls else 0.0, sleep=pytest.fail, time=time.time)
            m.setattr(windows_index, "time", clock)
            m.setattr(windows_index, "read_json_strict", deny)
            await r.wait_next_event(1)
        assert caught.value is failure and calls == [state_path(bridge_home)]
    finally:
        await r.stop()


@pytest.mark.parametrize("winerror", [None, 32, 33])
async def test_inbox_retry_rereads_committed_ack_and_home(bridge_home, monkeypatch, windows_index, winerror):
    r = Registry.create(bridge_home)
    await r.start()
    try:
        session, row = _fixture(bridge_home, TaskStatus.completed)
        row.update(
            inbox_home=r._inbox_home,
            created_at=iso(),
            finished_at=iso(),
            settled=True,
            acked=False,
            metadata={"source": "synthetic"},
        )
        path = state_path(bridge_home)
        stale = {**row, "task_id": "task_acked"}
        foreign = {**row, "task_id": "task_foreign", "inbox_home": "other-home"}
        atomic_write_json(path, {"sessions": [session], "tasks": [stale]})
        real = windows_index.read_json_strict
        reads = []

        def replace(p, default):
            reads.append(p)
            if len(reads) == 1:
                # A sibling publishes a different generation while this read fails.
                atomic_write_json(p, {"sessions": [session], "tasks": [{**stale, "acked": True}, foreign, row]})
                fault = PermissionError(13, "Permission denied", str(p))
                if winerror is not None:
                    fault.winerror = winerror
                raise fault
            return real(p, default)

        with monkeypatch.context() as m:
            m.setattr(windows_index, "read_json_strict", replace)
            event = await r.wait_next_event(1)
        assert reads == [path, path]
        assert event["task_id"] == row["task_id"] and event["unacked_remaining"] == 0
        assert not (await r.ack_task(row["task_id"]))["already_acked"]
        assert (await r.list_active_tasks())["tasks"] == []
        assert {t["task_id"] for t in _read(path)["tasks"] if not t["acked"]} == {"task_foreign"}
    finally:
        await r.stop()


async def test_locked_inbox_recheck_failure_cannot_replay_recovery(bridge_home, monkeypatch, windows_index):
    r = Registry.create(bridge_home)
    await r.start()
    session, row = _fixture(bridge_home)
    row.update(inbox_home=r._inbox_home, owner_pid=1234, owner_create_time=10.0, settled=False)
    path = state_path(bridge_home)
    atomic_write_json(path, {"sessions": [session], "tasks": [row]})
    before = path.read_bytes()
    original = windows_index.read_json_strict
    calls = []
    denied = PermissionError(13, "persistent read denial", str(path))

    def cannot_read(p, default):
        calls.append(p)
        if len(calls) > 1:
            raise denied
        return original(p, default)

    try:
        with monkeypatch.context() as m:
            m.setattr(windows_index, "owner_exit_confirmed", lambda pid, birth: pid == 1234)
            m.setattr(windows_index, "read_json_strict", cannot_read)
            m.setattr(r, "_recover_locked", lambda *a, **kw: pytest.fail("no readable locked snapshot"))
            with pytest.raises(PermissionError) as caught:
                await r.wait_next_event(1)
            assert caught.value is denied and calls == [path] * 3
            assert path.read_bytes() == before and not receipt_path(row["task_id"], bridge_home).exists()
            publications = []

            def write_fault(*args, **kwargs):
                publications.append(kwargs["candidates"])
                raise PermissionError(13, "publishing receipt")

            m.setattr(windows_index, "read_json_strict", original)
            m.setattr(r, "_recover_locked", write_fault)
            with pytest.raises(PermissionError, match="publishing receipt"):
                await r.wait_next_event(1)
            assert publications == [{row["task_id"]}]
            assert path.read_bytes() == before
    finally:
        await r.stop()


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


def _assert_pending(evidence):
    for key in ("check", "get", "wait"):
        snapshot = evidence[key]
        assert snapshot["ok"] and snapshot["status"] == "running", snapshot
        assert not snapshot.get("persisted")
        assert not snapshot.get("finished_at") and not snapshot.get("stop_reason")
        assert "fixture outcome" not in json.dumps(snapshot)
    assert not evidence["get"]["result_complete"] and not evidence["get"]["result_text"]
    assert evidence["wait"]["timed_out"]
    assert not evidence["ack"]["ok"]
    assert {t["task_id"] for t in evidence["list"]["tasks"]} == {evidence["id"], evidence["other"]}
    assert evidence["event"]["event"] == "timeout" and evidence["event"]["active_count"] == 2


@pytest.mark.parametrize("decision", ["commit", "exit"])
async def test_staged_public_api_across_processes(bridge_home, decision):
    from types import SimpleNamespace

    from agent_bridge import server

    peer = Registry.create(bridge_home)
    await peer.start()
    proc = await _child(bridge_home, "public-" + decision)
    try:
        line = await asyncio.wait_for(proc.stdout.readline(), timeout=18)
        assert line, await proc.stderr.read()
        local = json.loads(line)
        task_id = local["id"]
        _assert_pending(local)
        ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=peer))
        row = next(t for t in _read(state_path(bridge_home))["tasks"] if t["task_id"] == task_id)
        assert row["status"] == "running" and not row["settled"]
        assert row["result_text"] == "" and not row["result_stored"]
        assert result_path(task_id, bridge_home).read_text(encoding="utf8") == "fixture outcome"
        canonical = receipt_path(task_id, bridge_home)
        assert not canonical.is_file() and canonical.with_suffix(".json.pending").is_file()
        foreign = {
            "id": task_id,
            "other": local["other"],
            "check": await server.check_task(ctx, task_id),
            "get": await server.get_result(ctx, task_id),
            "wait": await server.wait_task(ctx, task_id, timeout_sec=0.03),
            "list": await server.list_active_tasks(ctx, False),
            "event": await server.wait_next_event(ctx, 1),
            "ack": await server.ack_task(ctx, task_id),
        }
        _assert_pending(foreign)
        assert foreign["get"]["from_state"]
        proc.stdin.write(f"{decision}\n".encode())
        await proc.stdin.drain()
        proc.stdin.close()
        _, err = await asyncio.wait_for(proc.communicate(), timeout=12)
        assert proc.returncode == (0 if decision == "commit" else 73), err
        outcome = "completed" if decision == "commit" else "failed"
        expected = "end_turn" if decision == "commit" else "needs_verification"
        read = await server.get_result(ctx, task_id)
        inbox = await server.wait_next_event(ctx, 2)
        assert inbox["task_id"] == task_id
        states = [
            await server.check_task(ctx, task_id),
            read,
            await server.wait_task(ctx, task_id, 1),
            inbox,
            _read(canonical),
        ]
        assert all(row["status"] == outcome and row["stop_reason"] == expected for row in states)
        assert read["persisted"] and read["result_complete"] is (decision == "commit")
        assert read["result_text"] == ("fixture outcome" if decision == "commit" else "")
        assert not (await server.ack_task(ctx, task_id))["already_acked"]
        assert (await server.ack_task(ctx, task_id))["already_acked"]
        assert task_id not in {row["task_id"] for row in (await peer.list_active_tasks())["tasks"]}
    finally:
        if proc.returncode is None:
            proc.stdin.close()
            await asyncio.wait_for(proc.wait(), timeout=24)
        await peer.stop()


@pytest.mark.parametrize("timing", ["before", "during"])
@pytest.mark.parametrize("stop_first", ["reader", "writer"])
async def test_same_process_reader_stop_retains_current_writer(bridge_home, tmp_path, monkeypatch, timing, stop_first):
    from agent_bridge.adapters.fake import FakeAdapter
    from agent_bridge.models import TurnResult

    writer = Registry.create(bridge_home)
    reader = Registry.create(bridge_home)
    entered, release = asyncio.Event(), asyncio.Event()

    async def block(self, session, task):
        entered.set()
        await release.wait()
        return TurnResult(text="final only")

    monkeypatch.setattr(FakeAdapter, "run_turn", block)
    await writer.start()
    try:
        if timing == "before":
            await reader.start()
        request = str(uuid.uuid4())
        sent = await writer.dispatch_task(
            "fake", "fixture", str(tmp_path), request_id=request, metadata={"ticket": "samepid"}
        )
        await asyncio.wait_for(entered.wait(), timeout=4)
        assert await writer.flush_state()
        if timing == "during":
            await reader.start()
        assert len((await reader.list_active_tasks())["tasks"]) == 1
        if stop_first == "writer":
            release.set()
            assert (await writer.wait_task(sent["task_id"], 3))["persisted"]
            await writer.stop()
            await reader.stop()
            disk = _read(state_path(bridge_home))
            [turn] = disk["tasks"]
            [record] = disk["sessions"]
            assert record["session_id"] == sent["session_id"] and record["turns"] == 1
            assert turn["task_id"] == sent["task_id"] and turn["status"] == "completed" and turn["settled"]
            assert disk["requests"][0]["request_id"] == request
            assert _read(receipt_path(sent["task_id"], bridge_home))["status"] == "completed"
            return
        await reader.stop()
        disk = _read(state_path(bridge_home))
        [task] = disk["tasks"]
        [sess] = disk["sessions"]
        assert task["status"] == "running" and task["task_id"] == sent["task_id"]
        assert sess["session_id"] == sent["session_id"]
        assert disk["requests"][0]["request_id"] == request
        assert (await writer.list_active_tasks())["tasks"][0]["status"] == "running"
        release.set()
        assert (await writer.wait_task(task["task_id"], 3))["persisted"]
        assert (await writer.wait_next_event(2))["status"] == "completed"
        await writer.ack_task(task["task_id"])
        assert (await writer.list_active_tasks())["tasks"] == []
    finally:
        release.set()
        if not writer._stopping:
            await writer.stop()


async def test_local_memory_waits_for_the_final_index_even_after_draft_returns(bridge_home, tmp_path, monkeypatch):
    from agent_bridge.adapters.fake import FakeAdapter
    from agent_bridge.models import TurnResult

    r = Registry.create(bridge_home)
    await r.start()
    pause, allow = threading.Event(), threading.Event()
    original = r._write_state

    async def synthetic(self, session, task):
        return TurnResult(text="fixture final text")

    def block(snapshot):
        if any(t["status"] == "completed" and t["settled"] for t in snapshot["tasks"]):
            pause.set()
            assert allow.wait(10)
        original(snapshot)

    monkeypatch.setattr(FakeAdapter, "run_turn", synthetic)
    monkeypatch.setattr(r, "_write_state", block)
    try:
        sent = await r.dispatch_task("fake", "fixture", str(tmp_path), metadata={"id": "draft"})
        tid = sent["task_id"]
        assert await asyncio.to_thread(pause.wait, 4)
        # This is a later checkpoint than the process test: staging is done,
        # but the generation containing settled=True is still blocked.
        assert r.tasks[tid].settled and tid not in r._published
        assert r._busy_task(sent["session_id"]).task_id == tid
        status = await asyncio.wait_for(r.check_task(tid), 0.5)
        get = await asyncio.wait_for(r.get_result(tid), 0.5)
        timed = await r.wait_task(tid, 0.04)
        assert timed["timed_out"] and not get["result_complete"]
        for item in (status, get, timed):
            assert item["status"] == "running" and not item.get("persisted")
            assert not item.get("finished_at") and "fixture final text" not in str(item)
        [live] = (await r.list_active_tasks(include_unacked=False))["tasks"]
        assert live["task_id"] == tid and live["status"] == "running"
        assert (await r.wait_next_event(1))["active_count"] == 1
        with pytest.raises((RuntimeError, ValueError), match="settle"):
            await asyncio.wait_for(r.ack_task(tid), 0.5)
        allow.set()
        event = await r.wait_next_event(3)
        assert event["task_id"] == tid and event["status"] == "completed"
        assert (await r.get_result(tid))["result_text"] == "fixture final text"
        assert not (await r.ack_task(tid))["already_acked"]
        assert (await r.list_active_tasks())["tasks"] == []
    finally:
        allow.set()
        await r.stop()


@pytest.mark.parametrize("prune", [False, True])
async def test_stale_same_pid_reader_cannot_undo_close_or_retention(bridge_home, tmp_path, monkeypatch, prune):
    writer = Registry.create(bridge_home)
    reader = Registry.create(bridge_home)
    await writer.start()
    try:
        sent = await writer.dispatch_task("fake", "fixture", str(tmp_path), request_id=str(uuid.uuid4()))
        tid, sid = sent["task_id"], sent["session_id"]
        assert (await writer.wait_task(tid, 5))["persisted"]
        await writer.ack_task(tid)
        await reader.start()
        assert tid in reader.tasks and sid in reader.sessions
        await writer.end_session(sid)
        assert await writer.flush_state()
        if prune:
            monkeypatch.setattr("agent_bridge.registry.SESSION_KEEP_INACTIVE", 0)
            writer._prune()
            assert tid not in writer.tasks and sid not in writer.sessions
        await reader.stop()
        disk = _read(state_path(bridge_home))
        if prune:
            assert not any(disk[k] for k in ("tasks", "sessions", "requests"))
        else:
            assert disk["sessions"][0]["proc_state"] == "dead"
            assert disk["tasks"][0]["acked"] and disk["tasks"][0]["task_id"] == tid
    finally:
        await writer.stop()


async def test_unsettled_terminal_shape_from_an_older_writer_stays_pending(bridge_home):
    peer = Registry.create(bridge_home)
    await peer.start()
    try:
        session, raw = _fixture(bridge_home, TaskStatus.completed)
        task_id = raw["task_id"]
        raw.update(
            acked=False,
            settled=False,
            inbox_home=peer._inbox_home,
            owner_pid=peer._owner_pid,
            owner_create_time=peer._owner_create_time,
            finished_at=iso(),
            stop_reason="end_turn",
            result_text="untrusted preview",
            result_stored=True,
            result_chars=99,
            metadata={"ticket": "fixture"},
        )
        atomic_write_json(state_path(bridge_home), {"sessions": [session], "tasks": [raw]})
        result_path(task_id, bridge_home).write_text("full draft must stay private", encoding="utf8")
        for view in (
            await peer.check_task(task_id),
            await peer.get_result(task_id),
            await peer.wait_task(task_id, 0.015),
        ):
            assert view["status"] == "running" and not view.get("persisted")
            assert not view.get("result_complete") and not view.get("result_text")
            assert not view.get("finished_at") and not view.get("stop_reason")
        [visible] = (await peer.list_active_tasks(include_unacked=False))["tasks"]
        assert visible["task_id"] == task_id and visible["status"] == "running"
        assert (await peer.wait_next_event(1))["active_count"] == 1
        with pytest.raises(ValueError, match="settled"):
            await peer.ack_task(task_id)
        assert _read(state_path(bridge_home))["tasks"] == [raw]
    finally:
        await peer.stop()
