"""Isolated Codex Home metadata, durable pruning and dashboard observation."""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_bridge import codex_refs, registry, storage_observation
from agent_bridge.adapters import codex
from agent_bridge.adapters.codex import CodexAdapter
from agent_bridge.codex_refs import REFS_NAME, can_expire_ref, home_digest, load_refs
from agent_bridge.dashboard_server import DashboardRequestHandler
from agent_bridge.models import CodexHomeEvidence, ProcState, Session, Task, TaskStatus
from agent_bridge.paths import state_path
from agent_bridge.persist import atomic_write_json
from agent_bridge.registry import Registry
from agent_bridge.storage_observation import StorageObserver, sample_storage

THREAD = "12345678-9abc-7def-8123-010000000000"
NOW = datetime(2027, 1, 1, 12, tzinfo=UTC)


def register(home: Path, homes=(), volumes=(), workspaces=()):
    home.mkdir(parents=True, exist_ok=True)
    lines = []
    for label, rows in (("codex_homes", homes), ("volumes", volumes), ("mxc_workspaces", workspaces)):
        for name, root, *bridge_owner in rows:
            lines.extend(
                (
                    f"[[storage_observation.{label}]]",
                    f'name = "{name}"',
                    f"path = {json.dumps(root.as_posix())}",
                )
            )
            if bridge_owner:
                lines.append(f"bridge_home = {json.dumps(bridge_owner[0].as_posix())}")
    (home / "agents.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "os-home"))
    (tmp_path / "os-home").mkdir()
    return tmp_path


def test_metadata_trends_sqlite_override_and_managed_storage(isolated, monkeypatch):
    home, a, b, mxc = (isolated / n for n in ("bridge", "native-a", "native-b", "work"))
    a.mkdir()
    b.mkdir()
    mxc.mkdir()
    keeper = a / "sessions" / "rollout-private.jsonl"
    keeper.parent.mkdir()
    keeper.write_bytes(b"content originally outside Bridge")
    old = (NOW - timedelta(days=45)).timestamp()
    os.utime(keeper, (old, old))
    (a / "state_1.sqlite").write_bytes(b"not a database")
    (a / "state_1.sqlite-wal").write_bytes(b"wal")
    (a / "logs_3.sqlite-shm").write_bytes(b"shm")
    (a / "auth.json").write_bytes(b"fixture-secret-marker")
    (a / "config.toml").write_text('sqlite_home = "elsewhere"\nsecret = "private-marker"\n', encoding="utf-8")
    (mxc / ".bridge-tmp-empty").mkdir()
    (mxc / ".bridge-tmp-directory" / "empty-subdirectory").mkdir(parents=True)
    (mxc / ".bridge-tmp-with-data").mkdir()
    (mxc / ".bridge-tmp-with-data" / "test").write_bytes(b"123")
    (mxc / ".outside").write_bytes(b"ignore")
    register(
        home,
        homes=[("route_a", a), ("route_b", b)],
        volumes=[("buffer", a), ("absent", isolated / "missing")],
        workspaces=[("audit", mxc)],
    )
    raw_read = storage_observation.read_direct_bytes
    allowed_reads = {"agents.toml", "config.toml"}

    def verified_read(path, limit):
        assert path.name in allowed_reads or path.name.startswith("codex_storage_trend_")
        return raw_read(path, limit)

    monkeypatch.setattr(storage_observation, "read_direct_bytes", verified_read)
    before = sample_storage(home, now=NOW)
    first, other = before["homes"]
    assert before["state"] == "partial"
    assert first["categories"]["sessions"]["age_buckets"]["at_least_30d"] == 1
    assert first["categories"]["state_sqlite"]["files"] == 2
    assert first["categories"]["state_sqlite"]["bytes"] == len(b"not a databasewal")
    assert first["categories"]["logs_sqlite"]["files"] == 1
    assert first["sqlite_home"] == dict(
        config_state="conflict", ignore_user_config="unknown", effective_location="unknown"
    )
    assert first["hot_protection"]["untracked_threads"] == "unknown_protected"
    assert other["categories"]["sessions"]["files"] == 0 and other["total_bytes"] == 0
    assert before["volumes"][0]["total_bytes"] > 0 and before["volumes"][1]["total_bytes"] is None
    assert before["mxc_workspaces"] == [{"name": "audit", "state": "ok", "nonempty_temp_dirs": 2, "total_bytes": 3}]
    assert all(
        secret not in json.dumps(before) for secret in ("rollout-private", "fixture-secret", "elsewhere", a.as_posix())
    )

    with keeper.open("ab") as stream:
        stream.write(b"+")
    after = sample_storage(home, now=NOW + timedelta(days=1))
    changed = after["homes"][0]
    assert (
        first["categories"]["sessions"]["metadata_revision"] != changed["categories"]["sessions"]["metadata_revision"]
    )
    assert [item["total_bytes"] for item in changed["trend"]] == [first["total_bytes"], first["total_bytes"] + 1]
    assert not (a / REFS_NAME).exists()


def test_storage_entry_budget_keeps_later_roots_and_volume_observable(isolated, monkeypatch):
    home, large, small, workspace = (isolated / name for name in ("bridge", "large", "small", "workspace"))
    for root in (large / "sessions", small, workspace / ".bridge-tmp-synthetic"):
        root.mkdir(parents=True)
    for index in range(40):
        (large / "sessions" / str(index)).write_bytes(b"fixture")
    (small / "state_1.sqlite").write_bytes(b"state")
    (workspace / ".bridge-tmp-synthetic" / "test").write_bytes(b"123")
    register(
        home,
        homes=[("large", large), ("small", small)],
        volumes=[("volume", large)],
        workspaces=[("work", workspace)],
    )
    monkeypatch.setattr(storage_observation, "MAX_ENTRIES", 24)
    steps = []
    real_usage = storage_observation.shutil.disk_usage
    real_step = storage_observation.SampleBudget.step

    def volume(path):
        assert steps == []
        return real_usage(path)

    monkeypatch.setattr(storage_observation.shutil, "disk_usage", volume)

    def step(budget):
        real_step(budget)
        steps.append(1)

    monkeypatch.setattr(storage_observation.SampleBudget, "step", step)
    report = sample_storage(home, now=NOW)
    assert report["volumes"][0]["state"] == "ok"
    assert report["homes"][0]["categories"]["sessions"]["bytes"] is None
    assert report["homes"][1]["categories"]["state_sqlite"]["bytes"] == 5
    assert report["mxc_workspaces"][0]["total_bytes"] == 3
    assert len(steps) <= 24


def test_same_day_samples_merge_and_bad_days_do_not_block_later_points(isolated):
    home, a, b = (isolated / name for name in ("bridge", "a", "b"))
    a.mkdir()
    b.mkdir()
    (a / "state_1.sqlite").write_bytes(b"aa")
    (b / "state_1.sqlite").write_bytes(b"bbbb")
    register(home, homes=[("a", a), ("b", b)])

    def daily(instant):
        return home / f"codex_storage_trend_{instant.date().toordinal() % storage_observation.TREND_DAYS:02d}.json"

    sample_storage(home, now=NOW - timedelta(days=3))
    bad = daily(NOW - timedelta(days=2))
    bad.write_bytes(b'{"fixture":')
    sample_storage(home, now=NOW - timedelta(days=1))
    sample_storage(home, now=NOW)
    register(home, homes=[("a", a)])
    (a / "state_1.sqlite").write_bytes(b"aaa")
    report = sample_storage(home, now=NOW)
    assert report["warnings"] == ["trend_unavailable"]
    assert [point["total_bytes"] for point in report["homes"][0]["trend"]] == [2, 2, 3]
    rows = json.loads(daily(NOW).read_bytes())["homes"]
    assert rows[home_digest(b)]["total_bytes"] == 4
    assert bad.read_bytes() == b'{"fixture":'


def test_trends_discard_invalid_points_without_zero_filling(isolated):
    home, a = (isolated / name for name in ("bridge", "a"))
    a.mkdir()
    register(home, homes=[("a", a)])
    before = NOW - timedelta(days=1)
    sample_storage(home, now=before)
    day = before.date()
    path = home / f"codex_storage_trend_{day.toordinal() % storage_observation.TREND_DAYS:02d}.json"
    data = json.loads(path.read_bytes())
    data["homes"][home_digest(a)]["categories"]["sessions"] = False
    atomic_write_json(path, data)
    report = sample_storage(home, now=NOW)
    assert "trend_unavailable" in report["warnings"]
    assert [point["date"] for point in report["homes"][0]["trend"]] == [NOW.date().isoformat()]
    assert json.loads(path.read_bytes()) == data


def test_registration_refuses_personal_default_and_reparse_paths(isolated):
    home = isolated / "bridge"
    default = Path.home() / ".codex"
    default.mkdir()
    (default / "auth.json").write_bytes(b"must not sample")
    register(home, homes=[("default", default)])
    assert sample_storage(home)["state"] == "unknown"
    source = isolated / "direct"
    source.mkdir()
    link = isolated / "alias"
    if os.name == "nt":
        # A local directory junction does not require the symlink privilege.
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(source)],
            check=True,
            capture_output=True,
            timeout=5,
        )
    else:
        link.symlink_to(source, target_is_directory=True)
    register(home, homes=[("alias", link)])
    report = sample_storage(home)
    assert report["homes"][0]["state"] == "unknown"
    assert report["homes"][0]["total_bytes"] is None


