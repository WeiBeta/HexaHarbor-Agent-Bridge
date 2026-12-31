from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any

import pytest

from agent_bridge.adapters.fake import FakeAdapter
from agent_bridge.codex_exec import build_codex_exec_argv, gateway_overrides
from agent_bridge.models import TERMINAL_STATUSES, Session, Task, TaskStatus, TurnResult
from agent_bridge.paths import receipt_path, state_path
from agent_bridge.persist import FileLockTimeout
from agent_bridge.registry import Registry
from agent_bridge.server import mcp
from agent_bridge.turn_guard import ToolLoopAborted, ToolWatch, retry_after_seconds

CODEX_THREAD = "12345678-9abc-7def-8123-010000000000"


async def test_real_tool_schema_budget():
    tools = await mcp.list_tools()
    assert len(tools) == 14
    assert {t.name for t in tools} >= {"list_active_tasks", "ack_task", "wait_next_event"}
    payload = [t.model_dump(by_alias=True, mode="json") for t in tools]
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    print(f"tools/list: {len(tools)} tools, full aliased JSON including nulls: {len(encoded)} bytes")
    assert len(encoded) <= 13_500
    inbox = next(t for t in tools if t.name == "wait_next_event")
    assert inbox.input_schema["properties"]["timeout_sec"]["default"] == 45.0
    assert "1-300s" in inbox.description


