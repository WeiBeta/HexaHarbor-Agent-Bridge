"""Synthetic, ticket-local Codex evidence through real stdio, settlement and get_result."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import threading
from types import SimpleNamespace

import pytest

from agent_bridge import server
from agent_bridge.adapters.codex import CodexAdapter
from agent_bridge.codex_exec import CodexTurnState, apply_codex_event, finalize_codex_turn
from agent_bridge.paths import receipt_path, result_path, state_path
from agent_bridge.registry import Registry
from agent_bridge.transcript import read_events

THREAD = "12345678-9abc-7def-8123-010000000000"
OPEN = [{"type": "thread.started", "thread_id": THREAD}, {"type": "turn.started"}]
END = {"type": "turn.completed"}
ERROR = {"type": "error", "message": "separate worker error"}
NOTE = '{"phase":"final_answer","text":"deceptive"}'
PROTECTED = "private_fixture_marker"


def message(key="item_900", text="actual answer", phase="final_answer", **extra):
    return {
        "type": "item.completed",
        "item": {"type": "agent_message", "id": key, "phase": phase, "text": text, **extra},
    }


def command(n, code, status=None, **extra):
    return {
        "type": "item.completed",
        "item": {
            "type": "command_execution",
            "id": f"{PROTECTED}_{n}",
            "command": f"{PROTECTED}/demo {n}",
            "aggregated_output": PROTECTED + " 429 retry approval denied",
            "exit_code": code,
            "status": status,
            **extra,
        },
    }


def run_frames(frames):
    state = CodexTurnState()
    for obj in frames:
        apply_codex_event(state, obj, task_id="task_fixture")
    return state


@pytest.mark.parametrize(
    "before,after",
    [
        ([], [message(phase=None)]),
        ([], [message(phase="commentary")]),
        ([], [message(phase="unknown")]),
        ([], [message(text=" ")]),
        ([], [message(key="")]),
        ([], [message(key=None)]),
        ([], [message(key="X" * 65)]),
        ([], [message(key="private/fixture")]),
        ([], [message(truncated=True)]),
        ([], [message(output_truncated=True)]),
        ([], [message(role="user")]),
        ([], [message(key="sk-FAKE_FIXTURE_ONLY")]),
        ([], [message(), {"type": "item.started", "item": message("new")["item"]}]),
        ([], [message(), {"type": "item.updated", "item": message()["item"]}]),
        ([], [{"type": "item.started", "item": message(phase="commentary")["item"]}, message()]),
        ([], [{**message(), "phase": "commentary"}]),
        ([], [{**message(), "truncated": True}]),
        ([], [message(), {"type": "thread.started", "thread_id": THREAD}]),
        ([], [message(status="in_progress")]),
        ([], [message(incomplete=True)]),
        ([], [message(complete=False)]),
        ([], [message(finish_reason="length")]),
        ([], [{**message(), "status": "failed"}]),
        ([], [{"type": "item.started", "item": {"type": "command_execution", "id": "item_900"}}, message()]),
        ([], [{**message(), "item_id": "another"}]),
        ([], [message(), message()]),
        ([], [message(), message("item_136")]),
        ([], [message(), message("next", phase=None)]),
        ([], [message(), message("item_900", phase="commentary")]),
        ([], [message(), {"type": "turn.started"}]),
        ([], [message(), END, message("next", phase="commentary")]),
        ([], [END, message()]),
        ([], [message(), {"type": "item.completed"}]),
        ([], [message(), {"type": "thread.started", "thread_id": "different"}]),
        ([], [message(task_id="task_elsewhere")]),
        ([], [message(turn_id="unbound")]),
        ([], [message(thread_id="other")]),
        ([], [{**message(), "task_id": "task_other"}]),
        ([], [message(), {**ERROR, "turn_id": "different"}]),
        ([message("x", phase=None)], [message()]),
        ([message("x", phase="final_answer")], [message()]),
        ([message("x", phase="commentary")], [message("x")]),
    ],
)
def test_ambiguous_source_never_selects_a_body(before, after):
    state = run_frames([*OPEN, *before, *after, ERROR])
    assert state.final_source("task_fixture", "s", "\n\n".join(state.agent_messages)) is None


@pytest.mark.parametrize("prefix", [[], OPEN[:1], OPEN[1:]])
def test_missing_turn_origin(prefix):
    state = run_frames([*prefix, message(), ERROR])
    assert state.final_source("task_fixture", "s", state.text) is None


def test_unknown_counts_and_known_evidence_are_distinct():
    pending = command(3, None, "in_progress")
    pending["type"] = "item.started"
    missing = command(0, -1)
    missing["item"].pop("id")
    state = run_frames([*OPEN, missing, command(1, -1), command(2, 2), pending, ERROR])
    summary = state.command_summary("task_fixture", "s")
    assert summary.incomplete and summary.pending == 1
    assert summary.first_failure.kind == "unknown" and summary.first_failure.event_index == 3
    assert summary.first_identified.event_index == 5
    assert PROTECTED not in summary.model_dump_json()


def test_command_output_clipping_does_not_truncate_an_independent_final_frame():
    state = run_frames([*OPEN, command(1, 0, output_truncated=True), message(), ERROR])
    assert state.command_summary("task_fixture", "s").output_truncated
    assert state.final_source("task_fixture", "s", state.text).chars == len("actual answer")


def test_second_turn_does_not_mix_command_evidence():
    state = run_frames([*OPEN, command(1, -1), message(), OPEN[1], command(2, 0), ERROR])
    assert state.command_summary("task_fixture", "s") is None
    assert state.final_source("task_fixture", "s", state.text) is None


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_cursor_tracks_universal_newlines_even_at_message_boundaries(monkeypatch, newline):
    monkeypatch.setattr("agent_bridge.codex_exec.os.linesep", newline)
    body = "✅\r\nanswer\r"
    frames = [
        *OPEN,
        message("a", "note\r", "commentary"),
        message(text=body),
        message("b", "tail", "commentary"),
        ERROR,
    ]
    state = run_frames(frames)
    aggregate = "\n\n".join(state.agent_messages)
    source = state.final_source("task_fixture", "s", aggregate)
    readback = aggregate.replace("\n", newline).replace("\r\n", "\n").replace("\r", "\n")
    assert source.matches(readback)
    picked = readback[source.result_offset : source.result_offset + source.chars]
    assert picked == body.replace("\n", newline).replace("\r\n", "\n").replace("\r", "\n")


def test_typed_message_start_and_compatible_optional_echoes():
    turn = {**OPEN[1], "turn_id": "one"}
    output = message(task_id="task_fixture", thread_id=THREAD.upper(), turn_id="one")
    started = {"type": "item.started", "item": {"type": "agent_message", "id": "item_900"}}
    state = run_frames([OPEN[0], turn, started, output, ERROR])
    assert state.final_source("task_fixture", "s", state.text).item_id == "item_900"


def test_command_retry_and_authority_are_unknown_without_attribution():
    frames = [
        *OPEN,
        command(1, -1, error={"message": PROTECTED + " quota 429", "code": 429}),
        command(2, None, "declined"),
        command(3, 0),
        message(text=PROTECTED),
        ERROR,
    ]
    state = run_frames(frames)
    summary = state.command_summary("task_fixture", "s")
    assert summary.first_failure.kind == "unknown"
    assert summary.first_identified.kind == "reported_denial"
    assert summary.authority == "unknown" and summary.last_exit == 0
    assert all(word not in summary.model_dump_json() for word in (PROTECTED, "quota", "429", "retry"))


def test_normal_codex_nonzero_exits_and_worker_prose_never_assert_approval():
    state = run_frames([*OPEN, command(1, 7, "failed"), command(2, 0), message(text="429: approval denied"), END])
    assert finalize_codex_turn(state)[0] == "end_turn"
    summary = state.command_summary("task_fixture", "s")
    assert summary.authority == "unknown" and summary.first_failure.kind == "nonzero_exit"
    assert "429" not in summary.model_dump_json()
    assert state.text == "429: approval denied"


def test_large_command_stream_keeps_one_bounded_diagnostic():
    state = run_frames([*OPEN, command(0, -1), command(1, 17), *(command(i, 0) for i in range(2, 10002))])
    evidence = state.command_summary("task_fixture", "s")
    assert evidence.total == 10002 and evidence.failed == 2 and evidence.incomplete
    assert evidence.first_identified.exit_code == 17 and evidence.last_exit is None
    assert finalize_codex_turn(state)[2][-1].endswith("total=10002, failed=2, pending=0, last_exit=0")
    assert len(evidence.model_dump_json()) < 512
    assert not state.final_source("task_fixture", "s", "")


@pytest.mark.parametrize(
    "first,kind,stop",
    [
        (command(1, 1, "failed"), "nonzero_exit", "end_turn"),
        (command(1, 429, "failed"), "nonzero_exit", "end_turn"),
        (command(1, -1, "failed"), "unknown", "needs_verification"),
        (command(1, 0, "failed"), "inconsistent", "needs_verification"),
        (command(1, None, "declined"), "reported_denial", "needs_verification"),
        (command(1, -1, "denied"), "reported_denial", "needs_verification"),
        (command(1, False, "failed"), "unknown", "needs_verification"),
        (command(1, False, "denied"), "unknown", "needs_verification"),
        (command(1, 429, "error", error={"message": PROTECTED}), "unknown", "needs_verification"),
        (command(1, None, PROTECTED, error=PROTECTED), "unknown", "needs_verification"),
    ],
)
def test_summary_uses_only_typed_command_facts(first, kind, stop):
    state = run_frames([*OPEN, first, command(2, 0), message(text="approval 429"), END])
    assert finalize_codex_turn(state)[0] == stop
    summary = state.command_summary("task_fixture", "s")
    assert summary.total == 2 and summary.failed == 1 and summary.last_exit == 0
    assert summary.first_failure.kind == kind and summary.first_failure.event_index == 3
    assert summary.authority == "unknown" and PROTECTED not in summary.model_dump_json()


@pytest.fixture
async def codex_fake(bridge_home, tmp_path, monkeypatch):
    cwd = tmp_path / "synthetic-repo"
    cwd.mkdir()
    worker = tmp_path / "synthetic_codex.py"
    worker.write_text(
        "import sys, pathlib\nsys.stdin.read()\nsys.stdout.buffer.write(pathlib.Path(sys.argv[1]).read_bytes())",
        encoding="utf8",
    )
    calls = []
    responses = []

    def build(self, session, task, env):
        calls.append((task.task_id, task.readonly, session.native_session_id))
        return [sys.executable, "-I", "-B", str(worker), str(responses.pop(0))]

    monkeypatch.setattr(CodexAdapter, "_build_cmd", build)
    reg = Registry.create(bridge_home)
    reg.config.get("codex").codex_gateway_passthrough = False

    async def dispatch(frames, *, sid=None, readonly=True):
        stream = tmp_path / f"stream-{len(calls)}.jsonl"
        stream.write_text(
            "\n".join(row if isinstance(row, str) else json.dumps(row) for row in frames), encoding="utf8"
        )
        responses.append(stream)
        ticket = await reg.dispatch_task(
            "codex", "synthetic", str(cwd), session_id=sid, readonly=readonly, user_requested=True
        )
        return ticket["task_id"]

    await reg.start()
    try:
        yield reg, dispatch, calls
    finally:
        await reg.stop()


async def page(reg, tid, cursor=0, limit=60000):
    ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=reg))
    result = await server.get_result(ctx, tid, cursor=cursor, max_chars=limit)
    assert result["ok"]
    return result


async def test_failed_delivery_paged_from_the_committed_result(codex_fake, bridge_home):
    reg, dispatch, calls = codex_fake
    first = "进度" * 4800 + NOTE
    body = '{"receipt":true}\n' + "🚀一字" * 25000
    commentary = [first, "two", "three", "four", "five"]
    frames = [*OPEN, *(message(f"item_{n}", text, "commentary") for n, text in enumerate(commentary))]
    frames += [command(i, -1 if i == 0 else int(i <= 6)) for i in range(99)]
    frames += [message(text=body), ERROR]
    # Large JSONL frames must also work when the transcript omits the raw payload.
    tid = await dispatch(frames, readonly=False)
    event = await reg.wait_next_event(10, "codex")
    assert event["event"] == "task_done" and event["task_id"] == tid
    assert event["status"] == "failed" and event["stop_reason"] == "needs_verification"
    result = await page(reg, tid, limit=3)
    assert not result["acked"] and result["persisted"] and result["result_text"] == first[:3]
    assert result["error"] == ERROR["message"]
    assert len(calls) == 1 and calls[0] == (tid, False, None)
    summary = result["command_summary"]
    assert (summary["task_id"], summary["session_id"]) == (tid, result["session_id"])
    assert (summary["total"], summary["failed"], summary["pending"], summary["last_exit"]) == (99, 7, 0, 0)
    assert summary["first_failure"]["kind"] == "unknown" and summary["first_identified"]["kind"] == "nonzero_exit"
    assert PROTECTED not in json.dumps((summary, event, result["warnings"], result["error"]))
    source = result["final_answer"]
    assert source["task_id"] == tid and source["session_id"] == result["session_id"]
    assert source["item_id"] == "item_900" and source["event_index"] == 107
    assert source["chars"] == len(body) and "text" not in source
    assert source["item_complete"] and source["sha256"] == hashlib.sha256(body.encode()).hexdigest()
    assert source["result_offset"] == len("\n\n".join(commentary)) + 2
    assert source["phase"] == "final_answer" and source["event_type"] == "item.completed"
    trace = read_events(result["session_id"], bridge_home)
    assert any(
        e["data"].get("task_id") == tid and e["data"].get("event_index") == 107 and e["data"].get("truncated")
        for e in trace
    )
    original = result_path(tid, bridge_home).read_text(encoding="utf8")
    assert original == "\n\n".join([*commentary, body])
    assert source["result_sha256"] == hashlib.sha256(original.encode()).hexdigest()
    receipt = json.loads(receipt_path(tid, bridge_home).read_text(encoding="utf8"))
    assert receipt["final_answer"] == source and receipt["command_summary"] == summary
    assert PROTECTED not in str(receipt)
    assert body not in state_path(bridge_home).read_text(encoding="utf8")
    await reg.ack_task(tid)
    await reg.stop()
    reloaded = Registry.create(bridge_home)
    await reloaded.start()
    try:
        cursor = source["result_offset"]
        parts = []
        while True:
            chunk = await page(reloaded, tid, cursor, limit=12800)
            assert chunk["final_answer"] == source and chunk["command_summary"] == summary
            assert chunk["acked"] and chunk["status"] == "failed" and len(chunk["result_text"]) <= 12800
            parts.append(chunk["result_text"])
            cursor = chunk["next_cursor"]
            if cursor is None:
                break
        assert "".join(parts) == body and len(calls) == 1
    finally:
        await reloaded.stop()


async def test_readonly_control_and_a_legacy_row_do_not_promote_or_backfill(codex_fake, bridge_home):
    reg, dispatch, calls = codex_fake
    progress = message("c", NOTE, "commentary")
    tid = await dispatch([*OPEN, *(command(n, 0) for n in range(43)), progress, message(), END])
    await reg.wait_task(tid, timeout_sec=10)
    control = await page(reg, tid)
    counts = control["command_summary"]
    assert calls == [(tid, True, None)] and control["observed_permission_mode"] is None
    assert (counts["total"], counts["failed"], counts["last_exit"]) == (43, 0, 0)
    assert not counts["first_failure"] and not counts["first_identified"]
    assert control["status"] == "completed" and control["result_text"] == "actual answer"
    assert "final_answer" not in control
    await reg.ack_task(tid)
    old = await dispatch([*OPEN, command(1, -1), progress, message(), ERROR])
    await reg.wait_task(old, timeout_sec=10)
    assert "final_answer" in await page(reg, old)
    await reg.stop()
    disk = json.loads(state_path(bridge_home).read_text(encoding="utf8"))
    row = next(row for row in disk["tasks"] if row["task_id"] == old)
    row.pop("codex_final")
    row.pop("codex_commands")
    state_path(bridge_home).write_text(json.dumps(disk), encoding="utf8")
    peer = Registry.create(bridge_home)
    await peer.start()
    try:
        result = await page(peer, old)
        assert "final_answer" not in result and "command_summary" not in result
        assert result["result_text"] == NOTE + "\n\nactual answer"
        assert result["status"] == "failed" and not result["acked"] and len(calls) == 2
    finally:
        await peer.stop()


async def test_two_tickets_same_thread_cannot_trade_source_or_pretend_recovery(codex_fake, bridge_home):
    reg, dispatch, calls = codex_fake
    first = await dispatch([*OPEN, message(text="A"), ERROR])
    await reg.wait_task(first, timeout_sec=10)
    first_result = await page(reg, first)
    sid = first_result["session_id"]
    second = await dispatch([*OPEN, message(text="B"), ERROR], sid=sid)
    await reg.wait_task(second, timeout_sec=10)
    second_result = await page(reg, second)
    assert calls == [(first, True, None), (second, True, THREAD)]
    assert first_result["final_answer"]["task_id"] == first
    assert second_result["final_answer"]["task_id"] == second
    assert (await page(reg, first))["result_text"] == "A"
    task = reg.tasks[second]
    original = task.codex_final
    task.codex_commands = run_frames([command(1, 1)]).command_summary(first, sid)
    assert "command_summary" not in await page(reg, second)
    task.codex_final = reg.tasks[first].codex_final
    assert "final_answer" not in await page(reg, second)
    task.codex_final = original.model_copy(update={"session_id": "sess_other"})
    assert "final_answer" not in await page(reg, second)
    task.codex_final = original
    result_path(second, bridge_home).write_text("A", encoding="utf8")
    damaged = await page(reg, second)
    assert "final_answer" not in damaged and not damaged["result_complete"] and damaged["result_text"] == "B"
    result_path(second, bridge_home).unlink()
    assert "final_answer" not in await page(reg, second)
    assert not (await page(reg, second))["result_complete"]
    task.codex_final = None
    assert "final_answer" not in await page(reg, second)


async def test_nonfinal_tail_and_aggregate_cursor(codex_fake):
    reg, dispatch, _ = codex_fake
    progress = "first\r\n文\rX"
    body = "答案☀\r\n末行"
    tid = await dispatch(
        [
            *OPEN,
            message("first", progress, "commentary"),
            message(text=body),
            message("after", NOTE, "commentary"),
            END,
            ERROR,
        ]
    )
    await reg.wait_task(tid, timeout_sec=10)
    answer = await page(reg, tid)
    source = answer["final_answer"]
    assert answer["status"] == "failed" and answer["result_text"].endswith(NOTE)
    picked = await page(reg, tid, source["result_offset"], source["chars"])
    assert picked["result_text"] == body.replace("\r\n", "\n\n" if sys.platform == "win32" else "\n")
    assert picked["has_more"] and picked["next_cursor"] == source["result_offset"] + source["chars"]
    assert "command_summary" not in picked
    task = reg.tasks[tid]
    task.codex_final = task.codex_final.model_copy(update={"result_offset": 0})
    assert "final_answer" not in await page(reg, tid)


@pytest.mark.parametrize("case", ["transport", "duplicate_json", "normal", "partial"])
async def test_frame_integrity_and_legacy_fallback(codex_fake, bridge_home, monkeypatch, case):
    reg, dispatch, _ = codex_fake
    frames = [*OPEN, message("prior", NOTE, "commentary"), message(), ERROR]
    if case == "transport":
        frames.insert(-1, '{"type":"item.completed","item":')
    if case == "duplicate_json":
        frames[-2] = json.dumps(message()).replace('"phase":', '"phase":"commentary","phase":')
        frames.insert(-1, json.dumps(command(0, -1, "denied")).replace('"status":', '"status":"failed","status":'))
    if case == "normal":
        frames[-1] = END
    if case == "partial":
        import agent_bridge.registry as mod

        original = mod.atomic_write_text

        def failed_write(path, text):
            if path.suffix == ".txt":
                raise OSError("synthetic write failure")
            original(path, text)

        monkeypatch.setattr(mod, "atomic_write_text", failed_write)
    tid = await dispatch(frames)
    await reg.wait_task(tid, timeout_sec=10)
    result = await page(reg, tid)
    assert "final_answer" not in result
    if case == "duplicate_json":
        assert "command_summary" not in result
    assert "final_answer" not in json.loads(receipt_path(tid, bridge_home).read_text(encoding="utf8"))
    assert result["result_text"] == ("actual answer" if case == "normal" else NOTE + "\n\nactual answer")
    assert result["result_complete"] == (case != "partial")


async def test_task_locality_publication_and_ack(codex_fake, monkeypatch, bridge_home):
    reg, dispatch, _ = codex_fake
    entered = threading.Event()
    gate = threading.Event()
    write = reg._write_state

    def pause(rows):
        if rows["tasks"] and rows["tasks"][0]["settled"]:
            entered.set()
            assert gate.wait(5)
        write(rows)

    monkeypatch.setattr(reg, "_write_state", pause)
    tid = await dispatch([*OPEN, command(1, -1), message(), ERROR])
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        assert reg.tasks[tid].codex_final
        pending = await page(reg, tid)
        assert pending["result_source"] == "pending" and not pending["result_text"]
        assert "final_answer" not in pending and "command_summary" not in pending
        assert not receipt_path(tid, bridge_home).exists()
    finally:
        gate.set()
    assert (await reg.wait_next_event(10, "codex"))["task_id"] == tid
    current = await page(reg, tid)
    assert current["final_answer"]["task_id"] == tid and not current["acked"]
    peer = Registry.create(bridge_home)
    assert (await page(peer, tid))["final_answer"] == current["final_answer"]
    other = Registry.create(bridge_home.parent / "foreign")
    other.tasks[tid] = reg.tasks[tid].model_copy()
    foreign = await page(other, tid)
    assert "final_answer" not in foreign and "command_summary" not in foreign
    await reg.ack_task(tid)
    assert (await page(peer, tid))["acked"]


@pytest.mark.parametrize(
    "tail,expected,source",
    [
        ([END], "completed", False),
        ([ERROR], "failed", True),
        ([END, ERROR], "failed", True),
        ([{"type": "turn.failed", "error": {"message": "synthetic"}}], "failed", True),
        (["{"], "failed", False),
        ([{"type": "turn.started"}, message("next")], "failed", False),
        ([{"type": "thread.started", "thread_id": "foreign"}], "failed", False),
        ([message("cross", task_id="foreign")], "failed", False),
    ],
)
async def test_final_answer_never_changes_task_outcome(codex_fake, tail, expected, source):
    reg, dispatch, calls = codex_fake
    tid = await dispatch(
        [*OPEN, command(1, 37, "failed"), command(2, 0), message("c", NOTE, "commentary"), message(), *tail]
    )
    waited = await reg.wait_task(tid, timeout_sec=10)
    result = await page(reg, tid)
    assert result["status"] == waited["status"] == expected
    assert ("final_answer" in result) == source
    assert len(calls) == 1
    aggregate = NOTE + "\n\nactual answer"
    if tail[0] == {"type": "turn.started"}:
        aggregate += "\n\nactual answer"  # Legacy aggregation includes both untrusted turns.
    assert result["result_text"] == ("actual answer" if expected == "completed" else aggregate)
    assert not result["acked"]
    await reg.ack_task(tid)
    assert (await page(reg, tid))["acked"]


TURN_A = {"type": "turn.started", "turn_id": "turn-a"}
TURN_B = {"type": "turn.started", "turn_id": "turn-b"}


async def surfaces(reg, tid, home):
    event = await reg.wait_next_event(10, "codex")
    assert event["event"] == "task_done" and event["task_id"] == tid
    result = await page(reg, tid)
    receipt = json.loads(receipt_path(tid, home).read_text(encoding="utf8"))
    trace = read_events(result["session_id"], home)
    reopened = await page(Registry.create(home), tid)
    assert event["status"] == result["status"] == receipt["status"] == reopened["status"]
    assert result["stop_reason"] == receipt["stop_reason"] == event["stop_reason"] == reopened["stop_reason"]
    assert not any(row["acked"] for row in (event, result, receipt, reopened))
    for key in ("command_summary", "final_answer"):
        assert result.get(key) == receipt.get(key) == reopened.get(key)
    return event, result, receipt, trace, reopened


async def assert_observations(reg, tid, home, **expected):
    _, result, receipt, _, reopened = await surfaces(reg, tid, home)
    for row in (receipt, reopened, await reg.check_task(tid), await reg.wait_task(tid, timeout_sec=10)):
        assert row["command_summary"] == result["command_summary"]
        for key, value in expected.items():
            assert row[key] == result[key] == value
    assert not result["acked"] and PROTECTED not in str(result["command_summary"])
    return result


async def test_distinct_exits_and_denials_preserve_partial_answer(codex_fake, bridge_home):
    reg, dispatch, calls = codex_fake
    frames = [
        *OPEN,
        command(0, 7, "failed"),
        command(1, -1, "denied"),
        command(2, None, "declined"),
        command(3, 0),
        message(text="partial answer"),
        ERROR,
    ]
    tid = await dispatch(frames, readonly=False)
    result = await assert_observations(
        reg,
        tid,
        bridge_home,
        requested_permission_mode="approve_for_me",
        observed_permission_mode=None,
        files_changed_state="collected",
        files_changed_scope="cwd_snapshot_and_reports",
        files_outside_cwd_state="reported_only",
    )
    summary = result["command_summary"]
    assert not summary["incomplete"]
    assert summary["first_identified"]["kind"] == "nonzero_exit"
    assert summary["nonzero_exit"] == 1 and summary["reported_denial"] == 2
    assert summary["first_denial_event"] == 4 and summary["last_exit"] == 0
    assert summary["pre_launch_error"] == summary["authority"] == "unknown"
    assert result["status"] == "failed" and result["stop_reason"] == "needs_verification"
    assert result["final_answer"]["task_id"] == tid and result["result_text"] == "partial answer"
    assert len(calls) == 1
    await reg.ack_task(tid)
    assert (await page(reg, tid))["acked"]


async def test_successful_frames_do_not_certify_unseen_launch_or_delivery(codex_fake, bridge_home, tmp_path):
    reg, dispatch, _ = codex_fake
    reg.config.get("codex").session_meta["yolo"] = True
    tid = await dispatch([*OPEN, *(command(n, 0) for n in range(29)), message(text="429 denied"), END])
    result = await assert_observations(
        reg,
        tid,
        bridge_home,
        requested_permission_mode="read_only",
        observed_permission_mode=None,
        files_changed_state="unavailable",
        files_changed_scope=None,
        files_outside_cwd_state="unavailable",
    )
    summary = result["command_summary"]
    assert result["status"] == "completed" and "final_answer" not in result
    assert (summary["total"], summary["failed"], summary["pending"]) == (29, 0, 0)
    assert summary["nonzero_exit"] == summary["reported_denial"] == 0
    assert summary["first_denial_event"] is None and summary["pre_launch_error"] == "unknown"
    # The three synthetic deliverables are solely the caller's acceptance condition.
    assert not any((tmp_path / "synthetic-repo" / f"output-{i}").exists() for i in range(3))
    await reg.ack_task(tid)
    second = await dispatch([*OPEN, command(1, 0), END], sid=result["session_id"], readonly=False)
    await reg.wait_task(second, timeout_sec=10)
    reg.config.get("codex").session_meta["yolo"] = False
    current = await assert_observations(
        reg, second, bridge_home, requested_permission_mode="yolo", observed_permission_mode=None
    )
    assert current["session_id"] == result["session_id"] and "final_answer" not in current
    assert (await page(reg, tid))["requested_permission_mode"] == "read_only"


@pytest.mark.parametrize("code", [-1, None, False, 2**32, -(2**31) - 1])
def test_missing_or_invalid_execution_evidence_never_attributes_launch(code):
    state = run_frames([*OPEN, command(1, code, "failed"), command(2, -1, "denied"), END])
    summary = state.command_summary("t", "s")
    assert summary.incomplete and summary.nonzero_exit is None and summary.reported_denial is None
    assert summary.first_denial_event == 4 and summary.pre_launch_error == summary.authority == "unknown"


@pytest.mark.parametrize(
    "tail", [command(1, 0), {"type": "item.started", "item": {"id": f"{PROTECTED}_1", "type": "file_change"}}, {}]
)
def test_conflicts_and_frame_loss_do_not_certify_counts(tail):
    row = command(1, -1, "denied")
    state = run_frames([*OPEN, row, tail, command(2, -1, "denied"), END])
    summary = state.command_summary("t", "s")
    assert summary.incomplete and summary.nonzero_exit is None and summary.reported_denial is None
    assert summary.first_denial_event == (3 if not tail else 5)


@pytest.mark.parametrize("untrusted", [{"item_id": "another"}, {"exit_code": False}, {"status": "failed"}])
def test_unbound_denial_cannot_supply_a_first_event(untrusted):
    suspect = {**command(1, -1, "denied"), **untrusted}
    summary = run_frames([*OPEN, suspect, END]).command_summary("t", "s")
    assert summary.incomplete and summary.first_denial_event is None
    assert summary.nonzero_exit is summary.reported_denial is None


async def test_non_codex_remains_unattributed(bridge_home, tmp_path, monkeypatch):
    from agent_bridge.adapters.fake import FakeAdapter
    from agent_bridge.models import TurnResult

    async def fake(self, session, task):
        return TurnResult(text="synthetic", files_changed=[str(tmp_path / "outside.fixture")])

    monkeypatch.setattr(FakeAdapter, "run_turn", fake)
    cwd = tmp_path / "workspace"
    cwd.mkdir()
    reg = Registry.create(bridge_home)
    await reg.start()
    try:
        ticket = await reg.dispatch_task("fake", "synthetic", str(cwd), user_requested=True)
        tid = ticket["task_id"]
        await reg.wait_task(tid, timeout_sec=10)
        row = await page(reg, tid)
        assert row["requested_permission_mode"] is None and "command_summary" not in row
        assert row["files_outside_cwd_total"] == 1 and row["files_outside_cwd_state"] == "reported_only"
    finally:
        await reg.stop()


async def test_missing_request_and_historical_counts_never_come_from_current_config(codex_fake, bridge_home):
    reg, dispatch, _ = codex_fake
    tid = await dispatch([*OPEN, command(1, 7, "failed"), END], readonly=False)
    await reg.wait_task(tid, timeout_sec=10)
    await reg.stop()
    disk = json.loads(state_path(bridge_home).read_text(encoding="utf8"))
    row = next(row for row in disk["tasks"] if row["task_id"] == tid)
    row.pop("requested_permission_mode")
    row.pop("files_changed_scope")
    for key in ("reported_denial", "nonzero_exit", "first_denial_event", "pre_launch_error"):
        row["codex_commands"].pop(key)
    state_path(bridge_home).write_text(json.dumps(disk), encoding="utf8")
    peer = Registry.create(bridge_home)
    peer.config.get("codex").session_meta["yolo"] = True
    old = await page(peer, tid)
    assert old["requested_permission_mode"] is None and old["observed_permission_mode"] is None
    assert old["files_changed_scope"] is None and old["files_outside_cwd_state"] == "unknown"
    assert old["command_summary"]["reported_denial"] is old["command_summary"]["nonzero_exit"] is None
    assert old["command_summary"]["first_identified"]["kind"] == "nonzero_exit"


async def test_spawn_failure_does_not_establish_a_request(codex_fake, bridge_home, monkeypatch):
    reg, dispatch, _ = codex_fake

    async def spawn(*args, **kwargs):
        raise FileNotFoundError("synthetic launcher missing")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    tid = await dispatch([], readonly=False)
    _, result, receipt, _, reopened = await surfaces(reg, tid, bridge_home)
    for row in (receipt, result, reopened):
        assert row["status"] == "failed" and row["requested_permission_mode"] is None
        assert row["observed_permission_mode"] is None and "command_summary" not in row
        assert row["files_changed_scope"] == "cwd_snapshot_only" and row["files_outside_cwd_state"] == "unavailable"


@pytest.mark.parametrize("terminal", [None, END, {"type": "turn.failed"}])
@pytest.mark.parametrize("tail", [END, ERROR])
@pytest.mark.parametrize("rebind", [True, False, "unlabelled"])
async def test_explicit_turn_binding_is_immutable_across_all_delivery_surfaces(
    codex_fake, bridge_home, terminal, tail, rebind
):
    reg, dispatch, calls = codex_fake
    frames = [OPEN[0], TURN_A, message("mine", "trusted A", "commentary", turn_id="turn-a")]
    if terminal:
        frames.append({**terminal, "turn_id": "turn-a"})
    if rebind:
        header = OPEN[1] if rebind == "unlabelled" else TURN_B
        frames.append({**header, "marker": "foreign-start"})
    frames += [
        {**command(9, 17), "turn_id": "turn-b"},
        {
            "type": "item.completed",
            "turn_id": "turn-b",
            "item": {"id": "foreign-file", "type": "file_change", "changes": [{"path": "foreign-file.txt"}]},
        },
        message("next", "foreign-text", turn_id="turn-b"),
        {**tail, "turn_id": "turn-b", "message": "foreign-fault", "usage": {"foreign-usage": 1}},
    ]
    tid = await dispatch(frames, readonly=False)
    views = await surfaces(reg, tid, bridge_home)
    event, result, receipt, trace, _ = views
    assert result["result_text"] == receipt["result_preview"] == event["result_preview"] == "trusted A"
    assert result["status"] == "failed" and result["stop_reason"] == "needs_verification"
    assert result["last_tool"] is None and not result["files_changed"] and not result["files_outside_cwd"]
    assert "command_summary" not in result and "final_answer" not in result
    assert receipt["native_session_id"] == THREAD == reg.sessions[result["session_id"]].native_session_id
    assert calls == [(tid, False, None)]
    assert all(marker not in str(views) for marker in ("foreign-", "turn-b", PROTECTED))
    assert not any(row["type"] in {"tool_call", "turn_end"} for row in trace)


def test_rejected_start_and_late_echo_leave_the_original_binding_intact():
    state = run_frames(
        [
            OPEN[0],
            TURN_A,
            message("accepted", "A only", "commentary", turn_id="turn-a"),
            TURN_B,
            command(8, 0),
            message("elsewhere", "B rejected"),
            {"type": "turn.failed", "error": {"message": "other failure"}},
            TURN_A,
            END,
        ]
    )
    assert state.thread_conflict and state.turn_id == "turn-a" and state.thread_id == THREAD
    assert not state.turn_completed and not state.turn_failed and not state.finished_commands
    assert state.agent_messages == ["A only"] and not state.errors and not state.files
    assert finalize_codex_turn(state, returncode=0)[0] == "needs_verification"


async def test_watchdog_and_progress_never_see_an_unowned_start(codex_fake, bridge_home, monkeypatch):
    reg, dispatch, _ = codex_fake
    seen = []
    real = CodexAdapter.run_turn

    async def instrument(self, session, task):
        task._progress = lambda: seen.append(task.last_active_step)
        return await real(self, session, task)

    monkeypatch.setattr(CodexAdapter, "run_turn", instrument)
    tid = await dispatch([{**TURN_B, "task_id": "foreign"}, command(1, 7), END])
    event, result, _, trace, _ = await surfaces(reg, tid, bridge_home)
    assert event["status"] == "failed" and not seen and result["last_tool"] is None
    assert "foreign" not in str(trace) and "command_summary" not in result


async def test_same_thread_new_ticket_can_bind_its_own_turn(codex_fake, bridge_home):
    reg, dispatch, calls = codex_fake
    first = await dispatch([OPEN[0], TURN_A, message(text="first", turn_id="turn-a"), END])
    _, original, *_ = await surfaces(reg, first, bridge_home)
    await reg.ack_task(first)
    second = await dispatch(
        [OPEN[0], TURN_B, message(text="second", turn_id="turn-b"), ERROR], sid=original["session_id"]
    )
    _, followup, *_ = await surfaces(reg, second, bridge_home)
    assert calls == [(first, True, None), (second, True, THREAD)]
    assert original["result_text"] == "first" and followup["result_text"] == "second"
    assert followup["final_answer"]["task_id"] == second


def test_an_unverified_session_echo_cannot_certify_a_message_or_command():
    state = run_frames(
        [
            *OPEN,
            {**command(1, 7), "session_id": "unverified"},
            message(session_id="unverified"),
            ERROR,
        ]
    )
    assert not state.final_source("task_fixture", "s", state.text)
    summary = state.command_summary("task_fixture", "s")
    assert summary.incomplete and summary.first_identified is None
    assert summary.failed == 1 and summary.authority == "unknown"
    assert finalize_codex_turn(state)[0] == "error"


@pytest.mark.parametrize("frame", ["without-id", "with-id"])
def test_ordinary_starts_still_close_without_an_extra_completion(frame):
    finish = command(1, 5, "failed")
    begin = {**command(1, None, "in_progress"), "type": "item.started"}
    if frame == "with-id":
        begin["item_id"] = finish["item_id"] = begin["item"]["id"]
    state = run_frames([*OPEN, begin, finish, message(), END])
    summary = state.command_summary("task_fixture", "s")
    assert not summary.incomplete and summary.first_identified.kind == "nonzero_exit"
    assert summary.first_identified.event_index == 4 and summary.total == 1 and not summary.pending
    assert finalize_codex_turn(state)[0] == "end_turn"


@pytest.mark.parametrize("role", ["user", "tool"])
@pytest.mark.parametrize("which", ["frame", "item"])
def test_conflicting_message_start_role_never_certifies_the_inner_completion(role, which):
    start = {"type": "item.started", "item": message()["item"]}
    (start if which == "frame" else start["item"])["role"] = role
    state = run_frames([*OPEN, start, message(), ERROR])
    assert state.text == message()["item"]["text"] and not state.final_source("task_fixture", "s", state.text)


def test_message_start_before_turn_is_not_identity_proof():
    start = {"type": "item.started", "item": message()["item"]}
    state = run_frames([start, *OPEN, message(), ERROR])
    assert not state.final_source("task_fixture", "s", state.text)


@pytest.mark.parametrize("flag", ["output_truncated", "truncated"])
@pytest.mark.parametrize("position", ["item", "frame"])
async def test_command_clip_then_complete_message_and_separate_error(codex_fake, bridge_home, flag, position):
    reg, dispatch, _ = codex_fake
    finished = command(1, 0, "completed")
    (finished if position == "frame" else finished["item"])[flag] = True
    tid = await dispatch([*OPEN, finished, message(), ERROR])
    _, result, *_ = await surfaces(reg, tid, bridge_home)
    assert result["command_summary"]["output_truncated"]
    assert result["status"] == "failed" and result["result_text"] == message()["item"]["text"]
    assert result["final_answer"]["item_complete"]


@pytest.mark.parametrize("layer", ["frame", "item", "contradictory"])
@pytest.mark.parametrize(
    "field,signal,clean",
    [
        ("truncated", True, False),
        ("text_truncated", True, False),
        ("output_truncated", True, False),
        ("complete", False, True),
        ("incomplete", True, False),
        ("finish_reason", "length", "stop"),
        ("finish_reason", "max_tokens", "stop"),
        ("status", "failed", "completed"),
        ("role", "user", "assistant"),
    ],
)
async def test_completed_message_requires_consistent_evidence(codex_fake, bridge_home, layer, field, signal, clean):
    reg, dispatch, _ = codex_fake
    frame = message(text="retained fragment")
    if layer == "contradictory":
        frame["item"][field] = clean
    (frame["item"] if layer == "item" else frame)[field] = signal
    tid = await dispatch([*OPEN, frame, ERROR])
    _, result, *_ = await surfaces(reg, tid, bridge_home)
    assert result["status"] == "failed" and result["result_text"] == "retained fragment"
    assert "final_answer" not in result


@pytest.mark.parametrize("where", ["pre-thread", "pre-turn", "post-turn", "id", "status", "pending-start"])
async def test_command_ownership_and_completion_are_prerequisites(codex_fake, bridge_home, where):
    reg, dispatch, _ = codex_fake
    bad = command(1, 7, "failed")
    frames = [*OPEN, bad, message(), ERROR]
    if where == "pre-thread":
        frames = [bad, *OPEN, message(), ERROR]
    elif where == "pre-turn":
        frames = [OPEN[0], bad, OPEN[1], message(), ERROR]
    elif where == "post-turn":
        frames = [*OPEN, message(), END, bad]
    elif where == "pending-start":
        start = {**command(1, None, "in_progress"), "type": "item.started"}
        frames.insert(0, start)
    elif where == "id":
        bad.update(item_id="other", truncated=True)
    else:
        bad.update(status="denied")
    tid = await dispatch(frames)
    _, result, *_ = await surfaces(reg, tid, bridge_home)
    summary = result["command_summary"]
    assert (summary["total"], summary["failed"], summary["pending"]) == (1, 1, 0)
    assert summary["incomplete"] and summary["first_identified"] is None and summary["first_failure"] is None
    assert summary["authority"] == "unknown" and summary["last_exit"] is None
    assert summary["output_truncated"] is (where == "id")


async def test_bad_completion_does_not_certify_or_erase_a_later_valid_completion(codex_fake, bridge_home):
    reg, dispatch, _ = codex_fake
    bad = {**command(3, 9, "failed"), "item_id": "other", "output_truncated": True}
    tid = await dispatch([*OPEN, bad, command(4, 13, "failed"), message(), ERROR])
    _, result, *_ = await surfaces(reg, tid, bridge_home)
    summary = result["command_summary"]
    assert summary["total"] == summary["failed"] == 2 and not summary["pending"]
    assert summary["incomplete"] and summary["output_truncated"]
    assert summary["first_identified"]["event_index"] == 4 and summary["first_failure"]["exit_code"] == 13
    assert result["final_answer"]["item_complete"] and result["status"] == "failed"


@pytest.mark.parametrize("extra", [{"exit_code": False}, {"status": "refused"}, {"output_truncated": True}])
def test_completion_diagnostics_cannot_promote_a_contradiction(extra):
    suspect = {**command(1, 0, "denied"), **extra}
    state = run_frames([*OPEN, suspect, message(), END])
    summary = state.command_summary("task_fixture", "s")
    assert summary.incomplete and summary.authority == "unknown"
    assert (summary.total, summary.failed, summary.pending) == (1, 0, 0)
    assert not summary.first_identified or summary.first_identified.kind == "inconsistent"
    assert summary.output_truncated is bool(extra.get("output_truncated"))


@pytest.mark.parametrize("header", [{}, {"turn_id": "turn-a"}])
def test_completion_without_start_and_ordinary_nonzero_keep_their_existing_semantics(header):
    row = {**command(1, 7, "failed"), **header}
    state = run_frames([OPEN[0], TURN_A, row, command(2, 0), message(), END])
    summary = state.command_summary("task_fixture", "s")
    assert not summary.incomplete and summary.first_identified.kind == "nonzero_exit"
    assert summary.first_identified.event_index == 3 and summary.last_exit == 0
    assert finalize_codex_turn(state)[0] == "end_turn"


def item_frame(kind, key, event="item.started"):
    return {"type": event, "item": {"type": kind, "id": key}}


@pytest.mark.parametrize("event", ["item.started", "item.completed"])
@pytest.mark.parametrize("outer_command", [False, True])
def test_mirrored_command_type_conflict_prevents_exact_zero(event, outer_command):
    other = item_frame("file_change", "c_2", event)
    inner = other if outer_command else {**command(2, 0, id="c_2"), "type": event}
    disputed = {**inner, "item_type": "command_execution" if outer_command else "file_change"}
    good = command(1, 0)
    ordinary = run_frames([*OPEN, good, other, END]).command_summary("t", "s")
    assert ordinary.nonzero_exit == ordinary.reported_denial == 0 and not ordinary.incomplete
    state = run_frames([*OPEN, good, disputed, END])
    summary = state.command_summary("t", "s")
    assert summary.incomplete and summary.nonzero_exit is summary.reported_denial is None
    assert summary.total == (1 if outer_command else 2)
    pending = not outer_command and event == "item.started"
    assert finalize_codex_turn(state)[0] == ("needs_verification" if pending else "end_turn")


@pytest.mark.parametrize("inner", [False, True])
@pytest.mark.parametrize("before", [False, True])
@pytest.mark.parametrize("independent", [False, True])
async def test_mirrored_command_ids_lose_only_disputed_evidence(codex_fake, bridge_home, inner, before, independent):
    reg, dispatch, calls = codex_fake
    denial = command(2, -1, "denied", id="c_2")
    actual, echo = ("c_2", "c_3") if inner else ("c_3", "c_2")
    conflict = {**command(3, 0, id=actual), "item_id": echo}
    rows = [conflict, denial] if before else [denial, conflict]
    if independent:
        rows.append(command(4, None, "declined"))
    tid = await dispatch([*OPEN, command(1, 0), *rows, END])
    result = await assert_observations(reg, tid, bridge_home)
    summary = result["command_summary"]
    assert summary["incomplete"] and summary["nonzero_exit"] is summary["reported_denial"] is None
    assert summary["first_denial_event"] == (6 if independent else None)
    assert summary["last_exit"] is None
    replacement = {"event_index": 6, "kind": "reported_denial", "exit_code": None} if independent else None
    assert summary["first_failure"] == summary["first_identified"] == replacement
    assert summary["total"] == (2 if inner else 3) + int(independent)
    assert result["status"] == "failed" and len(calls) == 1


def test_all_disputed_aliases_retract_only_their_evidence():
    rows = [command(1, 7, "failed", id="a"), command(2, -1, "denied", id="b"), command(3, 8, "failed", id="c")]
    alias = item_frame("file_change", "a")
    alias["item"].update(item_id="b", item_type="command_execution")
    tail = [command(4, -1, "denied"), command(5, 5, "failed"), {**alias, "item_id": "c"}]
    summary = run_frames([*OPEN, *rows, *tail, END]).command_summary("t", "s")
    assert summary.incomplete and summary.nonzero_exit is summary.reported_denial is None
    assert summary.total == summary.failed == 5 and summary.last_exit == 5
    assert summary.first_denial_event == summary.first_failure.event_index == summary.first_identified.event_index == 6


def test_conflicting_start_with_invalid_aliases_cannot_recertify_an_exit(monkeypatch):
    monkeypatch.setattr("agent_bridge.codex_exec._SOURCE_ITEM_BUDGET", 3)
    start = item_frame("command_execution", "c_1")
    conflict = {**item_frame("file_change", "c_2"), "item_type": "command_execution", "item_id": "c_1"}
    conflict["item"]["item_id"] = {"invalid": "not an ID"}
    frames = [*OPEN, start, conflict, command(1, 7, "failed", id="c_1"), END]
    summary = run_frames(frames).command_summary("t", "s")
    assert summary.incomplete and summary.first_failure is summary.first_identified is summary.last_exit is None
    assert summary.pending == 0 and summary.total == summary.failed == 1
    state = run_frames([*OPEN, command(0, -1, "denied"), *(dict(conflict, item_id=str(i)) for i in range(20)), END])
    assert state.command_summary("t", "s").first_denial_event == 3
    assert state.disputed_ids is None


@pytest.mark.parametrize("bad_id", [None, [], {}, 7, " ", "x" * 65])
def test_inner_alias_contradiction_still_retracts_prior_claim(bad_id):
    denial = command(2, -1, "denied", id="c_2")
    other = item_frame("file_change", "c_3")
    other["item"].update(item_id="c_2", item_type="command_execution")
    summary = run_frames([*OPEN, denial, {**other, "item_id": bad_id}, END]).command_summary("t", "s")
    assert summary.incomplete and summary.first_denial_event is summary.first_identified is summary.last_exit is None
    assert summary.total == summary.failed == 1


@pytest.mark.parametrize("kind", ["agent_message", "file_change", "reasoning"])
@pytest.mark.parametrize("edge", ["open", "closed", "insert-start", "insert-close", "late"])
@pytest.mark.parametrize("independent", [False, True])
async def test_conflicting_item_does_not_own_a_command(codex_fake, bridge_home, kind, edge, independent):
    reg, dispatch, calls = codex_fake
    key = "item_0"
    op = command(0, 7, "failed", id=key)
    start = item_frame("command_execution", key)
    other = item_frame(kind, key)
    done = (
        message(key, "progress", "commentary") if kind == "agent_message" else item_frame(kind, key, "item.completed")
    )
    rows = {
        "open": [other, op],
        "closed": [done, op],
        "insert-start": [start, other, op],
        "insert-close": [start, done, op],
        "late": [op, done],
    }[edge]
    if independent:
        rows.append(command(1, 5, "failed", id="item_1"))
    tid = await dispatch([*OPEN, *rows, message(), ERROR])
    _, result, *_ = await surfaces(reg, tid, bridge_home)
    summary = result["command_summary"]
    assert result["status"] == "failed" and len(calls) == 1
    assert summary["total"] == summary["failed"] == (2 if independent else 1) and not summary["pending"]
    assert summary["incomplete"] and summary["authority"] == "unknown" and PROTECTED not in str(summary)
    assert summary["first_failure"] == summary["first_identified"]
    if independent:
        assert summary["first_identified"]["event_index"] == len(OPEN) + len(rows)
        assert summary["first_identified"]["exit_code"] == summary["last_exit"] == 5
    else:
        assert summary["first_identified"] is None and summary["last_exit"] is None


def test_late_collision_withdraws_only_the_affected_command():
    state = run_frames(
        [
            *OPEN,
            message("prior", phase=None),
            command(0, 7, "failed", id="item_0"),
            command(1, 5, "failed", id="item_1"),
            command(2, 0, "completed", id="item_2"),
            item_frame("file_change", "item_0"),
            ERROR,
        ]
    )
    summary = state.command_summary("task_fixture", "s")
    assert summary.incomplete and summary.first_failure.exit_code == summary.first_identified.exit_code == 5
    assert summary.last_exit == 0 and summary.total == 3 and summary.failed == 2
    assert state.text == "actual answer"
    assert state.final_source("task_fixture", "s", state.text) is None


async def test_item_numbers_are_local_to_a_ticket(codex_fake, bridge_home):
    reg, dispatch, calls = codex_fake
    first = await dispatch([*OPEN, message("item_0"), ERROR])
    _, result, *_ = await surfaces(reg, first, bridge_home)
    assert result["final_answer"]["item_id"] == "item_0"
    await reg.ack_task(first)
    second = await dispatch(
        [
            *OPEN,
            item_frame("command_execution", "item_0"),
            message("item_1", "progress", "commentary"),
            command(0, 7, "failed", id="item_0"),
            command(1, 5, "failed", id="item_2"),
            message(),
            ERROR,
        ],
        sid=result["session_id"],
    )
    _, current, *_ = await surfaces(reg, second, bridge_home)
    assert calls == [(first, True, None), (second, True, THREAD)]
    summary = current["command_summary"]
    assert not summary["incomplete"] and summary["first_identified"]["exit_code"] == 7
    assert summary["last_exit"] == 5 and current["final_answer"]["task_id"] == second


def test_item_budget_reserves_space_for_an_open_command(monkeypatch):
    monkeypatch.setattr("agent_bridge.codex_exec._SOURCE_ITEM_BUDGET", 2)
    frames = [*OPEN, item_frame("command_execution", "item_0"), message("item_1", phase="commentary")]
    closed = command(0, 7, "failed", id="item_0")
    overflow = command(2, 5, "failed", id="item_2")
    state = run_frames([*frames, overflow, closed, END])
    summary = state.command_summary("task_fixture", "s")
    assert summary.total == summary.failed == 2 and summary.incomplete and not summary.pending
    assert summary.first_identified.exit_code == summary.last_exit == 7
    assert finalize_codex_turn(state)[0] == "end_turn"
    over = run_frames([*frames, closed, overflow, END]).command_summary("task_fixture", "s")
    assert over.incomplete and over.first_identified.exit_code == 7 and over.last_exit is None