def _request(home: Path, path: str):
    handler = object.__new__(DashboardRequestHandler)
    handler.server = SimpleNamespace(bound_port=8147, home=home, storage_observer=StorageObserver(home))
    handler.path = path
    handler.headers = {"Host": "127.0.0.1:8147"}
    handler.rfile = io.BytesIO()
    handled = []
    handler._send_json = lambda result, status=200: handled.append((status, result))
    handler.do_GET()
    return handled[0]


def test_dashboard_observation_has_no_request_path_and_fails_continue(isolated):
    home, native = isolated / "bridge", isolated / "known"
    native.mkdir()
    register(home, homes=[("known", native)])
    assert _request(home, "/api/storage/codex-home?path=private-marker")[0] == 400
    status, result = _request(home, "/api/storage/codex-home")
    assert status == 200 and result["state"] == "ok"
    (home / "agents.toml").write_text("[storage_observation]\ncodex_homes='invalid'\n", encoding="utf-8")
    status, result = _request(home, "/api/storage/codex-home")
    assert status == 200 and result["state"] == "unknown" and result["homes"] == []


@pytest.mark.parametrize("days_ago", [2, 0], ids=["historical", "current"])
def test_dashboard_retains_other_samples_when_a_trend_slot_is_a_directory(isolated, monkeypatch, days_ago):
    home, native, workspace = (isolated / name for name in ("bridge", "native", "workspace"))
    native.mkdir()
    (workspace / ".bridge-tmp-fixture").mkdir(parents=True)
    (workspace / ".bridge-tmp-fixture" / "file").write_bytes(b"work")
    storage = native / "state_1.sqlite"
    storage.write_bytes(b"ab")
    register(home, homes=[("native", native)], volumes=[("volume", native)], workspaces=[("work", workspace)])

    def trend_file(at):
        return home / f"codex_storage_trend_{at.date().toordinal() % storage_observation.TREND_DAYS:02d}.json"

    healthy_days = [NOW - timedelta(days=3), NOW - timedelta(days=1)]
    for instant in healthy_days:
        sample_storage(home, now=instant)
    healthy_bytes = {trend_file(instant): trend_file(instant).read_bytes() for instant in healthy_days}
    bad = trend_file(NOW - timedelta(days=days_ago))
    bad.mkdir()
    marker = bad / "keep"
    marker.write_bytes(b"protected fixture")
    if os.name == "nt":
        with pytest.raises(ValueError, match="wrong file type"):
            storage_observation.read_direct_bytes(bad, storage_observation.TREND_READ_LIMIT)
    storage.write_bytes(b"abc")

    class FrozenTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(storage_observation, "datetime", FrozenTime)
    status, result = _request(home, "/api/storage/codex-home")
    assert status == 200 and result["state"] == "partial" and result["warnings"] == ["trend_unavailable"]
    [observed] = result["homes"]
    assert observed["total_bytes"] == 3
    assert result["volumes"][0]["total_bytes"] > 0 and result["mxc_workspaces"][0]["total_bytes"] == 4
    assert [point["total_bytes"] for point in observed["trend"]] == ([2, 2, 3] if days_ago else [2, 2])
    if days_ago:
        assert json.loads(trend_file(NOW).read_bytes())["homes"][home_digest(native)]["total_bytes"] == 3
    assert [path.name for path in bad.iterdir()] == ["keep"] and marker.read_bytes() == b"protected fixture"
    assert all(path.read_bytes() == raw for path, raw in healthy_bytes.items())


