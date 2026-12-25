"""Synthetic Codex JSONL over real stdio, with the normal registry and durable inbox."""

from __future__ import annotations

import json
import sys

import pytest

from agent_bridge.adapters.codex import CodexAdapter
from agent_bridge.codex_exec import CodexTurnState, apply_codex_event, finalize_codex_turn
from agent_bridge.paths import receipt_path, result_path, state_path
from agent_bridge.registry import Registry
from agent_bridge.transcript import read_events

THREAD_A = "12345678-9abc-7def-8123-010000000000"
THREAD_B = "12345678-9abc-7def-8123-010000000001"


def item(kind, key, **fields):
    return {"type": "item.completed", "item": {"type": kind, "id": key, **fields}}


def start(key):
    return {"type": "item.started", "item": {"id": key, "type": "command_execution", "status": "in_progress"}}


def done(key="a", code=0, **fields):
    return item(
        "command_execution",
        key,
        exit_code=code,
        command=fields.pop("command", "demo tool-private"),
        **{"aggregated_output": "tool-private", **fields},
    )


def message(text):
    return item("agent_message", "m", text=text)


OK = {"type": "turn.completed"}
FAIL = {"type": "turn.failed", "error": {"message": "fixture failed"}}
ANSWER = [message("first"), message("second")]
OK_BODY = "second"
PARTIAL = "first\n\nsecond"
VERIFY = "needs_verification"


@pytest.mark.parametrize(
    "frames, risk",
    [
        ([start("1"), start("2"), done("1"), done("2")], None),
        ([start("1"), start("2"), done("2"), done("1")], None),
        ([start("1"), start("2"), done("2")], "did not close"),
        ([start("a"), done("b")], "did not close"),
        ([start("a"), done(), done()], "after completion"),
        ([start("a"), start("a"), done()], "repeated command"),
        ([start("a"), item("agent_message", "a", text="unrelated")], "did not close"),
        ([start("a"), done("a", -1, status="failed")], "launch"),
        ([done(code=None, status="failed")], "execution not confirmed"),
        ([done(code=0, status="failed")], "inconsistent command"),
        ([done(code=37, status="completed")], "inconsistent command"),
        ([done(code=None, status="completed")], "execution not confirmed"),
        ([start("a"), done("b", -1)], "execution not confirmed"),
        ([done(status="in_progress")], "inconsistent command"),
        ([done(status="declined")], "execution not confirmed"),
        ([done(error={"message": "tool-private"})], "execution not confirmed"),
        ([done(code=False)], "execution not confirmed"),
        ([done("")], "missing item id"),
        ([OK, done()], "after terminal"),
        ([OK, start("late")], "after terminal"),
        (
            [
                {
                    "type": "item.started",
                    "item": {"type": "command_execution", "id": "x", "status": "failed", "exit_code": 1},
                },
                done("x"),
            ],
            "terminal outcome",
        ),
    ],
)
def test_commands_close_by_item_id(frames, risk):
    state = CodexTurnState()
    for row in [*frames, message("answer"), OK]:
        apply_codex_event(state, row)
    stop, error, warnings = finalize_codex_turn(state)
    assert stop == (VERIFY if risk else "end_turn")
    assert bool(error) == bool(risk)
    if risk:
        assert risk in str(warnings)
    assert "tool-private" not in str((error, warnings))


@pytest.mark.parametrize(
    "frames, expected",
    [
        ([done("a", 1, status="failed")], (1, 1, 1)),
        ([done("a", 37, status="failed"), done("b")], (2, 1, 0)),
        ([done("a", 0, status="completed", aggregated_output="approval request failed -1")], (1, 0, 0)),
    ],
)
def test_ordinary_exits_and_output_do_not_classify_delivery(frames, expected):
    state = CodexTurnState()
    for ev in [*frames, message("final"), OK]:
        apply_codex_event(state, ev)
    stop, err, ws = finalize_codex_turn(state)
    total, failed, last = expected
    assert (stop, err) == ("end_turn", None)
    assert ws == [f"Codex commands: total={total}, failed={failed}, pending=0, last_exit={last}"]