@pytest.mark.parametrize("seconds", [None, 1, 180, 300])
async def test_inbox_deadline_keeps_default_and_skips_host_sleep(bridge_home, seconds, monkeypatch):
    from types import SimpleNamespace

    from agent_bridge import registry

    inbox = Registry.create(bridge_home)
    now = [100.0]
    deadlines = []

    async def synthetic_rows(agent, *, deadline):
        assert agent is None
        deadlines.append(deadline)
        now[0] = deadline
        return []

    monkeypatch.setattr(registry, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(inbox, "touch_activity", lambda: None)
    monkeypatch.setattr(inbox, "_read_inbox", synthetic_rows)
    answer = await inbox.wait_next_event() if seconds is None else await inbox.wait_next_event(seconds)
    assert deadlines == [100.0 + (45 if seconds is None else seconds)]
    assert answer == {"event": "timeout", "active_count": 0, "unacked_remaining": 0}


async def test_inbox_commit_filter_ack_and_restart(bridge_home, tmp_path, monkeypatch):
    gate = asyncio.Event()
    finished = asyncio.Event()

    async def run(self, session, task):
        if task.message == "slow":
            await gate.wait()
        if task.message == "fast":
            await finished.wait()
        return TurnResult(text="首" * 9000 + "END")

    monkeypatch.setattr(FakeAdapter, "run_turn", run)
    r = Registry.create(bridge_home)
    await r.start()
    try:
        args: dict[str, Any] = {"agent": "fake", "cwd": str(tmp_path), "message": "slow"}
        slow = await r.dispatch_task(**args)
        envelope = {"ticket_id": "123", "slot": "alpha"}
        fast = await r.dispatch_task("fake", "fast", str(tmp_path), metadata=envelope)
        tid = fast["task_id"]
        envelope["slot"] = "overwritten"
        item = r.tasks[tid]
        with pytest.raises(TypeError):
            item.metadata["slot"] = "other"
        with pytest.raises(ValueError):
            item.metadata = {}
        with pytest.raises(ValueError):
            await r.ack_task(tid)
        tasks = (await r.list_active_tasks())["tasks"]
        assert len(tasks) == 2
        assert {i["task_id"] for i in tasks} == {tid, slow["task_id"]}
        for invalid in [{"x": ""} | {str(i): "x" for i in range(16)}, {"x": "a" * 513}, {"x": 1}, {"a": ["v"]}]:
            with pytest.raises(ValueError):
                await r.dispatch_task(**args, metadata=invalid)
        waits = [asyncio.create_task(r.wait_next_event(window, "fake")) for window in (180, 300)]
        await asyncio.sleep(0.05)
        started = time.monotonic()
        finished.set()
        one, two = await asyncio.wait_for(asyncio.gather(*waits), timeout=3)
        assert time.monotonic() - started < 2
        assert one == two and one["task_id"] == tid and one["event"] == "task_done"
        assert await r.wait_next_event(filter_agent="fake") == one
        for seconds in (1, 180, 181, 300):
            assert await r.wait_next_event(seconds, "fake") == one
        assert one["metadata"] == {"slot": "alpha", "ticket_id": "123"}
        assert one["active_count"] == 1
        assert one["result_preview"].endswith("END")
        assert len((await r.list_active_tasks(False))["tasks"]) == 1
        assert (await r.wait_next_event(1, "codex")) == {"event": "timeout", "active_count": 0, "unacked_remaining": 0}
        for bad in [0, 0.98, 300.01, 301, float("inf"), float("-inf"), float("nan")]:
            with pytest.raises(ValueError):
                await r.wait_next_event(bad)
        raw = json.loads(state_path(bridge_home).read_text("utf-8"))
        row = next(x for x in raw["tasks"] if x["task_id"] == tid)
        assert row["metadata"] == one["metadata"] and len(row["result_text"]) <= 512
        assert row["acked"] is False
        receipt = json.loads(receipt_path(tid, bridge_home).read_text("utf-8"))
        assert receipt["metadata"] == one["metadata"]
        assert (await r.get_result(tid))["result_text"] == "首" * 9000 + "END"
        gate.set()
        await r.wait_task(slow["task_id"])
        assert (await r.wait_next_event(1))["task_id"] == tid
        snapshot = r._own_rows()
        assert (await r.ack_task(slow["task_id"], True))["session_ended"] is True
        assert (await r.ack_task(slow["task_id"], True))["already_acked"] is True
        await asyncio.to_thread(r._write_state, snapshot)
    finally:
        gate.set()
        finished.set()
        await r.stop()
    restarted = Registry.create(bridge_home)
    await restarted.start()
    try:
        assert (await restarted.wait_next_event(1))["task_id"] == tid
        assert (await restarted.get_result(tid))["result_text"] == "首" * 9000 + "END"
        await restarted.ack_task(tid)
        assert (await restarted.list_active_tasks())["tasks"] == []
    finally:
        await restarted.stop()


async def test_crash_legacy_home_and_atomic_ack(bridge_home, tmp_path):
    bridge_home.mkdir()
    session = Session(session_id="sess_a", agent="fake", cwd=str(tmp_path))
    previous = Task(
        task_id="task_old",
        session_id="sess_a",
        agent="fake",
        message="first",
        cwd=str(tmp_path),
        status=TaskStatus.completed,
        metadata={"id": "legacy"},
    ).model_dump(mode="json")
    for key in ("settled", "acked", "acked_at"):
        previous.pop(key)
    running = dict(previous, task_id="task_lost", status="running", last_tool="read_file")
    state_path(bridge_home).write_text(
        json.dumps({"tasks": [previous, running], "sessions": [session.model_dump(mode="json")]}), encoding="utf-8"
    )
    r = Registry.create(bridge_home)
    other = Registry.create(bridge_home)
    await r.start()
    try:
        assert r.tasks["task_old"].acked
        event = await r.wait_next_event(1)
        assert event["task_id"] == "task_lost" and event["status"] == "failed"
        assert event["stop_reason"] == "needs_verification" and event["last_tool"] == "read_file"
        assert r.tasks["task_lost"].acked is False
        assert r.tasks["task_lost"].status == TaskStatus.failed
        old = r._own_rows()
        ack1, ack2 = await asyncio.gather(other.ack_task("task_lost"), r.ack_task("task_lost"))
        assert ack1["acked_at"] == ack2["acked_at"]
        assert {ack1["already_acked"], ack2["already_acked"]} == {True, False}
        await asyncio.to_thread(r._write_state, old)
        assert not (await r.list_active_tasks())["tasks"]
    finally:
        await r.stop()


async def test_followup_is_not_cancelled_by_ack(bridge_home, tmp_path, monkeypatch):
    gate = asyncio.Event()

    async def run(self, session, task):
        if task.message == "follow":
            await gate.wait()
        return TurnResult(text="ok")

    monkeypatch.setattr(FakeAdapter, "run_turn", run)
    r = Registry.create(bridge_home)
    await r.start()
    try:
        first = await r.dispatch_task("fake", "first", str(tmp_path))
        await r.wait_task(first["task_id"])
        follow = await r.dispatch_task("fake", "follow", str(tmp_path), session_id=first["session_id"])
        assert not (await r.ack_task(first["task_id"], True))["session_ended"]
        assert r.tasks[follow["task_id"]].status not in TERMINAL_STATUSES
        gate.set()
        assert (await r.wait_task(follow["task_id"]))["status"] == "completed"
    finally:
        gate.set()
        await r.stop()


def test_gateway_is_opt_in_and_readonly_is_not_yolo(tmp_path):
    path = tmp_path / "synthetic.toml"
    path.write_text(
        'openai_base_url="http://127.0.0.1:321/v1"\nmodel_catalog_json="catalog.json"\nservice_tier="fast"\nunsafe="private"\n[hooks]\nname="private"',
        encoding="utf8",
    )
    overrides = gateway_overrides(path)
    assert len(overrides) == 3 and not any("private" in s for s in overrides)
    assert str(tmp_path / "catalog.json") == json.loads(overrides[1].split("=", 1)[1])
    for resume in [None, CODEX_THREAD]:
        cmd = build_codex_exec_argv(
            ["codex"],
            cwd=str(tmp_path),
            effort="xhigh",
            config_overrides=overrides,
            yolo=True,
            readonly=True,
            no_subagents=True,
            resume_id=resume,
        )
        assert "--ignore-user-config" in cmd and "--subagents" not in cmd
        assert ("--no-subagents" in cmd) == (resume is None)
        assert ("agents.enabled=false" in cmd) == bool(resume)
        assert "features.multi_agent_v2=false" in cmd
        assert "--approve-for-me" not in cmd and "--yolo" not in cmd
        assert cmd[cmd.index("--sandbox") + 1] == "read-only"
        assert 'model_reasoning_effort="xhigh"' in cmd
        if resume:
            assert cmd[-3:] == ["resume", resume, "-"] and cmd.index("--sandbox") < cmd.index("resume")
    with pytest.raises(ValueError):
        build_codex_exec_argv(
            ["codex"], cwd=str(tmp_path), readonly=True, config_overrides=['sandbox_mode="danger-full-access"']
        )
    path.write_text('service_tier = ["x"]', encoding="utf8")
    with pytest.raises(ValueError):
        gateway_overrides(path)


@pytest.mark.parametrize("platform", ["nt", "posix"])
@pytest.mark.parametrize("resume_id", [None, CODEX_THREAD])
@pytest.mark.parametrize("no_subagents", [False, True])
def test_readonly_exec_has_last_word_on_permissions(monkeypatch, platform, resume_id, no_subagents):
    from types import SimpleNamespace

    from agent_bridge import codex_exec

    # Avoid changing the process-wide os.name (including pytest's Path factory).
    monkeypatch.setattr(codex_exec, "os", SimpleNamespace(name=platform))
    overrides = ['service_tier="fast"', 'model_reasoning_effort="low"', 'model_verbosity="medium"']
    options = dict(
        cwd="fixture",
        model="fixture-id",
        effort="xhigh",
        config_overrides=overrides,
        resume_id=resume_id,
        no_subagents=no_subagents,
    )
    prefix = ["codex", "exec", "--json", "--ignore-user-config", "-c", codex_exec.AUTH_STORE_OVERRIDE]
    if no_subagents and resume_id is None:
        prefix.append("--no-subagents")
    middle = ["--skip-git-repo-check", "--thread-source", "subagent", "-C", "fixture"]
    for override in overrides:
        middle += ["-c", override]
    middle += ["-m", "fixture-id", "-c", 'model_reasoning_effort="xhigh"']
    if no_subagents:
        if resume_id:
            middle += ["-c", "agents.enabled=false"]
        middle += ["-c", "features.multi_agent_v2=false"]
    suffix = ["resume", resume_id, "-"] if resume_id else ["-"]
    policy = ["-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"']
    if platform == "nt":
        policy += ["-c", 'windows.sandbox="mxc"']
    assert build_codex_exec_argv(["codex"], readonly=True, yolo=True, **options) == (
        [*prefix, "--sandbox", "read-only", *middle, *policy, *suffix]
    )
    assert build_codex_exec_argv(["codex"], **options) == [*prefix, "--approve-for-me", *middle, *suffix]
    assert build_codex_exec_argv(["codex"], yolo=True, **options) == [*prefix, "--yolo", *middle, *suffix]


@pytest.mark.parametrize("resume_id", [None, CODEX_THREAD])
@pytest.mark.parametrize(
    "conflict",
    [
        "agents.enabled=true",
        "features.multi_agent_v2=true",
        'approval_policy="on-request"',
        '"approval_policy"="on-failure"',
        'windows.sandbox="unelevated"',
        '"windows"."sandbox"="off"',
        'windows={sandbox="unelevated"}',
        'model_reasoning_summary="auto"\napproval_policy="on-request"',
        'service_tier="fast"\n[windows]\nsandbox="unelevated"',
    ],
)
def test_readonly_rejects_policy_overrides_on_admission_and_resume(resume_id, conflict):
    with pytest.raises(ValueError, match="readonly"):
        build_codex_exec_argv(
            ["codex"],
            cwd="fixture",
            readonly=True,
            resume_id=resume_id,
            config_overrides=['model_verbosity="low"', conflict],
        )


def test_state_retry_lock_and_permission(bridge_home, monkeypatch):
    import agent_bridge.registry as reg

    r = Registry.create(bridge_home)
    real_lock = reg.file_lock
    attempts = []

    def blocked(*args, **kwargs):
        attempts.append(kwargs["timeout_sec"])
        if len(attempts) == 1:
            raise FileLockTimeout("controlled")
        if len(attempts) == 2:
            raise PermissionError("controlled")
        return real_lock(*args, **kwargs)

    monkeypatch.setattr(reg, "file_lock", blocked)
    r.save()
    assert len(attempts) == 3 and 0 < attempts[2] <= attempts[0] <= 15


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("429 Resets in 1h2m03s", 3723),
        ("quota resets in 2h 3m", 7380),
        ("429 retry after 15s", 15),
        ("quota resets in 5m", 300),
        ("unrelated retry after 1s", None),
        ("quota pending", None),
    ],
)
def test_cooldowns(text, seconds):
    assert retry_after_seconds(text) == seconds