def _old_session(work, native, suffix, *, state="registered"):
    return Session(
        session_id=f"sess_{suffix:010x}",
        agent="codex",
        cwd=str(work),
        native_session_id=THREAD,
        proc_state=ProcState.idle_unloaded,
        last_active_at="2000-01-02T00:00:00+00:00",
        codex_home_evidence=CodexHomeEvidence(
            state=state,
            home_sha256=home_digest(native),
            first_seen_at="2000-01-01T00:00:00+00:00",
            last_seen_at="2000-01-02T00:00:00+00:00",
            last_task_id=f"task_{suffix:010x}",
            origin_mode="ordinary",
            ignore_user_config=True,
        ),
    )


def _old_task(work, session, suffix):
    return Task(
        task_id=f"task_{suffix:010x}",
        session_id=session.session_id,
        agent=session.agent,
        cwd=str(work),
        message="must never be in the index",
        status=TaskStatus.completed,
        acked=True,
        stop_reason="end_turn",
        created_at="2000-01-02T00:00:00+00:00",
        finished_at="2000-01-02T00:00:00+00:00",
    )


@pytest.mark.parametrize("mode", ["normal", "persist_failed", "duplicate", "unverified"])
async def test_registry_prune_never_loses_unique_association(isolated, monkeypatch, mode):
    home, native, alternate = isolated / "bridge", isolated / "native", isolated / "alternate"
    native.mkdir()
    alternate.mkdir()
    register(home, homes=[("native", native), ("alternate", alternate)])
    first = _old_session(isolated, native, 1, state="unverified" if mode == "unverified" else "registered")
    second = _old_session(isolated, native if mode == "duplicate" else alternate, 2)
    other = Session(
        session_id="sess_unrelated",
        agent="fake",
        cwd=str(isolated),
        proc_state=ProcState.idle_unloaded,
        last_active_at="2000-01-02T00:00:00+00:00",
    )
    sessions = [first, second, other]
    tasks = [_old_task(isolated, item, index) for index, item in enumerate(sessions, 1)]
    atomic_write_json(
        state_path(home),
        {
            "sessions": [Registry._state_session_row(item) for item in sessions],
            "tasks": [item.model_dump(mode="json") for item in tasks],
        },
    )
    if mode == "persist_failed":
        monkeypatch.setattr(
            codex_refs, "atomic_write_json", lambda *_a: (_ for _ in ()).throw(PermissionError(13, "fixture"))
        )
    reg = Registry.create(home)
    await reg.start()
    try:
        keep = (
            {first.session_id, second.session_id}
            if mode in {"persist_failed", "duplicate"}
            else ({first.session_id} if mode == "unverified" else set())
        )
        saved = json.loads(state_path(home).read_bytes())
        assert {row["session_id"] for row in saved["sessions"]} == keep
        assert {row["session_id"] for row in saved["tasks"]} == keep
        refs = load_refs(home)
        assert len(refs) == len({first.session_id, second.session_id} - keep)
        assert all(row["native_thread_id"] == THREAD and row["last_session_id"] not in keep for row in refs.values())
        if mode == "normal":
            assert {row["codex_home_sha256"] for row in refs.values()} == {home_digest(native), home_digest(alternate)}
            assert all(
                not can_expire_ref(row, now=NOW, no_live_or_unacked=True, native_retirement_confirmed=False)
                for row in refs.values()
            )
            assert all(
                can_expire_ref(row, now=NOW, no_live_or_unacked=True, native_retirement_confirmed=True)
                for row in refs.values()
            )
        assert "must never" not in str(refs)
    finally:
        await reg.stop()