async def delivered(bridge_home, tmp_path, monkeypatch, frames, outer=0, limit=None):
    worker = tmp_path / "emit_codex.py"
    worker.write_text(
        "import sys\nsys.stdin.read()\n"
        + "".join(f"print({(row if isinstance(row, str) else json.dumps(row))!r},flush=True)\n" for row in frames)
        + f"sys.exit({outer})\n",
        encoding="utf8",
    )
    monkeypatch.setattr(CodexAdapter, "_build_cmd", lambda *args: [sys.executable, "-I", "-B", str(worker)])
    if limit is not None:
        monkeypatch.setattr("agent_bridge.adapters.codex.STDIO_LIMIT", limit)
    reg = Registry.create(bridge_home)
    await reg.start()
    try:
        dispatch = await reg.dispatch_task("codex", "test fixture", str(tmp_path), readonly=True, user_requested=True)
        tid = dispatch["task_id"]
        event = await reg.wait_next_event(10, "codex")
        assert event["event"] == "task_done" and event["task_id"] == tid
        full = await reg.get_result(tid)
        receipt = json.loads(receipt_path(tid, bridge_home).read_text(encoding="utf8"))
        assert result_path(tid, bridge_home).read_text(encoding="utf8") == full["result_text"]
        assert receipt["warnings"] == full["warnings"]
        assert receipt["result_preview"] == event["result_preview"] == full["result_text"][-512:]
        assert event["warnings"] == full["warnings"][-3:]
        assert receipt["result_chars"] == len(full["result_text"])
        for row in (event, receipt):
            assert (row["status"], row["stop_reason"], row["error"]) == (
                full["status"],
                full["stop_reason"],
                full["error"],
            )
        assert full["result_complete"] and full["result_source"] == "artifact"
        assert "tool-private" not in str((event, full, receipt))
        assert not reg._adapters[full["session_id"]]._procs
        await reg.ack_task(tid)
        assert (await reg.get_result(tid))["acked"]
    finally:
        await reg.stop()
    stored = json.loads(state_path(bridge_home).read_text(encoding="utf8"))
    disk = next(row for row in stored["tasks"] if row["task_id"] == tid)
    assert disk["stop_reason"] == full["stop_reason"] and disk["status"] == full["status"]
    assert "tool-private" not in str(disk)
    return full


@pytest.mark.parametrize(
    "tool, tail, outer, stop, body, notice",
    [
        ([start("a"), done()], [OK], 0, "end_turn", OK_BODY, "failed=0"),
        ([start("a"), done(code=37, status="failed")], [OK], 0, "end_turn", OK_BODY, "last_exit=37"),
        ([done(code=1), done("b")], [OK], 0, "end_turn", OK_BODY, "failed=1, pending=0, last_exit=0"),
        ([start("a")], [OK], 0, VERIFY, PARTIAL, "did not close"),
        ([start("a"), done(code=-1, status="failed")], [OK], 0, VERIFY, PARTIAL, "execution not confirmed"),
        (
            [done(code=None, status="failed", error={"message": "tool-private"})],
            [OK],
            0,
            VERIFY,
            PARTIAL,
            "execution not confirmed",
        ),
        ([done()], [], 0, VERIFY, PARTIAL, "Partial Codex response"),
        ([done()], [FAIL], 1, "error", PARTIAL, "Partial Codex response"),
        ([done()], [OK, FAIL], 0, "error", PARTIAL, "Conflicting"),
        ([done()], [FAIL, OK], 0, "error", PARTIAL, "Conflicting"),
        ([done()], [OK], 31, VERIFY, PARTIAL, "code 31"),
        ([done()], [OK, OK], 0, VERIFY, PARTIAL, "after terminal"),
        ([done()], ['{"type":"item.completed","item":{"type":"command_execution",'], 0, VERIFY, PARTIAL, "truncated"),
        (
            [done()],
            ['{"type":"item.completed","item":{"type":"command_execution",', OK],
            0,
            VERIFY,
            PARTIAL,
            "truncated",
        ),
        ([done()], [OK, '{"type":"item.started"'], 0, VERIFY, PARTIAL, "truncated"),
    ],
)
async def test_codex_inbox_terminal_evidence(bridge_home, tmp_path, monkeypatch, tool, tail, outer, stop, body, notice):
    frames = [{"type": "thread.started", "thread_id": THREAD_A}, {"type": "turn.started"}, *tool, *ANSWER, *tail]
    result = await delivered(bridge_home, tmp_path, monkeypatch, frames, outer)
    assert result["stop_reason"] == stop
    assert result["status"] == ("completed" if stop == "end_turn" else "failed")
    assert result["result_text"] == body
    assert notice in str(result["warnings"])
    if stop != "end_turn":
        assert result["error"] and "Partial Codex response" in str(result["warnings"])