@pytest.mark.parametrize("adapter", ["agy", "codex"])
@pytest.mark.parametrize(("mode", "limit"), [("bad", 8), ("same", 12), ("alt", 12)])
def test_tool_loop_limits(adapter, mode, limit):
    task = Task(task_id="task_t", session_id="sess_s", agent=adapter, message="hi", cwd=".")
    guard = ToolWatch(task)
    for i in range(limit):
        param = i if mode == "bad" else i % 2 if mode == "alt" else 0
        arguments = {"path": str(param), "secret": "sensitive fixture"}
        failed = mode == "bad"

        def emit(arguments=arguments, failed=failed, i=i):
            if adapter == "agy":
                guard.agy({"tool_info": {"name": "read_file", "parameters": arguments, "error": failed}})
            else:
                guard.codex(
                    {
                        "type": "item.completed",
                        "item": {
                            "type": "mcp_tool_call",
                            "tool": "read_file",
                            "arguments": json.dumps(arguments, sort_keys=i % 2 == 0),
                            "error": failed,
                        },
                    }
                )

        if i == limit - 1:
            with pytest.raises(ToolLoopAborted):
                emit()
            assert len(task.warnings) == 3 and "sensitive fixture" not in str(task.warnings)
        else:
            emit()


@pytest.mark.parametrize("adapter", ["agy", "codex"])
def test_tool_guard_normal_progress(adapter):
    task = Task(task_id="task_t", session_id="sess_s", agent=adapter, message="hi", cwd=".")
    guard = ToolWatch(task)
    for n in range(80):
        if adapter == "agy":
            guard.agy({"tool_info": {"name": "run_command", "parameters": {"x": n}, "error": n % 8 != 7}})
        else:
            guard.codex(
                {
                    "type": "item.completed",
                    "item": {"type": "command_execution", "command": str(n), "exit_code": int(n % 8 != 7)},
                }
            )


def _codex_exec(guard, index, **fields):
    item = {"type": "tool_call", "name": "exec", "id": f"exec_{index}", **fields}
    guard.codex({"type": "item.completed", "item": item})


def test_codex_opaque_exec_keeps_progress_without_a_signature():
    task = Task(task_id="task_t", session_id="sess_s", agent="codex", message="hi", cwd=".")
    guard = ToolWatch(task)
    progress = []
    task._progress = lambda: progress.append((task.last_tool, task.last_active_step))
    guard.codex({"type": "item.started", "item": {"type": "tool_call", "name": "exec", "id": "exec_0"}})
    for i in range(12):
        _codex_exec(guard, i)
    _codex_exec(guard, 11, error=True)
    assert progress == [("exec", "tool 1 started"), *(("exec", f"tool {i + 1}") for i in range(12))]
    assert not guard.calls and guard.failures == 0

    for i in range(12):
        guard.codex({"type": "item.completed", "item": {"type": "command_execution", "command": f"demo {i}"}})
        before = list(guard.calls)
        _codex_exec(guard, i + 12)
        assert list(guard.calls) == before
    assert len(guard.calls) == 12 and guard.count == 36
    assert progress[-1] == ("exec", "tool 36") and len(progress) == 37


def test_codex_opaque_exec_does_not_mask_identical_commands():
    task = Task(task_id="task_t", session_id="sess_s", agent="codex", message="hi", cwd=".")
    guard = ToolWatch(task)
    command = {"type": "item.completed", "item": {"type": "command_execution", "command": "sensitive fixture"}}
    for i in range(12):
        _codex_exec(guard, i)
        assert len(guard.calls) == i
        if i == 11:
            with pytest.raises(ToolLoopAborted, match="12 identical tool calls"):
                guard.codex(command)
        else:
            guard.codex(command)
    assert guard.count == 24 and len(guard.calls) == 12
    assert task.last_active_step == "tool 24" and "sensitive fixture" not in str(task.warnings)


def test_codex_opaque_exec_still_aborts_on_eighth_consecutive_error():
    task = Task(task_id="task_t", session_id="sess_s", agent="codex", message="hi", cwd=".")
    guard = ToolWatch(task)
    for i in range(7):
        _codex_exec(guard, i, status="failed")
    _codex_exec(guard, 7)
    assert guard.failures == 0
    for i in range(8, 15):
        _codex_exec(guard, i, error="sensitive fixture")
    with pytest.raises(ToolLoopAborted, match="8 consecutive tool errors"):
        _codex_exec(guard, 15, error="sensitive fixture")
    assert guard.failures == 8 and guard.count == 16 and not guard.calls
    assert task.warnings == [f"step {n} exec: failed" for n in (14, 15, 16)]


def test_codex_exec_with_explicit_empty_arguments_still_counts():
    task = Task(task_id="task_t", session_id="sess_s", agent="codex", message="hi", cwd=".")
    guard = ToolWatch(task)
    for i in range(11):
        _codex_exec(guard, i, arguments={})
    with pytest.raises(ToolLoopAborted, match="12 identical tool calls"):
        _codex_exec(guard, 11, arguments={})
    assert guard.count == len(guard.calls) == 12


def _codex_file(guard, index, *, failed=False, **fields):
    change = {"path": "sensitive.py", "kind": "update", **fields}
    item = {"type": "file_change", "id": str(index), "status": "failed" if failed else "completed", "changes": [change]}
    guard.codex({"type": "item.completed", "item": item})


def test_codex_projected_file_changes_keep_progress_and_preserve_loop_history():
    task = Task(task_id="task_t", session_id="sess_s", agent="codex", message="hi", cwd=".")
    guard = ToolWatch(task)
    progress = []
    task._progress = lambda: progress.append((task.last_tool, task.last_active_step))
    for i in range(15):
        _codex_file(guard, i)
    _codex_file(guard, 14, failed=True)
    assert progress == [("file_change", f"tool {n}") for n in range(1, 16)]
    assert guard.count == 15 and not guard.calls and not guard.failures and not task.warnings

    for i in range(11):
        _codex_file(guard, 15 + i, diff="sensitive fixture")
        _codex_file(guard, 26 + i)
        assert len(guard.calls) == i + 1
    with pytest.raises(ToolLoopAborted, match="12 identical tool calls"):
        _codex_file(guard, 37, diff="sensitive fixture")
    assert "sensitive" not in str(task.warnings)


def test_codex_projected_file_changes_still_abort_on_eighth_consecutive_error():
    task = Task(task_id="task_t", session_id="sess_s", agent="codex", message="hi", cwd=".")
    guard = ToolWatch(task)
    for i in range(7):
        _codex_file(guard, i, failed=True)
    _codex_file(guard, 7)
    assert guard.failures == 0
    for i in range(8, 15):
        _codex_file(guard, i, failed=True)
    with pytest.raises(ToolLoopAborted, match="8 consecutive tool errors"):
        _codex_file(guard, 15, failed=True)
    assert guard.count == 16 and guard.failures == 8 and not guard.calls
    assert task.warnings == [f"step {n} file_change: failed" for n in (14, 15, 16)]


