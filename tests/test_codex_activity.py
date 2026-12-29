"""No CLI: synthetic exec pipes and empty native rollouts, under the private test home."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from agent_bridge import codex_activity
from agent_bridge.adapters import codex
from agent_bridge.adapters.codex import CodexAdapter
from agent_bridge.codex_activity import RolloutGrowth, reconnecting
from agent_bridge.config import AgentConfig
from agent_bridge.models import Session, Task
from agent_bridge.transcript import worker_silence_sec

THREAD = "12345678-9abc-4def-8123-010000000000"
DRIVES = "Attempting to perform the InitializeDefaultDrives operation on the 'FileSystem' provider failed."
SOCKET = "ERROR codex_api::endpoint::responses_websocket: failed to connect to Responses WebSocket stage=Unknown"
RETRY = "Reconnecting... 2/5 (stream interrupted)"
BEGIN = [{"type": "thread.started", "thread_id": THREAD}, {"type": "turn.started"}]
DONE = [
    {"type": "item.completed", "item": {"type": "agent_message", "text": "ok", "id": "msg", "phase": "final_answer"}},
    {"type": "turn.completed"},
]


def rollout(home, tid=THREAD):
    day = datetime.now().date().isoformat()
    folder = home / "sessions" / day.replace("-", "/")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"rollout-{day}T01-02-03-{tid}.jsonl"
    path.write_bytes(b"existing")
    return path


def test_metadata_only_growth_and_identity(tmp_path, monkeypatch):
    path = rollout(tmp_path)
    foreign = rollout(tmp_path, uuid4())
    probe = RolloutGrowth(tmp_path, THREAD)

    def forbidden(*args, **kwargs):
        pytest.fail("rollout content must never be opened")

    monkeypatch.setattr(Path, "open", forbidden)
    assert not probe.grew()  # existing history
    os.utime(path, None)
    with open(foreign, "ab") as stream:
        stream.write(b"foreign")
    assert not probe.grew()
    with open(path, "ab") as stream:
        stream.write(b"+")
    assert probe.grew()
    assert not probe.grew()
    with open(path, "wb") as stream:
        stream.write(b"x")
    assert not probe.grew()
    with open(path, "ab") as stream:
        stream.write(b"replacement-like")
    assert not probe.grew()


def test_late_creation_duplicate_and_replacement(tmp_path):
    sample = RolloutGrowth(tmp_path, THREAD)
    assert not sample.grew()
    path = rollout(tmp_path)
    assert not sample.grew()
    with path.open("ab") as stream:
        stream.write(b"+")
    assert sample.grew()
    second = path.with_name(path.name.replace("01-02-03", "02-03-04"))
    second.write_bytes(b"replacement")
    ambiguous = RolloutGrowth(tmp_path, THREAD)
    assert not ambiguous.grew() and ambiguous.stopped
    second.replace(path)
    assert not sample.grew() and sample.stopped


def test_recheck_unique_path_only_on_growth_and_latch_ambiguity(tmp_path, monkeypatch):
    path = rollout(tmp_path)
    growth = RolloutGrowth(tmp_path, THREAD)
    locate = growth._locate
    calls = []

    def discover():
        calls.append(1)
        return locate()

    monkeypatch.setattr(growth, "_locate", discover)
    assert not growth.grew()
    for _ in range(4):
        path.touch()
        assert not growth.grew()
    assert len(calls) == 1
    with path.open("ab") as stream:
        stream.write(b"+")
    assert growth.grew() and len(calls) == 2
    other = path.with_name(path.name.replace("01-02-03", "02-03-04"))
    other.write_bytes(b"second")
    with path.open("ab") as stream:
        stream.write(b"ambiguous")
    assert not growth.grew() and growth.stopped and len(calls) == 3
    other.unlink()
    with path.open("ab") as stream:
        stream.write(b"still ambiguous")
    assert not growth.grew() and len(calls) == 3


def test_no_hard_links_or_links(tmp_path):
    path = rollout(tmp_path)
    outside = tmp_path / "unrelated"
    outside.hardlink_to(path)
    sample = RolloutGrowth(tmp_path, THREAD)
    assert not sample.grew() and sample.stopped


def test_no_symlinked_home(tmp_path, monkeypatch):
    linked = tmp_path / "link"
    if os.name == "nt":
        # No link-creation privilege required. Model the attributes of a
        # Windows directory junction on this exact path component.
        import stat

        original = Path.lstat

        def indirect(self):
            if self == linked:
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return original(self)

        monkeypatch.setattr(Path, "lstat", indirect)
    else:
        linked.symlink_to(tmp_path, target_is_directory=True)
    redirected = RolloutGrowth(linked, THREAD)
    assert not redirected.grew() and redirected.stopped


@pytest.mark.parametrize(
    "text",
    [
        "retry",
        "Reconnecting...",
        "Reconnecting... 0/2",
        "Reconnecting... 7/3",
        "Reconnecting... 2/3 extra",
        "failed to connect",
        "log: " + RETRY,
        {},
        None,
    ],
)
def test_retry_requires_wire_shape(text):
    assert not reconnecting(text)


def feed(stream, *frames):
    for frame in frames:
        stream.feed_data(json.dumps(frame).encode() + b"\n")


@pytest.fixture
async def pipes(tmp_path, monkeypatch):
    streams = SimpleNamespace(
        pid=0,
        stdin=None,
        stderr=asyncio.StreamReader(),
        stdout=asyncio.StreamReader(),
        wait=AsyncMock(),
        returncode=0,
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=streams))
    monkeypatch.setattr(CodexAdapter, "_build_cmd", lambda *_: ["synthetic"])
    monkeypatch.setattr(CodexAdapter, "_worker_env", lambda _: {"CODEX_HOME": str(tmp_path)})
    cfg = AgentConfig(name="codex", protocol="codex", command=["synthetic"])
    adapter = CodexAdapter(cfg, tmp_path)
    session = Session(session_id="s", agent="codex", cwd=str(tmp_path))
    task = Task(task_id="t", session_id="s", agent="codex", message="test", cwd=str(tmp_path))
    return adapter, session, task, streams


@pytest.mark.parametrize("resume", [True, False])
async def test_stderr_retry_and_json_error_update_real_silence_clock(pipes, monkeypatch, resume):
    adapter, session, task, streams = pipes
    session.native_session_id = THREAD if resume else None
    current = [1.0]
    monkeypatch.setattr("agent_bridge.transcript.time", SimpleNamespace(monotonic=lambda: current[0]))
    marks = []
    real = codex.mark_worker_activity

    def observed(sid, home):
        real(sid, home)
        marks.append((sid, worker_silence_sec(sid, home)))

    monkeypatch.setattr(codex, "mark_worker_activity", observed)
    feed(streams.stdout, *BEGIN, {"type": "error", "message": RETRY})
    streams.stderr.feed_data(b"retry in tool log\nprefix " + SOCKET.encode() + b"\n" + SOCKET.encode()[:10])
    running = asyncio.create_task(adapter.run_turn(session, task))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert marks == [("s", 0.0)]
    current[0] += 10
    streams.stderr.feed_data(SOCKET[10:].encode() + b"\r\n")
    await asyncio.sleep(0)
    assert marks == [("s", 0.0)] * 2
    current[0] += 10
    feed(streams.stdout, {"type": "error", "message": "not " + RETRY})
    streams.stderr.feed_data(b"x" * 66000 + SOCKET.encode() + b"\n")
    await asyncio.sleep(0)
    assert worker_silence_sec("s", adapter.home) == 10
    assert worker_silence_sec("foreign", adapter.home) is None
    feed(streams.stdout, *DONE)
    streams.stdout.feed_eof()
    streams.stderr.feed_eof()
    result = await running
    assert RETRY in result.warnings and not result.benign_platform_noise
    assert len(marks) == 2


@pytest.mark.parametrize("resume", [True, False])
async def test_no_stdout_only_exact_thread_growth_refreshes_real_clock(pipes, tmp_path, monkeypatch, resume):
    adapter, session, task, streams = pipes
    session.native_session_id = THREAD if resume else None
    path = rollout(tmp_path)
    other = rollout(tmp_path, uuid4())
    monkeypatch.setattr(codex_activity, "_POLL_SEC", 0.02)
    original = RolloutGrowth.grew
    polls = asyncio.Queue()

    def sample(self):
        observed = original(self)
        loop.call_soon_threadsafe(polls.put_nowait, observed)
        return observed

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(RolloutGrowth, "grew", sample)
    stamps = []
    monkeypatch.setattr(codex, "mark_worker_activity", lambda sid, home: stamps.append((sid, home)))
    feed(streams.stdout, *BEGIN)
    running = asyncio.create_task(adapter.run_turn(session, task))
    try:
        assert not await asyncio.wait_for(polls.get(), 2)
        with other.open("ab") as stream:
            stream.write(b"other")
        assert not await asyncio.wait_for(polls.get(), 2)
        assert not stamps
        with path.open("ab") as stream:
            stream.write(b"new")
        assert await asyncio.wait_for(polls.get(), 2)
        assert not await asyncio.wait_for(polls.get(), 2)
        assert stamps == [(session.session_id, adapter.home)]
    finally:
        feed(streams.stdout, *DONE)
        streams.stdout.feed_eof()
        streams.stderr.feed_eof()
        result = await asyncio.wait_for(running, 3)
    assert result.stop_reason == "end_turn"
    assert not any(t.get_name() == f"codex-rollout-{task.task_id}" for t in asyncio.all_tasks())


async def test_conflicting_thread_never_credits_resume(pipes, monkeypatch):
    adapter, session, task, streams = pipes
    session.native_session_id = str(uuid4())
    monkeypatch.setattr(codex, "interrupt_then_reap", AsyncMock())
    feed(streams.stdout, *BEGIN, {"type": "error", "message": RETRY})
    streams.stdout.feed_eof()
    streams.stderr.feed_eof()
    result = await adapter.run_turn(session, task)
    assert result.error and not result.benign_platform_noise
    assert worker_silence_sec("s", adapter.home) is None


async def test_cancel_reaps_helpers(pipes, monkeypatch):
    adapter, session, task, streams = pipes
    reap = AsyncMock()
    monkeypatch.setattr(codex, "interrupt_then_reap", reap)
    feed(streams.stdout, *BEGIN)
    running = asyncio.create_task(adapter.run_turn(session, task))
    await asyncio.sleep(0)
    running.cancel()
    assert (await running).stop_reason == "cancelled"
    reap.assert_awaited_once()
    assert not adapter._procs
    assert not any(t.get_name() == f"codex-rollout-{task.task_id}" for t in asyncio.all_tasks())


def completed_command(**changes):
    row = {
        "type": "command_execution",
        "id": "item_1",
        "status": "completed",
        "exit_code": 0,
        "command": r'"C:\Program Files\PowerShell\7\pwsh.exe" -Command Test',
        "aggregated_output": DRIVES + "\r\n",
    }
    row.update(changes)
    return {"type": "item.completed", "item": row}


def deliver(streams, frames, stderr, *, order="early"):
    """Control which pipe record is observed first, independent of task scheduling."""

    def send_frames():
        feed(streams.stdout, *frames)
        streams.stdout.feed_eof()

    def send_stderr():
        streams.stderr.feed_data(stderr.encode("utf8"))
        streams.stderr.feed_eof()

    def after_read(read, send, *, eof=True):
        async def observe(*args):
            data = await read(*args)
            if eof == (not data):
                send()
            return data

        return observe

    if order == "late":
        streams.stdout.readline = after_read(streams.stdout.readline, send_stderr)
        send_frames()
    elif order == "split":
        # Observe the body, then turn.completed, and only then the unterminated record's EOF.
        streams.stderr.read = after_read(streams.stderr.read, send_frames, eof=False)
        streams.stdout.readline = after_read(streams.stdout.readline, streams.stderr.feed_eof)
        streams.stderr.feed_data(stderr.encode("utf8"))
    else:
        streams.stderr.read = after_read(streams.stderr.read, send_frames)
        send_stderr()


async def settle(pipes, frames, *, mxc=True, stderr=SOCKET, code=0):
    adapter, session, task, streams = pipes
    adapter._mxc_write = mxc
    streams.returncode = code
    deliver(streams, frames, stderr)
    return await adapter.run_turn(session, task)


@pytest.mark.parametrize("mxc", [True, False])
async def test_noise_grades_only_confirmed_evidence_without_editing_product(pipes, mxc):
    from agent_bridge.transcript import read_events

    result = await settle(
        pipes, [*BEGIN, completed_command(), *DONE], mxc=mxc, stderr="2026-12-29T01:02:03.123456Z " + SOCKET + "\r\n"
    )
    assert result.stop_reason == "end_turn" and result.error is None
    expected = {"responses_websocket": 1}
    if mxc:
        expected["mxc_default_drives"] = 1
    assert result.benign_platform_noise == expected
    assert all("benign" not in x and DRIVES not in x and SOCKET not in x for x in result.warnings)
    assert result.codex_commands.total == 1 and result.codex_commands.failed == 0
    raw = read_events("s", pipes[0].home)
    assert any(evt["data"].get("payload") == completed_command() for evt in raw)
    table = Path(__file__).parents[1] / "skills/agent-bridge/references/known-noise.md"
    body = table.read_text(encoding="utf8")
    assert 2 == sum(row.startswith("| `") for row in body.splitlines()) <= 10
    assert DRIVES in body and SOCKET in body


@pytest.mark.parametrize("suffix", [" ", "SECRET", "\u200b", "\r", "\r\r\n", "\n\n", "\nerror", "\x1b[0m", "!"])
async def test_noise_not_classified_by_partial_body(pipes, suffix):
    result = await settle(
        pipes, [*BEGIN, completed_command(aggregated_output=DRIVES + suffix), *DONE], stderr=SOCKET + suffix
    )
    assert not result.benign_platform_noise


@pytest.mark.parametrize(
    "changes",
    [
        {"command": "echo pwsh"},
        {"command": "xpWsh"},
        {"command": "pwsh-wrapper"},
        {"command": None},
        {"command": "pwsh.exeX"},
        {"aggregated_output": " " + DRIVES},
        {"aggregated_output": DRIVES.lower()},
        {"aggregated_output": "other\n" + DRIVES},
        {"aggregated_output": DRIVES[:-1]},
        {"aggregated_output": None},
        {"exit_code": False},
        {"exit_code": None},
        {"exit_code": 1},
        {"status": "failed"},
        {"status": None},
        {"status": "in_progress"},
        {"truncated": True},
        {"error": "boom"},
        {"output_truncated": True},
        {"output_clipped": True},
        {"thread_id": str(uuid4())},
    ],
)
async def test_drive_requires_this_exact_successful_command(pipes, changes):
    result = await settle(pipes, [*BEGIN, completed_command(**changes), *DONE], stderr="")
    assert not result.benign_platform_noise


@pytest.mark.parametrize(
    "diagnostic",
    [
        "prefix " + SOCKET,
        SOCKET[:-1],
        SOCKET.lower(),
        "\x1b[31m" + SOCKET,
        "ignored\n" + SOCKET,
        "2026 " + SOCKET,
        SOCKET.replace("Unknown", "Unauthorized"),
        SOCKET + "\nauthorization: Bearer sk-test1234567890",
        SOCKET + "\n" + SOCKET,
    ],
)
async def test_websocket_never_matches_other_or_mixed_diagnostics(pipes, diagnostic):
    result = await settle(pipes, [*BEGIN, *DONE], stderr=diagnostic)
    assert not result.benign_platform_noise
    assert "sk-test" not in result.model_dump_json()


@pytest.mark.parametrize(
    "prefix,end,code",
    [
        ([], DONE, 0),
        (BEGIN, DONE[:-1], 0),
        (BEGIN, DONE, 1),
        (BEGIN, [*DONE, *DONE], 0),
        (BEGIN, [{"type": "turn.failed", "error": {"message": "token=secretValue"}}], 1),
        (BEGIN, [{"type": "error", "message": "token=secretValue"}, *DONE], 0),
        (BEGIN, [{"type": "item.started", "item": {"id": "pending", "type": "command_execution"}}, *DONE], 0),
        (BEGIN, [{"type": "turn.completed", "truncated": True}], 0),
        (BEGIN, [completed_command(id="failed", status="failed", exit_code=1), *DONE], 0),
    ],
)
async def test_unknown_or_failed_completion_cannot_relabel_noise(pipes, prefix, end, code):
    result = await settle(pipes, [*prefix, completed_command(), *end], code=code)
    assert not result.benign_platform_noise
    assert "secretValue" not in result.model_dump_json()
    if code:
        assert result.error and result.stop_reason != "end_turn"


async def test_clipping_never_creates_a_protocol_header(pipes):
    result = await settle(pipes, [*BEGIN, completed_command(), *DONE], stderr="x" * codex.STDERR_TAIL_LIMIT + SOCKET)
    assert not result.benign_platform_noise
    assert any("stderr" in warning for warning in result.warnings)


@pytest.mark.parametrize(
    "item,order,certified",
    [
        (None, "early", True),
        (None, "late", False),
        (None, "split", False),
        (
            {"type": "file_change", "status": "failed", "changes": [{"kind": "update", "path": "demo.txt"}]},
            "early",
            False,
        ),
        ({"type": "mcp_tool_call", "status": "failed", "error": {"message": "fixture failure"}}, "early", False),
        ({"type": "collab_tool_call", "status": "failed", "agents_states": {}}, "early", False),
        ({"type": "mcp_tool_call", "status": "completed", "error": {"message": "fault"}}, "early", False),
        ({"type": "collab_tool_call", "status": "interrupted"}, "early", False),
        (
            {"type": "collab_tool_call", "status": "completed", "agents_states": {"child": {"status": "errored"}}},
            "early",
            False,
        ),
        ({"type": "tool_call", "tool": "synthetic", "status": "failed"}, "early", False),
        ({"type": "file_change", "status": "completed", "changes": []}, "early", True),
        ({"type": "mcp_tool_call", "status": "completed", "error": None, "result": {"content": []}}, "early", True),
        ({"type": "collab_tool_call", "status": "completed", "agents_states": {}}, "early", True),
    ],
)
async def test_noise_has_safe_receipt_and_result_projection(
    pipes, bridge_home, tmp_path, monkeypatch, item, order, certified
):
    from agent_bridge.paths import receipt_path
    from agent_bridge.registry import Registry
    from agent_bridge.transcript import read_events

    adapter, _, _, streams = pipes
    adapter.home = bridge_home
    monkeypatch.setattr("agent_bridge.registry.install_host_env", lambda *_: None)
    reg = Registry.create(bridge_home)
    reg.config.get("codex").codex_gateway_passthrough = False
    items = []
    if item:
        if item["type"] == "mcp_tool_call":
            items.append(
                {"type": "item.started", "item": {"id": "tool", "type": item["type"], "status": "in_progress"}}
            )
        items.append({"type": "item.completed", "item": {"id": "tool", **item}})
    deliver(streams, [*BEGIN, *items, *DONE], SOCKET if order == "split" else SOCKET + "\n", order=order)
    await reg.start()
    try:
        ticket = await reg.dispatch_task("codex", "fake", str(tmp_path), readonly=True, user_requested=True)
        task_id = ticket["task_id"]
        await reg.wait_task(task_id, 4)
        receipt = json.loads(receipt_path(task_id, bridge_home).read_text(encoding="utf-8"))
        result = await reg.get_result(task_id)

        expected = {"responses_websocket": 1} if certified else None
        assert receipt.get("benign_platform_noise") == result.get("benign_platform_noise") == expected
        payloads = [row["data"].get("payload") for row in read_events(ticket["session_id"], bridge_home)]
        assert all(frame in payloads for frame in items)
        assert result["warnings"] == [] and result["error"] is None and result["status"] == "completed"
        assert result["result_text"] == "ok" and SOCKET not in json.dumps(receipt)
    finally:
        await reg.stop()


@pytest.mark.parametrize(
    "item",
    [
        {"type": "file_change", "status": "failed"},
        {"type": "mcp_tool_call", "status": "failed"},
        {"type": "collab_tool_call", "status": "failed"},
        {"type": "sub_agent_activity", "kind": "interrupted"},
    ],
)
async def test_tool_failure_cannot_be_hidden_by_a_clean_drive_command(pipes, item):
    failure = {"type": "item.completed", "item": {"id": "failed", **item}}
    result = await settle(pipes, [*BEGIN, failure, completed_command(), *DONE], stderr="")
    assert result.stop_reason == "end_turn" and result.error is None
    assert not result.benign_platform_noise


async def test_later_completion_cannot_erase_a_reported_failure(pipes):
    item = {"type": "mcp_tool_call", "status": "in_progress", "id": "synthetic"}
    start = {"type": "item.started", "item": item}
    update = {"type": "item.updated", "item": {**item, "error": {"message": "failure"}}}
    end = {"type": "item.completed", "item": {**item, "status": "completed", "error": None}}
    result = await settle(pipes, [*BEGIN, start, update, end, *DONE])
    assert not result.benign_platform_noise
    assert result.stop_reason == "end_turn" and result.error is None


@pytest.mark.parametrize("kind", ["silent", "retry", "rollout", "ambiguous", "ambiguous_resume"])
async def test_registry_watchdog_distinguishes_stall_and_absolute_cap(pipes, bridge_home, tmp_path, monkeypatch, kind):
    from agent_bridge.registry import Registry

    _, _, _, streams = pipes
    path = rollout(tmp_path)
    monkeypatch.setattr("agent_bridge.registry.install_host_env", lambda *_: None)
    monkeypatch.setattr("agent_bridge.registry.STALL_POLL_SEC", 0.05)
    monkeypatch.setattr(codex_activity, "_POLL_SEC", 0.03)
    stopped = asyncio.Event()
    ambiguous = kind in ("ambiguous", "ambiguous_resume")
    bound = asyncio.Event()
    if ambiguous:
        original = RolloutGrowth.grew
        loop = asyncio.get_running_loop()

        def sample(growth):
            observed = original(growth)
            if growth.previous is not None:
                loop.call_soon_threadsafe(bound.set)
            return observed

        monkeypatch.setattr(RolloutGrowth, "grew", sample)
    if kind == "ambiguous_resume":
        run = CodexAdapter.run_turn

        async def resume(self, session, task):
            session.native_session_id = THREAD
            return await run(self, session, task)

        monkeypatch.setattr(CodexAdapter, "run_turn", resume)

    async def stop(proc):
        assert proc is streams
        streams.stdout.feed_eof()
        streams.stderr.feed_eof()
        stopped.set()

    async def produce():
        if ambiguous:
            await asyncio.wait_for(bound.wait(), 3)
            path.with_name(f"{path.stem}_{uuid4()}.jsonl").write_bytes(b"distinct")
        while not stopped.is_set():
            if kind == "retry":
                feed(streams.stdout, {"type": "error", "message": RETRY})
            elif kind == "rollout" or ambiguous:
                with path.open("ab") as stream:
                    stream.write(b"+")
            await asyncio.sleep(0.12)

    monkeypatch.setattr(codex, "interrupt_then_reap", stop)
    reg = Registry.create(bridge_home)
    agent = reg.config.get("codex")
    agent.codex_gateway_passthrough = False
    agent.stall_timeout_sec = 1
    agent.turn_timeout_sec = 2
    feed(streams.stdout, *BEGIN)
    await reg.start()
    writer = asyncio.create_task(produce())
    try:
        ticket = await reg.dispatch_task("codex", "quiet", str(tmp_path), readonly=True, user_requested=True)
        ended = await reg.wait_task(ticket["task_id"], 7)
        assert ended["stop_reason"] == ("stalled" if kind == "silent" or ambiguous else "timed_out"), ended
        assert ended["status"] == "failed" and not ended.get("benign_platform_noise")
        assert stopped.is_set()
    finally:
        stopped.set()
        await writer
        await reg.stop()


@pytest.mark.parametrize("different", [True, False])
async def test_start_evidence_cannot_transfer_to_different_command(pipes, different):
    start = {
        "type": "item.started",
        "item": {"type": "command_execution", "id": "item_1", "command": "cmd /c build", "status": "in_progress"},
    }
    if different:
        start["item"]["id"] = "unfinished"
    result = await settle(pipes, [*BEGIN, start, completed_command(), *DONE], stderr="")
    assert not result.benign_platform_noise


async def test_real_error_keeps_existing_redacted_entry(pipes):
    outcome = await settle(pipes, [], stderr=SOCKET + "\nAuthorization: Bearer test_credential", code=1)
    assert not outcome.benign_platform_noise and outcome.error is not None
    assert "test_credential" not in outcome.error and "redacted" in outcome.error
    assert SOCKET in outcome.error
    assert "codex exited with code 1" in outcome.warnings


async def test_conflicting_command_layers_are_not_accepted(pipes):
    frame = dict(completed_command(), command="cmd /c echo pwsh")
    result = await settle(pipes, [*BEGIN, frame, *DONE], stderr="")
    assert not result.benign_platform_noise


async def test_closing_the_turn_or_cancelling_while_stat_is_in_flight_never_marks(monkeypatch, tmp_path):
    from agent_bridge.codex_exec import CodexTurnState, apply_codex_event

    state = CodexTurnState()
    for obj in BEGIN:
        apply_codex_event(state, obj)
    marks = []

    async def late_sample(*_args):
        apply_codex_event(state, DONE[-1])
        return True

    monkeypatch.setattr(asyncio, "to_thread", late_sample)
    await codex_activity.watch_rollout(tmp_path, state, lambda: marks.append(1), 1)
    assert not marks


async def test_long_error_tails_do_not_forge_fresh_lines(pipes, monkeypatch):
    adapter, session, task, streams = pipes
    observed = []
    monkeypatch.setattr(codex, "mark_worker_activity", lambda *_: observed.append(1))
    feed(streams.stdout, *BEGIN)
    running = asyncio.create_task(adapter.run_turn(session, task))
    try:
        await asyncio.sleep(0)
        for segment in [b"secret" * 5000, SOCKET.encode(), b"\nretry\n", b"warning", b"\n", SOCKET.encode()]:
            streams.stderr.feed_data(segment)
            await asyncio.sleep(0)
        assert not observed
    finally:
        feed(streams.stdout, *DONE)
        streams.stdout.feed_eof()
        streams.stderr.feed_eof()
        await running


def test_v7_resume_uses_native_date_and_bounded_lookup(tmp_path, monkeypatch):

    start = datetime.now() - timedelta(days=125)
    uid = UUID(int=(int(start.timestamp() * 1000) << 80) | (7 << 76) | (2 << 62))
    day = start.date().isoformat()
    folder = tmp_path / "sessions" / day.replace("-", "/")
    folder.mkdir(parents=True)
    path = folder / f"rollout-{day}T09-08-07-{uid}.jsonl"
    path.write_bytes(b"+")
    sample = RolloutGrowth(tmp_path, str(uid))
    assert not sample.grew()
    with path.open("ab") as stream:
        stream.write(b"update")
    assert sample.grew()
    monkeypatch.setattr(codex_activity, "_MAX_ENTRIES", 0)
    capped = RolloutGrowth(tmp_path, str(uid))
    assert not capped.grew() and capped.stopped


def test_mocked_windows_reparse_point_is_ineligible(tmp_path, monkeypatch):
    import stat

    path = rollout(tmp_path)
    original = Path.lstat

    def indirect(self):
        if self == path.parent:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return original(self)

    monkeypatch.setattr(Path, "lstat", indirect)
    sample = RolloutGrowth(tmp_path, THREAD)
    assert not sample.grew() and sample.stopped


async def test_retry_must_belong_to_active_turn_and_matching_envelope(pipes, monkeypatch):
    adapter, session, task, streams = pipes
    marks = []
    monkeypatch.setattr(codex, "mark_worker_activity", lambda *_: marks.append(1))
    retry = {"type": "error", "message": RETRY}
    feed(
        streams.stdout,
        retry,
        *BEGIN,
        {**retry, "session_id": "foreign"},
        {**retry, "will_retry": False},
        {"type": "error", "message": "reconnect socket"},
        {**retry, "message": "prefix " + RETRY},
        *DONE,
        retry,
    )
    streams.stdout.feed_eof()
    streams.stderr.feed_eof()
    await adapter.run_turn(session, task)
    assert not marks


@pytest.mark.parametrize(
    "timestamp",
    [
        "2026-02-31T02:04:05.111111Z ",
        "invalid ",
        "2026-02-01T02:04:05.111111Z  ",
        "2026-02-01T02:04:05.111111+00:00 ",
        "2026-02-01T02:04:05.111111Z extra ",
    ],
)
async def test_invalid_logging_prefix_never_qualifies(pipes, timestamp):
    result = await settle(pipes, [*BEGIN, *DONE], stderr=timestamp + SOCKET)
    assert not result.benign_platform_noise


@pytest.mark.parametrize("terminal", [{"status": "failed"}, {"status": "unknown"}, {"error": {"message": "ambiguous"}}])
async def test_mixed_terminal_evidence_stays_ungraded(pipes, terminal):
    result = await settle(pipes, [*BEGIN, *DONE[:-1], {**DONE[-1], **terminal}])
    assert not result.benign_platform_noise


async def test_activity_markers_do_not_persist_diagnostic_bytes(pipes):
    adapter, session, task, streams = pipes
    streams.stderr.feed_data((SOCKET + "\n").encode())
    streams.stderr.feed_eof()
    streams.returncode = 2
    streams.stdout.feed_eof()
    result = await adapter.run_turn(session, task)
    assert result.error == SOCKET and not result.benign_platform_noise


@pytest.mark.parametrize("exit_code", [0, 1])
async def test_success_in_another_command_cannot_relabel_a_pwsh_failure(pipes, exit_code):
    failed = completed_command(exit_code=exit_code, status="failed")
    ok = completed_command(id="second", aggregated_output="ok")
    result = await settle(pipes, [*BEGIN, failed, ok, *DONE])
    assert not result.benign_platform_noise
    assert result.codex_commands.failed == 1


def test_noise_bodies_are_frozen():
    from agent_bridge.diagnostics import _DRIVES, _WEBSOCKET

    assert (_DRIVES, _WEBSOCKET) == (DRIVES, SOCKET)


async def test_concurrent_resume_cannot_attribute_shared_growth(tmp_path, monkeypatch):
    from agent_bridge.codex_exec import CodexTurnState, apply_codex_event

    monkeypatch.setattr(codex_activity, "_POLL_SEC", 0.01)
    path = rollout(tmp_path)
    first_poll = asyncio.Event()
    calls = []
    original = RolloutGrowth.grew
    loop = asyncio.get_running_loop()

    def sample(probe):
        value = original(probe)
        loop.call_soon_threadsafe(first_poll.set)
        return value

    monkeypatch.setattr(RolloutGrowth, "grew", sample)

    async def capture():
        state = CodexTurnState()
        for obj in BEGIN:
            apply_codex_event(state, obj)
        await codex_activity.watch_rollout(tmp_path, state, lambda: calls.append(1), 1)

    original_watch = asyncio.create_task(capture())
    await asyncio.wait_for(first_poll.wait(), 2)
    duplicate = asyncio.create_task(capture())
    try:
        await asyncio.sleep(0)
        with path.open("ab") as stream:
            stream.write(b"ineligible")
        await asyncio.sleep(0.05)
        assert not calls
    finally:
        for observer in (duplicate, original_watch):
            observer.cancel()
        await asyncio.gather(duplicate, original_watch, return_exceptions=True)
    assert not codex_activity._observers


def test_multiple_native_rollout_ids_for_one_thread_are_ambiguous(tmp_path):
    file = rollout(tmp_path)
    alias = file.with_name(f"{file.stem}_{uuid4()}.jsonl")
    alias.write_bytes(b"ambiguous")
    growth = RolloutGrowth(tmp_path, THREAD)
    assert not growth.grew() and growth.stopped


@pytest.mark.parametrize(
    "shell",
    [
        r"'C:\Program Files\PowerShell\7\pwsh.exe' -Command echo",
        "pwsh.exe -Command echo",
        "pwsh -NoProfile -Command echo",
    ],
)
async def test_pwsh_native_quoting_and_same_item_gate(pipes, shell):
    end = completed_command(command=shell)
    start = {
        "type": "item.started",
        "item": {**end["item"], "status": "in_progress", "exit_code": None, "aggregated_output": ""},
    }
    result = await settle(pipes, [*BEGIN, start, end, *DONE], stderr="")
    assert result.benign_platform_noise == {"mxc_default_drives": 1}


async def test_conflicting_start_even_with_same_shell_stays_ungraded(pipes):
    start = {
        "type": "item.started",
        "item": {
            "id": "item_1",
            "type": "command_execution",
            "command": "pwsh.exe -Command Other",
            "status": "in_progress",
        },
    }
    result = await settle(pipes, [*BEGIN, start, completed_command(), *DONE], stderr="")
    assert not result.benign_platform_noise


@pytest.mark.parametrize("error", ["real error", SOCKET + "\nother issue", SOCKET + "\n" + SOCKET])
async def test_mixed_channel_errors_do_not_certify_either_gate(pipes, error):
    result = await settle(pipes, [*BEGIN, completed_command(), *DONE], stderr=error)
    assert not result.benign_platform_noise


async def test_read_only_mxc_is_a_per_spawn_route_not_a_thread_trait(pipes, monkeypatch):
    adapter, _, task, _ = pipes
    task.readonly = True
    monkeypatch.setattr(
        adapter, "_build_cmd", lambda *_: ["synthetic", "exec", "--sandbox", "read-only", "-c", 'windows.sandbox="mxc"']
    )
    result = await settle(pipes, [*BEGIN, completed_command(), *DONE], mxc=False, stderr="")
    if codex.sys.platform == "win32":
        assert result.benign_platform_noise == {"mxc_default_drives": 1}
    else:
        assert not result.benign_platform_noise


async def test_read_only_request_alone_does_not_certify_mxc(pipes):
    pipes[2].readonly = True
    result = await settle(pipes, [*BEGIN, completed_command(), *DONE], mxc=False, stderr="")
    assert not result.benign_platform_noise


async def test_clipped_start_does_not_certify_related_drive_candidate(pipes):
    start = {
        "type": "item.started",
        "item": {
            "id": "item_1",
            "type": "command_execution",
            "command": "pwsh -Command fixture",
            "status": "in_progress",
            "output_truncated": True,
        },
    }
    result = await settle(pipes, [*BEGIN, start, completed_command(command="pwsh -Command fixture"), *DONE])
    assert not result.benign_platform_noise


async def test_an_earlier_failed_command_gates_a_matching_later_completion(pipes):
    earlier = completed_command(id="different", status="failed", exit_code=2, aggregated_output="other")
    result = await settle(pipes, [*BEGIN, earlier, completed_command(), *DONE])
    assert not result.benign_platform_noise


async def test_single_known_error_in_agent_prose_is_still_product_text(pipes):
    answer = {
        "type": "item.completed",
        "item": {"type": "agent_message", "text": SOCKET, "id": "message", "phase": "final_answer"},
    }
    result = await settle(pipes, [*BEGIN, answer, DONE[-1]], stderr="")
    assert not result.benign_platform_noise
    assert result.text == SOCKET


@pytest.mark.parametrize("item", [{"exit_code": 0, "status": "failed"}, {"truncated": True}, {"exit_code": None}])
async def test_command_status_conflict_at_outer_layer_prevents_classification(pipes, item):
    completed = {**completed_command(), **item}
    result = await settle(pipes, [*BEGIN, completed, *DONE], stderr="")
    assert not result.benign_platform_noise


async def test_rollout_non_uuid_and_timestamp_overflow_are_not_product_errors(tmp_path):
    from agent_bridge.codex_exec import CodexTurnState, apply_codex_event

    for thread in ("chapter", "x/../y", "ffffffff-ffff-7fff-bfff-ffffffffffff"):
        state = CodexTurnState()
        apply_codex_event(state, dict(BEGIN[0], thread_id=thread))
        apply_codex_event(state, BEGIN[1])
        marks = []
        await asyncio.wait_for(codex_activity.watch_rollout(tmp_path, state, lambda marks=marks: marks.append(1), 1), 1)
        assert not marks


def test_windows_reparse_guard_in_file_slot(tmp_path, monkeypatch):
    import stat

    path = rollout(tmp_path)
    original = Path.lstat

    def indirect(self):
        if self == path:
            return SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        return original(self)

    monkeypatch.setattr(Path, "lstat", indirect)
    sample = RolloutGrowth(tmp_path, THREAD)
    assert not sample.grew() and sample.stopped