async def test_adapter_preserves_partial_body_on_stream_limit(bridge_home, tmp_path, monkeypatch):
    data = [*ANSWER, done(aggregated_output="tool-private" * 1000), OK]
    rec = await delivered(bridge_home, tmp_path, monkeypatch, data, limit=1024)
    assert rec["status"] == "failed" and rec["stop_reason"] == VERIFY
    assert rec["result_text"] == PARTIAL
    assert "stream limit" in str(rec["warnings"])
    assert "tool-private" not in rec["result_text"]


@pytest.mark.parametrize("observation", ["display", "tool", "opaque"])
async def test_display_limit_output_clip_and_invisible_short_result(bridge_home, tmp_path, monkeypatch, observation):
    # This validates delivery metadata, not the model's claims. No semantic
    # completeness oracle exists for unflagged, well-formed zero-exit data.
    values = {"display": "X" * 4300, "tool": "sample", "opaque": "no expected tail visible"}
    tool = done(aggregated_output=values[observation], output_truncated=observation == "tool")
    answer = "completed"
    res = await delivered(bridge_home, tmp_path, monkeypatch, [tool, message(answer), OK])
    assert res["result_text"] == answer and res["status"] == "completed"
    assert ("truncated command output" in str(res["warnings"])) == (observation == "tool")


@pytest.mark.parametrize("files", [True, False])
async def test_empty_body_with_and_without_file_delivery(bridge_home, tmp_path, monkeypatch, files):
    changes = [item("file_change", "p", changes=[{"path": "tested.txt", "kind": "add"}])] if files else []
    res = await delivered(bridge_home, tmp_path, monkeypatch, [*changes, OK])
    assert res["status"] == "completed"
    if files:
        # Read-only dispatch skips the registry's workspace scans. The worker's
        # file-only handoff must still be parsed even without agent text.
        turn = CodexTurnState()
        apply_codex_event(turn, changes[0])
        assert turn.files == {"tested.txt"}
    assert res["result_text"] == ""
    assert "without a final agent message" in str(res["warnings"])
    assert not any("commands:" in s for s in res["warnings"])


@pytest.mark.parametrize("flag", ["truncated", "output_truncated"])
def test_structured_tool_clipping_without_protocol_damage(flag):
    state = CodexTurnState()
    for ev in [done(**{flag: True}), message("ok"), OK]:
        apply_codex_event(state, ev)
    stop, err, warnings = finalize_codex_turn(state)
    assert stop == "end_turn" and err is None
    assert "truncated command output" in str(warnings)


async def test_empty_final_is_not_an_earlier_success_message(bridge_home, tmp_path, monkeypatch):
    result = await delivered(bridge_home, tmp_path, monkeypatch, [*ANSWER, message(""), OK])
    assert result["status"] == "completed" and result["result_text"] == ""
    assert "without a final agent message" in str(result["warnings"])


async def test_model_retry_keeps_delivery_without_scanning_body(bridge_home, tmp_path, monkeypatch):
    frames = [
        {"type": "error", "message": "temporary"},
        message("commentary"),
        message("approval request failed, return code -1"),
        OK,
    ]
    result = await delivered(bridge_home, tmp_path, monkeypatch, frames)
    assert result["result_text"] == "approval request failed, return code -1"
    assert result["warnings"] == ["temporary"]
    assert result["status"] == "completed"


@pytest.mark.parametrize("mode", ["wrong-shape", "agent", "command", "unknown-bytes", "junk-frame"])
async def test_loss_with_turn_completed_is_still_delivered_as_incomplete(bridge_home, tmp_path, monkeypatch, mode):
    lost = {
        "agent": '{"type":"item.completed","item":{"type":"agent_message","text":',
        "command": '{"type":"item.started","item":{"id":"1","type":"command_execution","command":"tool-private',
        "wrong-shape": "null",
        "unknown-bytes": "[",
        "junk-frame": '{"type":"item.completed","item":[]}',
    }
    result = await delivered(bridge_home, tmp_path, monkeypatch, [message("first"), lost[mode], message("second"), OK])
    assert result["status"] == "failed" and result["stop_reason"] == VERIFY and result["result_text"] == PARTIAL