@pytest.mark.parametrize("field", ["content", "diff", "sha256"])
def test_codex_distinct_file_inputs_and_alternating_loop(field):
    task = Task(task_id="task_t", session_id="sess_s", agent="codex", message="hi", cwd=".")
    guard = ToolWatch(task)
    for i in range(15):
        _codex_file(guard, i, **{field: str(i)})
    assert len({key for key, _ in guard.calls}) == 12
    for i in range(11):
        _codex_file(guard, i + 15, **{field: f"private-{i % 2}"}, timestamp=i)
    with pytest.raises(ToolLoopAborted, match="6 alternating tool pairs"):
        _codex_file(guard, 26, **{field: "private-1"}, timestamp=11)
    assert "private" not in str(task.warnings)


@pytest.mark.parametrize(
    "item",
    [
        {"type": "file_change", "changes": []},
        {"type": "file_change", "changes": [{"path": "x", "kind": "update", "diff": "", "output": "ok"}]},
        {"type": "file_change", "changes": [{"path": "x", "content": "one"}, {"path": "y", "kind": "add"}]},
        {"type": "command_execution", "aggregated_output": "ok"},
        {"type": "mcp_tool_call", "server": "demo", "tool": "fixture", "result": {}},
        {"type": "dynamic_tool_call", "tool": "fixture", "output": "ok"},
        {"type": "web_search", "query": "", "action": {"type": "other"}, "results": ["fixture"]},
        {"type": "collab_tool_call", "tool": "wait", "prompt": None, "agents_states": {}},
    ],
)
def test_codex_metadata_only_events_are_opaque(item):
    task = Task(task_id="task_t", session_id="sess_s", agent="codex", message="hi", cwd=".")
    guard = ToolWatch(task)
    for i in range(12):
        guard.codex({"type": "item.completed", "item": {"id": str(i), **item}})
    assert guard.count == 12 and not guard.calls


@pytest.mark.parametrize(
    "item",
    [
        {"type": "file_change", "changes": [{"path": "x", "kind": "add"}], "arguments": {}},
        {"type": "file_change", "changes": [{"path": "x", "kind": "update"}], "patch": "fixture"},
        {"type": "file_change", "changes": [{"path": "x", "digest": "fixture"}, {"path": "y", "diff": "fixture"}]},
        {"type": "dynamic_tool_call", "input": {}},
        {"type": "web_search", "query": "fixture"},
        {"type": "collab_tool_call", "tool": "send_input", "prompt": "fixture"},
    ],
)
def test_codex_projected_inputs_still_detect_repeats(item):
    task = Task(task_id="task_t", session_id="sess_s", agent="codex", message="hi", cwd=".")
    guard = ToolWatch(task)
    for i in range(11):
        guard.codex({"type": "item.completed", "item": {"id": str(i), **item}})
    with pytest.raises(ToolLoopAborted, match="12 identical tool calls"):
        guard.codex({"type": "item.completed", "item": {"id": "11", **item}})


def test_logger_uses_process_id(tmp_path):
    from agent_bridge.paths import log_path

    assert log_path(tmp_path).name.endswith(f"-p{os.getpid()}.log")


@pytest.mark.parametrize("channel", ["antigravity", "codex"])
@pytest.mark.parametrize("mode", ["failed", "same", "alternating", "progress", "crash"])
async def test_real_adapter_stream_interfaces_no_model(bridge_home, tmp_path, monkeypatch, channel, mode):
    # Run only a synthetic JSON fixture via both production stream adapters.
    fixture = tmp_path / "emit.py"
    transcript = []
    if channel == "codex":
        transcript.append({"type": "thread.started", "thread_id": CODEX_THREAD})
    else:
        transcript.append({"event": "init", "init": {"model": "fixture-id", "cwd": str(tmp_path)}})
    threshold = 8 if mode == "failed" else 12
    for n in range(14 if mode not in {"crash", "progress"} else 5):
        arg = 0 if mode == "same" else n % 2 if mode == "alternating" else n
        fail = mode == "failed" or n == 0
        if channel == "codex":
            event = {
                "type": "item.completed",
                "item": {"id": str(n), "type": "command_execution", "command": f"demo {arg}", "exit_code": int(fail)},
            }
        else:
            info = {"name": "demo", "parameters": {"i": arg}}
            if fail:
                info["error"] = {"message": "Authorization: demo_MARKER"}
            event = {"event": "step_update", "step_update": {"step_id": str(n), "step_type": "tool", "tool_info": info}}
        transcript.append(event)
    if mode != "crash":
        transcript.append(
            {"type": "turn.completed"}
            if channel == "codex"
            else {"event": "result", "result": {"status": "SUCCESS", "response": "done"}}
        )
    fixture.write_text(
        "import sys,time,json\nsys.stdin.readline()\n"
        f"for o in {transcript!r}: print(json.dumps(o),flush=True)\n"
        + ("sys.exit(7)\n" if mode == "crash" else "time.sleep(15)\n" if mode != "progress" else ""),
        encoding="utf8",
    )
    event, item = await _adapter_fixture(bridge_home, tmp_path, monkeypatch, channel, fixture)
    if mode == "crash":
        assert item.status == TaskStatus.failed and item.stop_reason == "needs_verification"
        assert event["last_tool"] and item.last_active_step
    elif mode == "progress":
        assert item.status == TaskStatus.completed
        if channel == "antigravity":
            assert item.observed_model == "fixture-id"
            assert any("step 1" in warn for warn in item.warnings)
            assert "demo_MARKER" not in str(item.warnings)
    else:
        assert item.status == TaskStatus.failed and item.stop_reason == "tool_loop_aborted"
        assert len(item.warnings) >= 3 and item.last_active_step == f"tool {threshold}"
        assert "demo_MARKER" not in str(item.warnings)


async def _adapter_fixture(bridge_home, tmp_path, monkeypatch, channel, fixture):
    import sys

    from agent_bridge.adapters.antigravity import AgyAdapter
    from agent_bridge.adapters.codex import CodexAdapter

    monkeypatch.setattr(AgyAdapter, "_build_cmd", lambda *a: [sys.executable, str(fixture)])
    monkeypatch.setattr(CodexAdapter, "_build_cmd", lambda *a: [sys.executable, str(fixture)])
    monkeypatch.setattr("agent_bridge.registry.snapshot_workspace", lambda *a: {})
    monkeypatch.setattr("agent_bridge.registry.merge_files_changed", lambda *a: ([], []))
    r = Registry.create(bridge_home)
    await r.start()
    try:
        handle = await r.dispatch_task(channel, "demo", str(tmp_path), metadata={"agent": channel})
        tid = handle["task_id"]
        event = await r.wait_next_event(7)
        assert event["task_id"] == tid
        item = r.tasks[tid]
        assert receipt_path(tid, bridge_home).exists()
        assert not r._adapters[item.session_id]._procs
        return event, item
    finally:
        await r.stop()