async def test_normal_adapter_records_only_resolved_explicit_home(isolated, monkeypatch):
    home, native, other = isolated / "bridge", isolated / "native", isolated / "other"
    native.mkdir()
    other.mkdir()
    register(home, homes=[("native", native), ("other", other)])
    script = isolated / "fixture_child.py"
    frames = [
        {"type": "thread.started", "thread_id": THREAD},
        {"type": "turn.started"},
        {
            "type": "item.completed",
            "item": {"id": "final", "type": "agent_message", "text": "fixture", "phase": "final_answer"},
        },
        {"type": "turn.completed"},
    ]
    script.write_text(
        "import sys\nsys.stdin.read()\n" + "".join(f"print({json.dumps(row)!r}, flush=True)\n" for row in frames),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        CodexAdapter,
        "_build_cmd",
        lambda *_: [sys.executable, "-I", "-B", str(script), "--ignore-user-config"],
    )
    actual_home = native
    monkeypatch.setattr(CodexAdapter, "_worker_env", lambda _: {**os.environ, "CODEX_HOME": str(actual_home)})
    reg = Registry.create(home)
    await reg.start()
    try:
        first = await reg.dispatch_task("codex", "fixture", str(isolated), readonly=True, user_requested=True)
        await reg.wait_task(first["task_id"], 10)
        sid = first["session_id"]
        expected = reg.sessions[sid].codex_home_evidence
        assert expected is not None and expected.home_sha256 == home_digest(native) and expected.ignore_user_config
        assert "codex_home_evidence" not in reg.list_sessions()[0]
        assert "codex_home_evidence" not in await reg.get_result(first["task_id"])
        actual_home = other
        follow = await reg.dispatch_task(
            "codex", "fixture", str(isolated), session_id=sid, readonly=True, user_requested=True
        )
        await reg.wait_task(follow["task_id"], 10)
        assert reg.sessions[sid].codex_home_evidence.state == "conflict"
        assert reg.sessions[sid].codex_home_evidence.home_sha256 == home_digest(native)
    finally:
        await reg.stop()
    assert not (home / REFS_NAME).exists()