@pytest.mark.parametrize(
    "failed, count, trips", [(True, 7, False), (True, 8, True), (False, 11, False), (False, 12, True)]
)
async def test_tool_guard_delivers_through_the_triggering_command(
    bridge_home, tmp_path, monkeypatch, failed, count, trips
):
    frames = [*ANSWER]
    for n in range(count):
        cmd = f"tool-private {n}" if failed else "tool-private identical"
        frames += [start(str(n)), done(str(n), int(failed), command=cmd, output_truncated=n == count - 1)]
    result = await delivered(bridge_home, tmp_path, monkeypatch, frames, outer=7)
    assert result["status"] == "failed" and result["result_text"] == PARTIAL
    assert result["stop_reason"] == ("tool_loop_aborted" if trips else VERIFY)
    warnings = result["warnings"]
    assert warnings[-3:] == [
        f"Codex commands: total={count}, failed={count if failed else 0}, pending=0, last_exit={int(failed)}",
        "Codex reported truncated command output; check the deliverable independently",
        "Partial Codex response: verify the work before retrying",
    ]
    if trips:
        assert result["error"] == ("8 consecutive tool errors" if failed else "12 identical tool calls")
        outcome = "failed" if failed else "completed"
        steps = [w for w in warnings if w.startswith("step ")]
        assert steps == [f"step {i} command_execution: {outcome}" for i in range(count - 2, count + 1)]


def test_cancellation_wins_over_guard_during_reaping():
    state = CodexTurnState()
    apply_codex_event(state, done(code=1))
    reason, error, _ = finalize_codex_turn(state, cancelled=True, loop_error="8 consecutive tool errors")
    assert (reason, error) == ("cancelled", None)


async def test_guard_does_not_invent_an_empty_partial(bridge_home, tmp_path, monkeypatch):
    result = await delivered(bridge_home, tmp_path, monkeypatch, [done(str(i), 1) for i in range(8)])
    assert result["stop_reason"] == "tool_loop_aborted" and result["result_text"] == ""
    assert not any("Partial Codex" in w for w in result["warnings"])
    assert "total=8, failed=8" in result["warnings"][-1]


@pytest.mark.parametrize("case", ["mixed_clip", "repaired", "denial"])
async def test_retry_keeps_command_evidence_in_three_warning_inbox(bridge_home, tmp_path, monkeypatch, case):
    retry = [f"temporary retry {i}" for i in range(3)]
    denied = case == "denial"
    clipped = case == "mixed_clip"
    frames = [*ANSWER, start("a"), done(code=-1 if denied else 1, output_truncated=clipped)]
    frames.extend({"type": "error", "message": note} for note in retry)
    if case == "repaired":
        frames.append(done("b"))
    result = await delivered(bridge_home, tmp_path, monkeypatch, [*frames, OK])
    assert result["stop_reason"] == (VERIFY if denied else "end_turn")
    assert result["result_text"] == (PARTIAL if denied else OK_BODY)
    warnings = result["warnings"]
    assert [line for line in warnings if line in retry] == retry
    last = {"mixed_clip": 1, "repaired": 0, "denial": -1}[case]
    summary = f"Codex commands: total={2 if case == 'repaired' else 1}, failed=1, pending=0, last_exit={last}"
    assert summary in warnings[-3:] and warnings.count(summary) == 1
    assert ("truncated command output" in str(warnings[-3:])) == clipped
    assert ("Partial Codex response" in str(warnings[-3:])) == denied
    if denied:
        assert "command launch or execution not confirmed" in warnings[-3:]