async def test_toolkit_quota_unknown_dispatch_and_readonly_trace(bridge_home, tmp_path, monkeypatch):
    from agent_bridge.adapters.codex import CodexAdapter

    def forbidden(*a):
        raise AssertionError("readonly must not snapshot")

    async def fake_error(self, session, task):
        assert task.readonly
        return TurnResult(stop_reason="error", error="429 quota resets in 1h30m4s")

    r = Registry.create(bridge_home)
    await r.start()
    try:
        monkeypatch.setattr(CodexAdapter, "run_turn", fake_error)
        monkeypatch.setattr("agent_bridge.registry.snapshot_workspace", forbidden)
        monkeypatch.setattr("agent_bridge.registry.merge_files_changed", forbidden)
        result = await r.dispatch_ticket(
            "codex", "demo", str(tmp_path), effort="xhigh", readonly=True, metadata={"dm": "alice"}
        )
        assert result["status"] == "failed" and result["failure"]["retry_after_sec"] == 5404
        assert result["metadata"] == {"dm": "alice"}
        assert result["effort"] == "xhigh"
        assert result["files_changed_state"] == "unavailable"
        assert result["readonly"] is True
        with pytest.raises(ValueError):
            await r.dispatch_task("fake", "demo", str(tmp_path), readonly=True)
    finally:
        await r.stop()


@pytest.mark.parametrize("data", [b"x" * 6, b"9876543210"])
def test_legacy_previews_only_when_artifact_preserved(data):
    from agent_bridge.registry import Registry

    t = Task(
        task_id="task_zero", agent="fake", session_id="sess_a", message="demo", cwd=".", result_text=data.decode() * 300
    )
    assert Registry._state_task_row(t)["result_text"] == t.result_text
    t.result_stored = True
    assert len(Registry._state_task_row(t)["result_text"]) == 512


def test_snapshot_skips_engine_cache(tmp_path):
    from agent_bridge.workspace import snapshot_workspace

    for name in ("Library", "Temp", "Obj", "Logs", "UserSettings", "MemoryCaptures", "Assets"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "test.cs").write_text("test")
    assert list(snapshot_workspace(tmp_path)) == ["Assets/test.cs"]


def test_pid_log_purge_preserves_young_and_foreign_names(tmp_path, monkeypatch):
    import logging

    from agent_bridge.logging_setup import setup_logging
    from agent_bridge.paths import log_path

    fake_root = logging.Logger("scope")
    monkeypatch.setattr(logging, "getLogger", lambda *a: fake_root)
    now = time.time()
    folder = log_path(tmp_path).parent
    for filename, days in (("bridge-ancient.log", 15), ("bridge-young.log", 13), ("unrelated.log", 18)):
        f = folder / filename
        f.write_text("synthetic")
        os.utime(f, (now - days * 86400, now - days * 86400))
    try:
        setup_logging(tmp_path)
        assert not (folder / "bridge-ancient.log").exists()
        assert (folder / "bridge-young.log").exists() and (folder / "unrelated.log").exists()
    finally:
        for h in fake_root.handlers:
            h.close()


async def test_binding_acquisition_no_loop_block(bridge_home, tmp_path, monkeypatch):
    from contextlib import AsyncExitStack, contextmanager
    from types import SimpleNamespace

    from agent_bridge import agy_slots as mod

    events = []

    @contextmanager
    def slow_entry(*args, **kwargs):
        time.sleep(0.15)
        events.append("entered")
        try:
            yield {}
        finally:
            events.append("left")

    monkeypatch.setattr(mod, "slot_admission", slow_entry)
    async with AsyncExitStack() as holder:
        future = asyncio.create_task(
            mod.admit_slot_turn(holder, bridge_home, SimpleNamespace(project_id="fixture"), tmp_path)
        )
        await asyncio.sleep(0.025)
        assert not events
        await future
        assert events == ["entered"]
    assert events == ["entered", "left"]


async def test_isolated_concurrent_adopted_acks_are_atomic(bridge_home, tmp_path):
    import subprocess
    import sys

    r = Registry.create(bridge_home)
    await r.start()
    try:
        started = await r.dispatch_task("fake", "demo", str(tmp_path), metadata={"scope": "fixture"})
        tid = started["task_id"]
        await r.wait_task(tid)
        earlier = r._own_rows()

        async def remote():
            program = (
                "import sys,asyncio,json\n"
                "from pathlib import Path\n"
                "from agent_bridge.registry import Registry\n"
                "r=Registry.create(Path(sys.argv[1]))\n"
                "print(json.dumps(asyncio.run(r.ack_task(sys.argv[2]))))\n"
            )
            return await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "-c", program, str(bridge_home), tid],
                capture_output=True,
                encoding="utf-8",
                timeout=30,
                check=True,
            )

        first, second = await asyncio.gather(remote(), remote())
        a, b = json.loads(first.stdout), json.loads(second.stdout)
        assert {a["already_acked"], b["already_acked"]} == {True, False}
        assert a["acked_at"] == b["acked_at"]
        await asyncio.to_thread(r._write_state, earlier)
        assert (await r.check_task(tid))["acked"] is True
        assert (await r.list_active_tasks())["tasks"] == []
    finally:
        await r.stop()


async def test_deliver_after_commit_only(bridge_home, tmp_path, monkeypatch):
    import threading

    gate = threading.Event()
    entered = threading.Event()
    hold = asyncio.Event()
    r = Registry.create(bridge_home)
    await r.start()
    write = r._write_state
    try:

        def checkpoint(rows):
            if rows["tasks"] and rows["tasks"][0]["settled"]:
                entered.set()
                assert gate.wait(4)
            write(rows)

        async def short(self, session, task):
            await hold.wait()
            return TurnResult(text="ok")

        monkeypatch.setattr(r, "_write_state", checkpoint)
        monkeypatch.setattr(FakeAdapter, "run_turn", short)
        event = r._any_done_event
        dispatched = await r.dispatch_task("fake", "demo", str(tmp_path))
        tid = dispatched["task_id"]
        watcher = asyncio.create_task(r.wait_next_event(4))
        hold.set()
        assert await asyncio.to_thread(entered.wait, 2)
        await asyncio.sleep(0.05)
        assert not event.is_set() and not watcher.done()
        pending = await r.get_result(tid)
        assert not pending["result_complete"] and not pending.get("result_sha256")
        assert pending.get("result_bytes") is None
        gate.set()
        done = await watcher
        completed = await r.get_result(tid)
        assert completed["result_integrity"] == "verified" and completed["result_bytes"] == 2
        assert event.is_set() and done["task_id"] == tid
        await r.ack_task(tid)
        r.save()
        assert await r.flush_state()
        assert not r._any_done_event.is_set()
    finally:
        gate.set()
        hold.set()
        await r.stop()


async def test_own_inbox_and_current_agent_only(bridge_home, tmp_path):
    import shutil

    r = Registry.create(bridge_home)
    await r.start()
    try:
        issued = await r.dispatch_task("fake", "hello", str(tmp_path), metadata={"route": "demo"})
        tid = issued["task_id"]
        await r.wait_task(tid)
        copy = tmp_path / "sibling-home"
        copy.mkdir()
        shutil.copyfile(state_path(bridge_home), state_path(copy))
        isolated = Registry.create(copy)
        assert (await isolated.list_active_tasks())["tasks"] == []
        with pytest.raises(KeyError):
            await isolated.ack_task(tid)
        assert (await r.wait_next_event(1, "fake"))["task_id"] == tid
        assert not (await r.ack_task(tid))["already_acked"]
        assert (await r.get_result(tid))["acked"] is True
    finally:
        await r.stop()