async def test_cancel_after_thread_started_keeps_home_evidence_and_conflict(isolated, monkeypatch):
    home, native, other = (isolated / name for name in ("bridge", "native", "other"))
    native.mkdir()
    other.mkdir()
    register(home, homes=[("native", native), ("other", other)])
    script = isolated / "cancel_fixture.py"
    frame = json.dumps({"type": "thread.started", "thread_id": THREAD})
    script.write_text(
        f"import sys, time\nsys.stdin.read()\nprint({frame!r}, flush=True)\ntime.sleep(25)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        CodexAdapter, "_build_cmd", lambda *_: [sys.executable, "-I", "-B", str(script), "--ignore-user-config"]
    )
    seen = asyncio.Event()
    append = codex.append_event

    def notify(session_id, event, data, path):
        append(session_id, event, data, path)
        if data.get("payload", {}).get("type") == "thread.started":
            seen.set()

    monkeypatch.setattr(codex, "append_event", notify)
    monkeypatch.setenv("AGENT_BRIDGE_ENABLE_FAKE", "1")
    actual_home = native
    monkeypatch.setattr(
        CodexAdapter,
        "_worker_env",
        lambda _: {
            "CODEX_HOME": str(actual_home),
            **{key: os.environ[key] for key in ("SYSTEMROOT",) if key in os.environ},
        },
    )
    reg = Registry.create(home)
    await reg.start()
    try:
        sid = None
        prior = None
        for index, chosen in enumerate((native, native, other)):
            actual_home = chosen
            seen.clear()
            ticket = await reg.dispatch_task(
                "codex", "fixture", str(isolated), session_id=sid, readonly=True, user_requested=True
            )
            sid, tid = ticket["session_id"], ticket["task_id"]
            await asyncio.wait_for(seen.wait(), 5)
            # Cancel the running coroutine after the adapter consumed the frame.
            reg._bg[tid].cancel()
            await reg.wait_task(tid, 10)
            result = await reg.get_result(tid)
            assert (result["status"], result["stop_reason"]) == ("cancelled", "cancelled")
            assert reg.sessions[sid].native_session_id == THREAD
            evidence = reg.sessions[sid].codex_home_evidence
            assert evidence is not None and evidence.home_sha256 == home_digest(native)
            assert evidence.state == ("conflict" if index == 2 else "registered")
            if index < 2:
                assert evidence.last_task_id == tid
            else:
                assert evidence.last_task_id == prior
            prior = evidence.last_task_id
        persisted = json.loads(state_path(home).read_bytes())["sessions"]
        assert next(row["codex_home_evidence"]["state"] for row in persisted if row["session_id"] == sid) == "conflict"
    finally:
        await reg.stop()


async def test_optional_storage_corruption_preserves_normal_dispatch(isolated, monkeypatch):
    home = isolated / "bridge"
    home.mkdir()
    (home / "agents.toml").write_text("[storage_observation]\ncodex_homes = 'wrong type'\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_BRIDGE_ENABLE_FAKE", "1")
    monkeypatch.setattr(registry, "SESSION_KEEP_INACTIVE", 0)
    reg = Registry.create(home)
    await reg.start()
    try:
        ticket = await reg.dispatch_task("fake", "fixture", str(isolated), user_requested=True)
        await reg.wait_task(ticket["task_id"], 8)
        assert (await reg.get_result(ticket["task_id"]))["status"] == "completed"
    finally:
        await reg.stop()