@pytest.mark.parametrize("unexpected", [THREAD_B, None, 1, "", "synthetic-thread"])
@pytest.mark.parametrize("returncode", [0, 1])
def test_codex_identity_conflict_is_sticky_even_after_terminal(unexpected, returncode):
    state = CodexTurnState()
    state.thread_id = THREAD_A
    for frame in [
        {"type": "thread.started", "thread_id": THREAD_A.upper()},
        message("partial"),
        start("trusted"),
        OK,
        {"type": "thread.started", "thread_id": unexpected},
        message("foreign"),
        item("file_change", "f", changes=[{"path": "foreign.txt"}]),
        done("trusted"),
        {"type": "thread.started", "thread_id": THREAD_A},
        FAIL,
        OK,
    ]:
        apply_codex_event(state, frame)
    assert state.thread_id == THREAD_A and state.agent_messages == ["partial"] and not state.files
    assert state.pending_commands == {"trusted"}
    stop, error, warnings = finalize_codex_turn(state, returncode=returncode, stderr="foreign")
    assert stop == VERIFY and "thread identity mismatch" in error
    assert "did not close" in str(warnings) and "foreign" not in str((error, warnings))
    assert finalize_codex_turn(state, cancelled=True)[0] == "cancelled"


@pytest.fixture
def strict_exec(tmp_path, monkeypatch):
    """Use real stdin, JSONL and receipts. Reject launch-only flags just as the CLI does."""
    worker = tmp_path / "strict_exec.py"
    worker.write_text(
        f"thread_a = {THREAD_A!r}\nthread_b = {THREAD_B!r}\n"
        """import json, pathlib, sys
args = sys.argv[1:]
turn = sys.stdin.read().strip()
root = pathlib.Path(__file__).parent
with (root / "calls.jsonl").open("a", encoding="utf8") as trace:
    print(json.dumps([turn, args]), file=trace)
if "resume" in args:
    if "--no-subagents" in args or "--subagents" in args:
        sys.exit("Error: --subagents and --no-subagents require a fresh local exec prompt")
    assert args[-3:] == ["resume", thread_a, "-"]
    assert "agents.enabled=false" in args
    if turn == "reject":
        sys.exit("fixture: resume rejected")
    if turn != "follow":
        print(json.dumps({"type": "thread.started", "thread_id": thread_a.upper()}))
    if turn.startswith("conflict"):
        print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "partial A"}}))
        print(json.dumps({"type": "thread.started", "thread_id": thread_b}))
        print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "body B"}}))
        print(json.dumps({"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "foreign.txt"}]}}))
        print(json.dumps({"type": "thread.started", "thread_id": thread_a}))
        if turn == "conflict-exit":
            sys.exit("foreign stderr")
        if turn == "conflict-failed":
            print(json.dumps({"type": "turn.failed", "error": {"message": "foreign failure"}}))
else:
    assert turn == "first" and args[-1] == "-" and "--no-subagents" in args
    print(json.dumps({"type": "thread.started", "thread_id": thread_a}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": turn}}))
print(json.dumps({"type": "turn.completed"}))
""",
        encoding="utf8",
    )
    monkeypatch.setattr(CodexAdapter, "_base_cmd", lambda *_: [sys.executable, "-I", "-B", str(worker)])
    monkeypatch.setattr("agent_bridge.adapters.codex.exec_supports", lambda *_: True)
    return tmp_path / "calls.jsonl"


def codex_registry(bridge_home):
    registry = Registry.create(bridge_home)
    agent = registry.config.get("codex")
    agent.codex_gateway_passthrough = False
    agent.config_overrides = []
    return registry