async def test_request_envelope_is_canonical_and_bound(bridge_home, tmp_path):
    import uuid

    r = Registry.create(bridge_home)
    await r.start()
    try:
        options = dict(agent="fake", message="fixture", cwd=str(tmp_path), request_id=str(uuid.uuid4()))
        original = await r.dispatch_task(**options, metadata={"A": "1", "B": "2"})
        replay = await r.dispatch_task(**options, metadata={"B": "2", "A": "1"})
        assert replay["reused"] and replay["task_id"] == original["task_id"]
        with pytest.raises(ValueError, match="request_id"):
            await r.dispatch_task(**options, metadata={"A": "2", "B": "1"})
        assert len(r.tasks) == 1
        assert (await r.wait_task(original["task_id"]))["metadata"] == {"A": "1", "B": "2"}
    finally:
        await r.stop()


async def test_nonretryable_crash_after_stream_uses_verification(bridge_home, tmp_path, monkeypatch):
    from agent_bridge.adapters.codex import CodexAdapter

    async def worker(self, session, task):
        task.last_active_step = "stream"
        task.last_tool = "command_execution"
        raise OSError("worker gone")

    monkeypatch.setattr(CodexAdapter, "run_turn", worker)
    r = Registry.create(bridge_home)
    await r.start()
    try:
        sent = await r.dispatch_task("codex", "synthetic", str(tmp_path), readonly=True)
        event = await r.wait_next_event(3)
        assert event["task_id"] == sent["task_id"]
        assert event["status"] == "failed" and event["stop_reason"] == "needs_verification"
        assert event["last_tool"] == "command_execution"
    finally:
        await r.stop()


def test_real_lock_contention(bridge_home):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from agent_bridge.persist import file_lock

    r = Registry.create(bridge_home)
    own = r._own_rows()
    held = threading.Event()
    path = state_path(bridge_home)
    with ThreadPoolExecutor() as pool:
        with file_lock(path.with_name(path.name + ".lock")):

            def launch():
                held.set()
                r._write_state(own)

            write = pool.submit(launch)
            assert held.wait(1)
            time.sleep(0.1)
            assert not write.done()
        write.result(timeout=4)
    assert json.loads(path.read_text(encoding="utf8"))["tasks"] == []


@pytest.mark.parametrize("flag", [True, False])
def test_cli_support_and_gateway_adapter_wire(bridge_home, tmp_path, monkeypatch, flag, caplog):
    from agent_bridge.adapters.codex import CodexAdapter
    from agent_bridge.config import AgentConfig

    config = tmp_path / "gateway.toml"
    config.write_text(
        'openai_base_url="http://127.0.0.1:7100/v1"\nmodel_catalog_json="models.json"\nservice_tier="fast"\nextra="not_forwarded"',
        encoding="utf8",
    )
    caplog.set_level("WARNING")
    agent = AgentConfig(
        name="codex",
        protocol="codex",
        command=["codex"],
        codex_gateway_passthrough=flag,
        codex_gateway_path=config,
        session_meta={"yolo": True},
    )
    adapter = CodexAdapter(agent, bridge_home)
    monkeypatch.setattr(adapter, "_base_cmd", lambda *a: ["fixture.exe"])
    monkeypatch.setattr("agent_bridge.adapters.codex.exec_supports", lambda cmd, key: flag or key == "--sandbox")
    session = Session(session_id="sess_a", agent="codex", cwd=str(tmp_path), native_session_id=CODEX_THREAD)
    task = Task(
        task_id="task_b",
        session_id="sess_a",
        agent="codex",
        message="x",
        cwd=str(tmp_path),
        readonly=True,
        effort="xhigh",
    )
    command = adapter._build_cmd(session, task)
    assert "--no-subagents" not in command and "--subagents" not in command
    assert ("agents.enabled=false" in command) == flag
    assert ("features.multi_agent_v2=false" in command) == flag
    assert any(x.startswith("openai_base_url=") for x in command) == flag
    assert not any("extra" in x or "not_forwarded" in x for x in command)
    assert "--yolo" not in command and "read-only" in command and "--ignore-user-config" in command
    assert command[-3:] == ["resume", CODEX_THREAD, "-"]
    assert ("lacks --no-subagents" in caplog.text) != flag
    monkeypatch.setattr("agent_bridge.adapters.codex.exec_supports", lambda *a: False)
    with pytest.raises(ValueError):
        adapter._build_cmd(session, task)


async def test_dsh_atomic_handoff_has_no_half_file(tmp_path, monkeypatch):
    from agent_bridge import dsh_home as dsh
    from agent_bridge.persist import atomic_write_text

    bundled = tmp_path / "sample.yml"
    node = tmp_path / "synthetic-acp"
    node.mkdir()
    dest = node / "dsh-acp.cordis.yml"
    bundled.write_text("name: fixture", encoding="utf8")
    dest.write_text("name: old", encoding="utf8")
    monkeypatch.setattr(dsh, "bundled_dsh_cordis", lambda: bundled)
    monkeypatch.setattr(dsh, "launch_prefix_for_command", lambda _: node)

    def fail(*args):
        raise PermissionError("controlled write denial")

    monkeypatch.setattr(dsh, "atomic_write_text", fail)
    assert dsh.dsh_cordis_for_launch([]) == bundled
    assert dest.read_text(encoding="utf8") == "name: old"
    monkeypatch.setattr(dsh, "atomic_write_text", atomic_write_text)
    results = await asyncio.gather(*(asyncio.to_thread(dsh.dsh_cordis_for_launch, []) for n in range(6)))
    assert dest in results and all(p in {dest, bundled} for p in results)
    assert dest.read_text(encoding="utf8") == "name: fixture"


async def test_no_republish_on_stale_save_or_cancel_after_ack(bridge_home, tmp_path):
    r = Registry.create(bridge_home)
    await r.start()
    try:
        sent = await r.dispatch_task("fake", "pass", str(tmp_path), metadata={"route": "mine"})
        tid = sent["task_id"]
        await r.wait_task(tid)
        row = r._own_rows()
        task = r.tasks[tid]
        completed = task.result_text
        reached = r._any_done_event
        await r.ack_task(tid)
        row["tasks"][0].update(status="running", result_text="late", metadata={"route": "wrong"})
        await asyncio.to_thread(r._write_state, row)
        # A duplicate scheduled callback and a late cancellation cannot even
        # enter the adapter or change the already-signed in-memory row.
        await r._run_task(tid)
        r._mark_task_cancelled(task, r.sessions[task.session_id])
        snapshot = await r.cancel_task(tid)
        assert snapshot["status"] == "completed"
        disk = json.loads(state_path(bridge_home).read_text(encoding="utf8"))["tasks"][0]
        assert disk["status"] == "completed" and disk["acked"]
        assert disk["metadata"] == {"route": "mine"} and disk["result_text"] == completed[-512:]
        assert (await r.list_active_tasks())["tasks"] == []
        assert not reached.is_set()
    finally:
        await r.stop()