@pytest.mark.parametrize("reject_resume", [False, True])
async def test_codex_strict_two_turn_resume(bridge_home, tmp_path, strict_exec, reject_resume):
    registry = codex_registry(bridge_home)
    await registry.start()
    try:
        sid = None
        turns = ["first", "reject" if reject_resume else "follow"]
        for turn in turns:
            sent = await registry.dispatch_task(
                "codex", turn, str(tmp_path), session_id=sid, readonly=True, user_requested=True
            )
            if sid is None:
                sid = sent["session_id"]
            event = await registry.wait_next_event(10, "codex")
            assert event["task_id"] == sent["task_id"]
            result = await registry.get_result(sent["task_id"])
            receipt = json.loads(receipt_path(sent["task_id"], bridge_home).read_text(encoding="utf8"))
            assert result["session_id"] == receipt["session_id"] == sid
            assert receipt["native_session_id"] == registry.sessions[sid].native_session_id == THREAD_A
            assert (event["status"], event["stop_reason"]) == (result["status"], result["stop_reason"])
            assert receipt["status"] == result["status"] and receipt["stop_reason"] == result["stop_reason"]
            assert result["readonly"] and result["result_complete"]
            if turn == "reject":
                assert result["status"] == "failed" and result["stop_reason"] == "error"
                assert "resume rejected" in result["error"] and not result["result_text"]
                assert "codex exited with code 1" in result["warnings"]
            else:
                assert result["status"] == "completed", result["error"]
                assert result["stop_reason"] == "end_turn" and result["result_text"] == turn
            ack = await registry.ack_task(sent["task_id"], end_session=turn != "first")
            assert ack["ok"] and ack["session_ended"] == (turn != "first")
            assert (await registry.wait_task(sent["task_id"]))["acked"]

        calls = [json.loads(line) for line in strict_exec.read_text(encoding="utf8").splitlines()]
        assert [turn for turn, _ in calls] == turns
        for turn, args in calls:
            expected = ["exec", "--json", "--ignore-user-config", "-c", 'cli_auth_credentials_store="auto"']
            if turn == "first":
                expected.append("--no-subagents")
            expected += ["--sandbox", "read-only", "--skip-git-repo-check", "--thread-source", "subagent"]
            expected += ["-C", str(tmp_path.resolve())]
            if turn != "first":
                expected += ["-c", "agents.enabled=false"]
            expected += [
                "-c",
                "features.multi_agent_v2=false",
                "-c",
                'sandbox_mode="read-only"',
                "-c",
                'approval_policy="never"',
            ]
            if sys.platform == "win32":
                expected += ["-c", 'windows.sandbox="mxc"']
            if turn != "first":
                expected += ["resume", THREAD_A]
            assert args == [*expected, "-"]
    finally:
        await registry.stop()


@pytest.mark.parametrize(
    "mode", ["echo", "conflict", "conflict-exit", "conflict-failed", "conflict-cancel", "legacy-name"]
)
async def test_codex_resume_keeps_original_binding_across_restart(
    bridge_home, tmp_path, strict_exec, mode, monkeypatch
):
    import asyncio

    from agent_bridge.adapters import codex

    if mode == "conflict-cancel":
        # Inject a cancellation precisely while disposing of the conflicting
        # worker. Keep real process cleanup and the adapter's cancellation path.
        cleanup = codex.interrupt_then_reap
        conflicted = asyncio.Event()

        async def cancel_on_conflict(proc):
            if not conflicted.is_set():
                conflicted.set()
                await asyncio.Future()
            await cleanup(proc)

        monkeypatch.setattr(codex, "interrupt_then_reap", cancel_on_conflict)
    registry = codex_registry(bridge_home)
    await registry.start()

    async def run(turn, sid=None):
        sent = await registry.dispatch_task(
            "codex", turn, str(tmp_path), session_id=sid, readonly=True, user_requested=True
        )
        task_id = sent["task_id"]
        if turn == "conflict-cancel":
            await asyncio.wait_for(conflicted.wait(), 5)
            await registry.cancel_task(task_id)
        event = await registry.wait_next_event(10, "codex")
        assert event["task_id"] == task_id
        result = await registry.get_result(task_id)
        receipt = json.loads(receipt_path(task_id, bridge_home).read_text(encoding="utf8"))
        assert receipt["session_id"] == result["session_id"] == sent["session_id"]
        assert event["status"] == receipt["status"] == result["status"]
        assert event["stop_reason"] == receipt["stop_reason"] == result["stop_reason"]
        assert receipt["native_session_id"] == registry.sessions[sent["session_id"]].native_session_id
        assert (await registry.ack_task(task_id, end_session=turn == "next"))["ok"]
        assert (await registry.wait_task(task_id))["acked"]
        return result, receipt

    try:
        first, original = await run("first")
        sid = first["session_id"]
        assert first["status"] == "completed" and original["native_session_id"] == THREAD_A
        if mode == "legacy-name":
            # Simulate a record saved by an older worker. No subprocess should
            # see this name, even when the caller explicitly retries on disk.
            registry.sessions[sid].native_session_id = "synthetic-thread"
            assert await registry.flush_state()
        native = registry.sessions[sid].native_session_id
        second, receipt = await run(mode, sid)
        assert second["session_id"] == sid and receipt["native_session_id"] == native
        if mode == "echo":
            assert second["status"] == "completed" and second["result_text"] == mode
        elif mode == "legacy-name":
            assert second["status"] == "failed" and second["stop_reason"] == "error"
            assert "resume ID" in second["error"] and not second["result_text"]
        else:
            if mode == "conflict-cancel":
                assert second["status"] == second["stop_reason"] == "cancelled"
            else:
                assert second["status"] == "failed" and second["stop_reason"] == VERIFY
                assert "thread identity mismatch" in second["error"]
                assert "Partial Codex response" in str(second["warnings"])
            assert second["result_text"] == "partial A"
            assert not second["files_changed"] and not registry._adapters[sid]._procs
            assert second["result_complete"] and "foreign" not in str(second["warnings"])
            events = read_events(sid, bridge_home)
            records = str((events, second, receipt))
            assert events and THREAD_B not in records and "body B" not in records and "foreign" not in records
        await registry.stop()
        disk = json.loads(state_path(bridge_home).read_text(encoding="utf8"))
        assert next(row for row in disk["sessions"] if row["session_id"] == sid)["native_session_id"] == native
        assert all(row["acked"] and row["settled"] for row in disk["tasks"])
        assert THREAD_B not in str(disk) and "body B" not in str(disk)
        registry = codex_registry(bridge_home)
        await registry.start()
        assert registry.sessions[sid].native_session_id == native
        assert (await registry.get_result(receipt["task_id"]))["acked"]
        restored = json.loads(receipt_path(receipt["task_id"], bridge_home).read_text(encoding="utf8"))
        assert restored["native_session_id"] == native and restored["status"] == second["status"]
        third, last = await run("next", sid)
        assert third["session_id"] == sid and last["native_session_id"] == native
        calls = [json.loads(line) for line in strict_exec.read_text(encoding="utf8").splitlines()]
        if mode == "legacy-name":
            assert third["status"] == "failed" and "resume ID" in third["error"]
            assert len(calls) == 1
        else:
            assert third["status"] == "completed" and third["result_text"] == "next"
            assert [turn for turn, _ in calls] == ["first", mode, "next"]
            assert all(args[-3:] == ["resume", THREAD_A, "-"] for _, args in calls[1:])
    finally:
        await registry.stop()