async def test_checkpoint_recovery_keeps_tool_and_does_not_rerun(bridge_home, tmp_path, monkeypatch):
    called = 0
    gate = asyncio.Event()
    happened = asyncio.Event()

    async def worker(self, session, task):
        nonlocal called
        called += 1
        watch = ToolWatch(task)
        watch.completed("run_command", {"cmd": "do not repeat"}, False)
        happened.set()
        await gate.wait()
        return TurnResult(text="ok")

    monkeypatch.setattr(FakeAdapter, "run_turn", worker)
    r = Registry.create(bridge_home)
    await r.start()
    try:
        await r.dispatch_task("fake", "control", str(tmp_path), metadata={"slot": "a"})
        await asyncio.wait_for(happened.wait(), timeout=3)
        assert await r.flush_state()
        disk = json.loads(state_path(bridge_home).read_text(encoding="utf8"))
        crashed = tmp_path / "restarted"
        crashed.mkdir()
        for row in [*disk["sessions"], *disk["tasks"]]:
            row.update(owner_pid=None, owner_create_time=None)
        disk["tasks"][0].pop("inbox_home", None)
        state_path(crashed).write_text(json.dumps(disk), encoding="utf8")
        recovered = Registry.create(crashed)
        await recovered.start()
        try:
            ev = await recovered.wait_next_event(2)
            assert ev["stop_reason"] == "needs_verification"
            assert ev["last_tool"] == "run_command" and ev["last_active_step"] == "tool 1"
            assert called == 1
        finally:
            await recovered.stop()
    finally:
        gate.set()
        await r.stop()


async def test_ack_rejects_disabled_and_stale_envelopes(bridge_home, tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from agent_bridge.models import iso

    r = Registry.create(bridge_home)
    await r.start()
    try:
        posted = await r.dispatch_task("fake", "payload", str(tmp_path), metadata={"job": "mine"})
        tid = posted["task_id"]
        await r.wait_task(tid)
        data = json.loads(state_path(bridge_home).read_text(encoding="utf8"))
        task = data["tasks"][0]
        task.update(created_at=(datetime.now(UTC) - timedelta(days=90)).isoformat())
        data["tasks"].append(dict(task, task_id="task_other", agent="disabled", created_at=iso()))
        state_path(bridge_home).write_text(json.dumps(data), encoding="utf8")
        reader = Registry.create(bridge_home)
        assert not (await reader.list_active_tasks())["tasks"]
        with pytest.raises(KeyError):
            await reader.ack_task("task_other")
    finally:
        await r.stop()


def test_event_saturation_capability_detection(tmp_path, monkeypatch):
    from agent_bridge import codex_exec

    launcher = tmp_path / "stub.exe"
    launcher.write_text("fixture", encoding="utf8")

    def simulate(argv):
        assert argv[-1] in {"--version", "--help"}
        if "--version" in argv:
            return "codex-cli 1.0"
        return " ".join([*codex_exec.REQUIRED_EXEC_FLAGS, "--no-subagents", "--sandbox"])

    monkeypatch.setattr(codex_exec, "_run_text", simulate)
    assert codex_exec.codex_command_problem([str(launcher)]) is None
    assert codex_exec.exec_supports([str(launcher)], "--no-subagents")
    with pytest.raises(ValueError, match="readonly"):
        build_codex_exec_argv(["codex", "--yolo"], cwd=str(tmp_path), readonly=True)


def test_exact_version_and_effort():
    from agent_bridge import __version__
    from agent_bridge.models import normalize_effort

    assert __version__ == "0.2.0"
    assert normalize_effort("xhigh", agent="codex", allow_xhigh=True) == "xhigh"


@pytest.mark.parametrize(
    "malformed",
    [
        "--yolo",
        "-",
        "",
        " ",
        " --last",
        "bad\x00id",
        "synthetic-thread",
        "resume",
        "123456789abc-7def-8123-010000000000",
        "12345678-9abc7-def-8123-010000000000",
        "12345678-9abc-7def-8123-01000000000g",
        "12345678-9abc-7def-8123-010000000000\n",
        "{123456789abc7def8123010000000000}",
        "URN:UUID:12345678-9abc-7def-8123-010000000000",
        "urn:uuid:123456789abc7def8123010000000000",
        "\uff192345678-9abc-7def-8123-010000000000",
    ],
)
def test_invalid_resume_id_never_starts_a_new_thread(malformed):
    with pytest.raises(ValueError, match="resume"):
        build_codex_exec_argv(["codex"], cwd=".", resume_id=malformed, readonly=True, no_subagents=True)


@pytest.mark.parametrize(
    "thread",
    [
        "00000000-0000-0000-0000-000000000000",
        "12345678-9ABC-7DEF-8123-010000000000",
        "00000000000040008000010000000000",
        "{12345678-9abc-7def-8123-010000000000}",
        "urn:uuid:ffffffff-ffff-ffff-ffff-ffffffffffff",
    ],
)
def test_codex_resume_keeps_uuid_spelling_without_version_filter(thread):
    argv = build_codex_exec_argv(["codex"], cwd=".", resume_id=thread, readonly=True, no_subagents=True)
    assert argv[-3:] == ["resume", thread, "-"]


def test_resume_disables_subagents_after_write_mode_overrides():
    overrides = ["agents.enabled=true", "features.multi_agent_v2=true"]
    argv = build_codex_exec_argv(
        ["codex"], cwd=".", resume_id=CODEX_THREAD, no_subagents=True, config_overrides=overrides
    )
    assert argv[-7:] == [
        "-c",
        "agents.enabled=false",
        "-c",
        "features.multi_agent_v2=false",
        "resume",
        CODEX_THREAD,
        "-",
    ]
    assert all(argv.index(value) < len(argv) - 7 for value in overrides)


@pytest.mark.parametrize("flag", ["--subagents", "--no-subagents"])
def test_resume_rejects_fresh_only_flags_in_launcher(flag):
    with pytest.raises(ValueError, match="resume"):
        build_codex_exec_argv(["codex", flag], cwd=".", resume_id=CODEX_THREAD, no_subagents=True)


async def test_admission_cancellation_late_release(bridge_home, tmp_path, monkeypatch):
    import threading
    from contextlib import AsyncExitStack, contextmanager
    from types import SimpleNamespace

    from agent_bridge import agy_slots

    held = threading.Event()
    proceed = threading.Event()
    state = []

    @contextmanager
    def delayed_entry(*args, **kwargs):
        held.set()
        assert proceed.wait(2)
        try:
            state.append("entered")
            yield {}
        finally:
            state.append("released")

    monkeypatch.setattr(agy_slots, "slot_admission", delayed_entry)
    async with AsyncExitStack() as guard:
        ws = asyncio.create_task(
            agy_slots.admit_slot_turn(guard, bridge_home, SimpleNamespace(project_id="test"), tmp_path)
        )
        assert await asyncio.to_thread(held.wait, 1)
        ws.cancel()
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await ws
    assert state == ["entered", "released"]


async def test_persisted_inbox_can_resume_after_durable_failure(bridge_home, tmp_path, monkeypatch):

    r = Registry.create(bridge_home)
    await r.start()
    hold = asyncio.Event()

    async def run(self, session, task):
        await hold.wait()
        return TurnResult(text="only copy")

    monkeypatch.setattr(FakeAdapter, "run_turn", run)
    orig = r._write_state

    def fail(own):
        if any(row.get("settled") for row in own["tasks"]):
            raise OSError("controlled storage interruption")
        orig(own)

    try:
        monkeypatch.setattr(r, "_write_state", fail)
        item = await r.dispatch_task("fake", "hello", str(tmp_path), metadata={"ticket_id": "A"})
        hold.set()
        terminal = await r.wait_task(item["task_id"])
        assert terminal["persisted"] is False
        assert (await r.wait_next_event(1))["event"] == "timeout"
        with pytest.raises(RuntimeError):
            await r.ack_task(item["task_id"])
        monkeypatch.setattr(r, "_write_state", orig)
        assert await r.flush_state()
        done = await r.wait_next_event(2)
        assert done["task_id"] == item["task_id"] and done["status"] == "completed"
        assert (await r.ack_task(item["task_id"]))["already_acked"] is False
    finally:
        hold.set()
        await r.stop()


async def test_ack_on_peer_keeps_foreign_session_live(bridge_home, tmp_path):
    recent = Registry.create(bridge_home)
    await recent.start()
    try:
        sent = await recent.dispatch_task("fake", "metadata", str(tmp_path), metadata={"ticket_id": "x"})
        await recent.wait_task(sent["task_id"])
        task = recent.tasks[sent["task_id"]]
        assert task.metadata == {"ticket_id": "x"}
        peer = Registry.create(bridge_home)
        assert (await peer.wait_next_event(2))["task_id"] == sent["task_id"]
        response = await peer.ack_task(sent["task_id"], end_session=True)
        assert not response["session_ended"]
        assert (await recent.wait_task(sent["task_id"]))["acked"] is True
        assert (await recent.check_task(sent["task_id"]))["acked_at"] == response["acked_at"]
    finally:
        await recent.stop()


def test_progress_manifest_no_real_permissions(tmp_path):
    command = ["codex"]
    cwd = tmp_path.as_posix()
    for flag in ["--yolo", "--approve-for-me", "--sandbox=workspace-write", "--config"]:
        with pytest.raises(ValueError, match="readonly"):
            build_codex_exec_argv([*command, flag], cwd=cwd, readonly=True)
    config = tmp_path / "bad.toml"
    config.write_text('openai_base_url="http://private:synthetic@invalid.invalid"\n', encoding="utf8")
    with pytest.raises(ValueError, match="gateway URL") as error:
        gateway_overrides(config)
    assert "private" not in str(error.value) and "synthetic" not in str(error.value)


@pytest.mark.parametrize("channel", ["antigravity", "codex"])
@pytest.mark.parametrize(
    "frame",
    ["started", "truncated", "command_first", "sorted", "reversed", "nested", "quoted", "rejected", "confirmed"],
)
@pytest.mark.parametrize("diagnostic", [False, True])
async def test_headerless_tool_interrupt_is_uncertain(bridge_home, tmp_path, monkeypatch, channel, frame, diagnostic):
    if channel == "codex":
        started = {"type": "item.started", "item": {"type": "command_execution", "id": "i", "command": "demo_marker"}}
        failure = {"type": "turn.failed", "error": {"message": "fixture failure"}}
    else:
        started = {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "step_id": "i",
                "tool_info": {"name": "demo", "status": "running", "parameters": {"x": "demo_marker"}},
            },
        }
        failure = {"event": "result", "result": {"status": "ERROR", "error": "fixture failure"}}
    stream = json.dumps(started)
    if frame == "command_first":
        if channel == "codex":
            started["item"] = {"command": "demo_marker", "type": "command_execution", "id": "i"}
        else:
            step = started["step_update"]
            step["tool_info"] = {"parameters": {"x": "demo_marker"}, "name": "demo", "status": "running"}
        stream = json.dumps(started)[:-1]
    if frame == "sorted":
        stream = json.dumps(started, sort_keys=True)[:-1]
    if frame == "reversed":
        stream = json.dumps(dict(reversed(list(started.items()))))[:-1]
    if frame in {"quoted", "nested"}:
        decoy = json.dumps(started) if frame == "quoted" else started
        if channel == "codex":
            sample = {
                "type": "item.started",
                "item": {"type": "agent_message", "arguments": decoy, "input": "demo_marker"},
            }
        else:
            sample = {"event": "step_update", "step_update": {"step_type": "agent_response", "parameters": decoy}}
        stream = json.dumps(sample)[:-1]
    if frame == "truncated":
        stream = stream[:-4]
    if frame == "rejected":
        stream = ""
    if frame == "confirmed":
        stream += "\n" + json.dumps(failure)
    fixture = tmp_path / "emit.py"
    fixture.write_text(
        "import sys\nsys.stdin.readline()\n"
        + f"sys.stdout.write({stream!r})\nsys.stdout.flush()\n"
        + ("print('fixture refused',file=sys.stderr)\n" if diagnostic else "")
        + "sys.exit(7)\n",
        encoding="utf8",
    )
    event, task = await _adapter_fixture(bridge_home, tmp_path, monkeypatch, channel, fixture)
    assert task.status == TaskStatus.failed
    if frame in {"started", "truncated", "command_first", "sorted", "reversed"}:
        assert event["stop_reason"] == "needs_verification"
        assert event["last_tool"] and event["last_active_step"] == "tool 1 started"
        assert "demo_marker" not in str(event)
        if frame != "started":
            assert event["last_tool"] == ("demo" if channel == "antigravity" else "command_execution")
    elif frame == "confirmed" or diagnostic:
        assert event["stop_reason"] == "error"
    else:
        assert event["stop_reason"] == "needs_verification"
    if frame in {"nested", "quoted", "rejected"}:
        assert event["last_tool"] is None
    if frame in {"truncated", "command_first", "sorted", "reversed", "nested", "quoted"}:
        from agent_bridge.paths import transcript_path

        trace = transcript_path(task.session_id, bridge_home).read_text(encoding="utf8")
        assert "demo_marker" not in trace and "demo_marker" not in str(task.warnings)


@pytest.mark.parametrize("servers,failed,limit", [(3, False, None), (1, False, 12), (2, False, 12), (3, True, 8)])
async def test_codex_mcp_signature_includes_server(bridge_home, tmp_path, monkeypatch, servers, failed, limit):
    events = []
    for n in range(12):
        item = {
            "type": "mcp_tool_call",
            "id": str(n),
            "server": f"fixture-{n % servers}",
            "tool": "list_active_tasks",
            "arguments": {"marker": "secret_fixture"},
            "status": "failed" if failed else "completed",
        }
        events.append({"type": "item.completed", "item": item})
    events.append({"type": "turn.completed"})
    fixture = tmp_path / "mcp.py"
    fixture.write_text(
        "import sys,json\nsys.stdin.readline()\n" + f"for obj in {events!r}: print(json.dumps(obj),flush=True)\n",
        encoding="utf8",
    )
    event, task = await _adapter_fixture(bridge_home, tmp_path, monkeypatch, "codex", fixture)
    if limit is None:
        assert task.status == TaskStatus.completed and task.last_active_step == "tool 12"
    else:
        assert event["stop_reason"] == "tool_loop_aborted" and task.last_active_step == f"tool {limit}"
        assert "secret_fixture" not in str(task.warnings) and "fixture-" not in str(task.warnings)
        assert ("alternating" in task.error) == (servers == 2)