async def test_readonly_rejected_runtime_is_not_reinvoked(bridge_home, tmp_path, monkeypatch):
    # Capability discovery is stubbed; exercise the real adapter's policy,
    # child launch, stderr and failure delivery. The fixture cannot run Codex.
    worker = tmp_path / "reject_runtime.py"
    witness = tmp_path / "once.txt"
    worker.write_text(
        "import json,sys,pathlib\n"
        "sys.stdin.read()\n"
        f"pathlib.Path({str(witness)!r}).open('x').write(json.dumps(sys.argv[1:]))\n"
        "print('fixture: Windows MXC not supported',file=sys.stderr)\n"
        "sys.exit(2)\n",
        encoding="utf8",
    )
    monkeypatch.setattr(CodexAdapter, "_base_cmd", lambda *_: [sys.executable, "-I", "-B", str(worker)])
    monkeypatch.setattr("agent_bridge.adapters.codex.exec_supports", lambda *_: True)
    reg = Registry.create(bridge_home)
    reg.config.get("codex").codex_gateway_passthrough = False
    await reg.start()
    try:
        h = await reg.dispatch_task("codex", "fixture", str(tmp_path), readonly=True, user_requested=True)
        event = await reg.wait_next_event(10, "codex")
        assert event["task_id"] == h["task_id"]
        result = await reg.get_result(h["task_id"])
        assert result["status"] == "failed" and "MXC not supported" in result["error"]
        assert result["stop_reason"] == "error"
        args = json.loads(witness.read_text())
        assert args[:3] == ["exec", "--json", "--ignore-user-config"]
        assert "--no-subagents" in args and args[args.index("--sandbox") + 1] == "read-only"
        assert (
            args[-5:-1] == ["-c", 'approval_policy="never"', "-c", 'windows.sandbox="mxc"']
            if sys.platform == "win32"
            else args[-3:-1] == ["-c", 'approval_policy="never"']
        )
        assert "--yolo" not in args and "--approve-for-me" not in args
        events = reg.get_transcript(result["session_id"], limit=50)
        assert sum(rec["type"] == "prompt_sent" for rec in events["events"]) == 1
        await reg.ack_task(h["task_id"])
    finally:
        await reg.stop()
