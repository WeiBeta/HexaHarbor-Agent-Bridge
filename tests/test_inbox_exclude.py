from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from mcp import ClientSession, StdioServerParameters, stdio_client

from agent_bridge.adapters.fake import FakeAdapter
from agent_bridge.models import Task, TaskStatus, TurnResult, iso, utcnow
from agent_bridge.paths import state_path
from agent_bridge.persist import atomic_write_json
from agent_bridge.registry import Registry
from agent_bridge.server import mcp


def _read_state(home: Path) -> dict[str, Any]:
    return json.loads(state_path(home).read_text(encoding="utf-8"))


def _write_rows(home: Path, rows: list[dict[str, Any]]) -> None:
    home.mkdir(parents=True, exist_ok=True)
    atomic_write_json(state_path(home), {"sessions": [], "tasks": rows})


def _terminal_row(
    registry: Registry,
    tmp_path: Path,
    task_id: str,
    *,
    base: datetime,
    finished_offset: float,
    agent: str = "fake",
    metadata: dict[str, str] | None = None,
    status: TaskStatus = TaskStatus.completed,
    stop_reason: str = "end_turn",
    inbox_home: str | None = None,
) -> dict[str, Any]:
    stamp = iso(base + timedelta(seconds=finished_offset))
    return Task(
        task_id=task_id,
        session_id=f"sess_{task_id}",
        agent=agent,
        message=f"fixture {task_id}",
        cwd=str(tmp_path),
        status=status,
        stop_reason=stop_reason,
        metadata={"ticket_id": task_id} if metadata is None else metadata,
        created_at=stamp,
        finished_at=stamp,
        settled=True,
        acked=False,
        inbox_home=registry._inbox_home if inbox_home is None else inbox_home,
        last_tool="fixture_tool" if stop_reason == "needs_verification" else None,
    ).model_dump(mode="json")


def _running_row(
    registry: Registry,
    tmp_path: Path,
    task_id: str,
    *,
    base: datetime,
    offset: float = 0.0,
    agent: str = "fake",
    metadata: dict[str, str] | None = None,
    inbox_home: str | None = None,
) -> dict[str, Any]:
    stamp = iso(base + timedelta(seconds=offset))
    return Task(
        task_id=task_id,
        session_id=f"sess_{task_id}",
        agent=agent,
        message=f"fixture {task_id}",
        cwd=str(tmp_path),
        status=TaskStatus.running,
        metadata={"ticket_id": task_id} if metadata is None else metadata,
        created_at=stamp,
        started_at=stamp,
        settled=False,
        acked=False,
        inbox_home=registry._inbox_home if inbox_home is None else inbox_home,
        owner_pid=registry._owner_pid,
        owner_create_time=registry._owner_create_time,
    ).model_dump(mode="json")


@pytest.mark.parametrize(
    ("case", "exclude", "expected_id", "expected_remaining", "expected_active"),
    [
        ("ab", "omitted", "task_a", 1, 0),
        ("ab", ["task_a"], "task_b", 0, 0),
        ("ab", ["task_a", "task_b"], None, 0, 0),
        ("running_b", ["task_a"], None, 0, 1),
        ("abc", ["task_a", "task_a", "unknown"], "task_b", 1, 0),
        ("tie", "omitted", "task_a", 1, 0),
        ("tie", ["task_a"], "task_b", 0, 0),
    ],
)
async def test_exclusion_table_and_unchanged_listing(
    bridge_home: Path,
    tmp_path: Path,
    case: str,
    exclude: str | list[str],
    expected_id: str | None,
    expected_remaining: int,
    expected_active: int,
) -> None:
    registry = Registry.create(bridge_home)
    base = utcnow() - timedelta(hours=2)
    if case == "running_b":
        rows = [
            _terminal_row(registry, tmp_path, "task_a", base=base, finished_offset=10),
            _running_row(registry, tmp_path, "task_b", base=base, offset=20),
        ]
    elif case == "tie":
        rows = [
            _terminal_row(registry, tmp_path, "task_a", base=base, finished_offset=10),
            _terminal_row(registry, tmp_path, "task_b", base=base, finished_offset=10),
        ]
    else:
        ids = ("task_a", "task_b", "task_c") if case == "abc" else ("task_a", "task_b")
        rows = [
            _terminal_row(registry, tmp_path, task_id, base=base, finished_offset=10 * (index + 1))
            for index, task_id in enumerate(ids)
        ]
    _write_rows(bridge_home, rows)
    await registry.start()
    try:
        before = state_path(bridge_home).read_bytes()
        if exclude == "omitted":
            event = await registry.wait_next_event(1)
        else:
            assert isinstance(exclude, list)
            event = await registry.wait_next_event(1, exclude_task_ids=exclude)
        if expected_id is None:
            assert event == {"event": "timeout", "active_count": expected_active, "unacked_remaining": 0}
        else:
            assert event["event"] == "task_done"
            assert event["task_id"] == expected_id
            assert event["active_count"] == expected_active
            assert event["unacked_remaining"] == expected_remaining
        listed = (await registry.list_active_tasks())["tasks"]
        assert {item["task_id"] for item in listed} == {row["task_id"] for row in rows}
        assert all(item["acked"] is False for item in listed)
        persisted = _read_state(bridge_home)["tasks"]
        assert all(row["acked"] is False for row in persisted)
        assert state_path(bridge_home).read_bytes() == before
    finally:
        await registry.stop()


async def test_omitted_null_empty_and_invalid_string_semantics(bridge_home: Path, tmp_path: Path) -> None:
    registry = Registry.create(bridge_home)
    base = utcnow() - timedelta(hours=2)
    rows = [
        _terminal_row(registry, tmp_path, f"task_{suffix}", base=base, finished_offset=offset)
        for suffix, offset in (("a", 10), ("b", 20), ("c", 30))
    ]
    _write_rows(bridge_home, rows)
    await registry.start()
    try:
        before = state_path(bridge_home).read_bytes()
        omitted = await registry.wait_next_event(1)
        explicit_null = await registry.wait_next_event(1, exclude_task_ids=None)
        empty = await registry.wait_next_event(1, exclude_task_ids=[])
        assert omitted == explicit_null == empty
        assert omitted["task_id"] == "task_a" and omitted["unacked_remaining"] == 2
        assert omitted["active_count"] == 0
        assert state_path(bridge_home).read_bytes() == before
        duplicates = await registry.wait_next_event(
            1, exclude_task_ids=["task_a", "task_a", "unknown", "foreign-home-id"]
        )
        assert duplicates["task_id"] == "task_b" and duplicates["unacked_remaining"] == 1
        assert state_path(bridge_home).read_bytes() == before
        with pytest.raises(TypeError, match="list"):
            await registry.wait_next_event(1, exclude_task_ids="task_a")
        assert state_path(bridge_home).read_bytes() == before
        assert all(row["acked"] is False for row in _read_state(bridge_home)["tasks"])

        assert not (await registry.ack_task("task_a"))["already_acked"]
        after_ack = await registry.wait_next_event(1, exclude_task_ids=["task_b"])
        assert after_ack["task_id"] == "task_c" and after_ack["unacked_remaining"] == 0
        assert [item["task_id"] for item in (await registry.list_active_tasks())["tasks"]] == [
            "task_b",
            "task_c",
        ]
        assert {row["task_id"]: row["acked"] for row in _read_state(bridge_home)["tasks"]} == {
            "task_a": True,
            "task_b": False,
            "task_c": False,
        }
    finally:
        await registry.stop()


async def test_waiting_for_new_completion_with_fixed_exclusion_and_simultaneous_ack(
    bridge_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()

    async def controlled(self: FakeAdapter, session: Any, task: Task) -> TurnResult:
        if task.message == "B":
            entered.set()
            await release.wait()
        return TurnResult(text=f"{task.message} done", native_session_id=session.session_id)

    monkeypatch.setattr(FakeAdapter, "run_turn", controlled)
    registry = Registry.create(bridge_home)
    peer = None
    waiters: list[asyncio.Task[dict]] = []
    await registry.start()
    try:
        first = await registry.dispatch_task("fake", "A", str(tmp_path), metadata={"ticket_id": "A"})
        assert (await registry.wait_task(first["task_id"], timeout_sec=5))["status"] == "completed"
        second = await registry.dispatch_task("fake", "B", str(tmp_path), metadata={"ticket_id": "B"})
        a_id, b_id = first["task_id"], second["task_id"]
        await asyncio.wait_for(entered.wait(), timeout=5)
        excluded = [a_id]
        waiters = [
            asyncio.create_task(registry.wait_next_event(4, exclude_task_ids=excluded)),
            asyncio.create_task(registry.wait_next_event(4, exclude_task_ids=[a_id])),
        ]
        await asyncio.sleep(0.05)
        assert all(not waiter.done() for waiter in waiters)
        excluded.append(b_id)
        await asyncio.sleep(0.05)
        assert all(not waiter.done() for waiter in waiters)
        listed = {item["task_id"]: item for item in (await registry.list_active_tasks())["tasks"]}
        assert set(listed) == {a_id, b_id}
        assert listed[a_id]["status"] == "completed" and listed[a_id]["acked"] is False
        assert listed[b_id]["status"] == "running" and listed[b_id]["acked"] is False
        release.set()
        one, two = await asyncio.wait_for(asyncio.gather(*waiters), timeout=5)
        for event in (one, two):
            assert event["task_id"] == b_id and event["status"] == "completed"
            assert event["active_count"] == 0 and event["unacked_remaining"] == 0
        assert all(row["acked"] is False for row in _read_state(bridge_home)["tasks"])

        peer = Registry.create(bridge_home)
        await peer.start()
        ack_one, ack_two = await asyncio.gather(registry.ack_task(b_id), peer.ack_task(b_id))
        assert sorted(ack["already_acked"] for ack in (ack_one, ack_two)) == [False, True]
        assert ack_one["acked_at"] == ack_two["acked_at"]
        assert [item["task_id"] for item in (await registry.list_active_tasks())["tasks"]] == [a_id]
        assert {row["task_id"]: row["acked"] for row in _read_state(bridge_home)["tasks"]} == {
            a_id: False,
            b_id: True,
        }
        assert not (await registry.ack_task(a_id))["already_acked"]
        assert (await registry.list_active_tasks())["tasks"] == []
    finally:
        release.set()
        for waiter in waiters:
            if not waiter.done():
                waiter.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await waiter
        if peer is not None:
            await peer.stop()
        await registry.stop()


async def test_cross_process_completion_wakes_filtered_waiter(
    bridge_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = Registry.create(bridge_home)
    base = utcnow() - timedelta(hours=2)
    _write_rows(bridge_home, [_terminal_row(registry, tmp_path, "task_a", base=base, finished_offset=10)])
    await registry.start()
    waiter: asyncio.Task[dict] | None = None
    proc: asyncio.subprocess.Process | None = None
    try:
        monkeypatch.setenv("AGENT_BRIDGE_FAKE_DELAY", "0")
        waiter = asyncio.create_task(
            registry.wait_next_event(6, exclude_task_ids=["task_a", "foreign-home-id", "unknown"])
        )
        await asyncio.sleep(0.15)
        assert not waiter.done()
        program = (
            "import asyncio,json,sys\n"
            "from pathlib import Path\n"
            "from agent_bridge.registry import Registry\n"
            "async def main():\n"
            "    r=Registry.create(Path(sys.argv[1]))\n"
            "    await r.start()\n"
            "    try:\n"
            "        sent=await r.dispatch_task('fake','from sibling',sys.argv[2],metadata={'ticket_id':'B'})\n"
            "        done=await r.wait_task(sent['task_id'],5)\n"
            "        print(json.dumps({'task_id':sent['task_id'],'status':done['status'],'persisted':done['persisted']}))\n"
            "    finally:\n"
            "        await r.stop()\n"
            "asyncio.run(main())\n"
        )
        env = {
            **os.environ,
            "AGENT_BRIDGE_HOME": str(bridge_home),
            "AGENT_BRIDGE_ENABLE_FAKE": "1",
            "AGENT_BRIDGE_FAKE_DELAY": "0",
            "AGENT_BRIDGE_PARENT_CONTEXT": "",
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        }
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            program,
            str(bridge_home),
            str(tmp_path),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=20)
        assert proc.returncode == 0, stderr.decode("utf-8", errors="replace")
        child = json.loads(stdout.decode("utf-8").strip().splitlines()[-1])
        assert child["status"] == "completed" and child["persisted"] is True
        event = await asyncio.wait_for(waiter, timeout=8)
        assert event["task_id"] == child["task_id"] and event["status"] == "completed"
        assert event["active_count"] == 0 and event["unacked_remaining"] == 0
        rows = {row["task_id"]: row for row in _read_state(bridge_home)["tasks"]}
        assert rows["task_a"]["acked"] is False and rows[child["task_id"]]["acked"] is False
        assert not (await registry.ack_task(child["task_id"]))["already_acked"]
        assert [item["task_id"] for item in (await registry.list_active_tasks())["tasks"]] == ["task_a"]
    finally:
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
        if waiter is not None and not waiter.done():
            waiter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await waiter
        await registry.stop()


async def test_foreign_home_and_agent_isolation(bridge_home: Path, tmp_path: Path) -> None:
    registry = Registry.create(bridge_home)
    base = utcnow() - timedelta(hours=2)
    rows = [
        _terminal_row(registry, tmp_path, "foreign_home", base=base, finished_offset=1, inbox_home="different-home"),
        _terminal_row(registry, tmp_path, "own_a", base=base, finished_offset=10),
        _terminal_row(registry, tmp_path, "codex_task", base=base, finished_offset=20, agent="codex"),
        _running_row(registry, tmp_path, "foreign_running", base=base, inbox_home="different-home"),
        _running_row(registry, tmp_path, "fake_running", base=base, offset=30),
        _running_row(registry, tmp_path, "codex_running", base=base, offset=40, agent="codex"),
    ]
    _write_rows(bridge_home, rows)
    await registry.start()
    try:
        listed = {item["task_id"] for item in (await registry.list_active_tasks())["tasks"]}
        assert listed == {"own_a", "codex_task", "fake_running", "codex_running"}
        fake_event = await registry.wait_next_event(
            1,
            filter_agent="fake",
            exclude_task_ids=["foreign_home", "foreign_running", "unknown"],
        )
        assert fake_event["task_id"] == "own_a" and fake_event["active_count"] == 1
        assert fake_event["unacked_remaining"] == 0
        timeout = await registry.wait_next_event(1, filter_agent="fake", exclude_task_ids=["own_a", "foreign_home"])
        assert timeout == {"event": "timeout", "active_count": 1, "unacked_remaining": 0}
        codex_event = await registry.wait_next_event(
            1, filter_agent="codex", exclude_task_ids=["own_a", "fake_running"]
        )
        assert codex_event["task_id"] == "codex_task" and codex_event["active_count"] == 1
        assert all(row["acked"] is False for row in _read_state(bridge_home)["tasks"])

        sibling = tmp_path / "sibling-home"
        sibling.mkdir()
        shutil.copyfile(state_path(bridge_home), state_path(sibling))
        other = Registry.create(sibling)
        await other.start()
        try:
            assert (await other.list_active_tasks())["tasks"] == []
            assert await other.wait_next_event(1, exclude_task_ids=["unknown"]) == {
                "event": "timeout",
                "active_count": 0,
                "unacked_remaining": 0,
            }
        finally:
            await other.stop()
    finally:
        await registry.stop()


async def test_tagged_unacked_tickets_survive_restart_in_order(
    bridge_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_FAKE_DELAY", "0")
    registry = Registry.create(bridge_home)
    await registry.start()
    try:
        first = await registry.dispatch_task("fake", "A", str(tmp_path), metadata={"ticket_id": "A"})
        a_id = first["task_id"]
        assert (await registry.wait_task(a_id, timeout_sec=5))["persisted"] is True
        await asyncio.sleep(0.05)
        second = await registry.dispatch_task("fake", "B", str(tmp_path), metadata={"ticket_id": "B"})
        b_id = second["task_id"]
        assert (await registry.wait_task(b_id, timeout_sec=5))["persisted"] is True
        rows = {row["task_id"]: row for row in _read_state(bridge_home)["tasks"]}
        assert rows[a_id]["metadata"] == {"ticket_id": "A"} and rows[a_id]["acked"] is False
        assert rows[b_id]["metadata"] == {"ticket_id": "B"} and rows[b_id]["acked"] is False
        assert rows[a_id]["finished_at"] < rows[b_id]["finished_at"]
    finally:
        await registry.stop()

    restarted = Registry.create(bridge_home)
    await restarted.start()
    try:
        listed = {item["task_id"]: item for item in (await restarted.list_active_tasks())["tasks"]}
        assert set(listed) == {a_id, b_id}
        assert all(item["acked"] is False for item in listed.values())
        first_event = await restarted.wait_next_event(1)
        assert first_event["task_id"] == a_id and first_event["unacked_remaining"] == 1
        assert all(row["acked"] is False for row in _read_state(bridge_home)["tasks"])
        assert not (await restarted.ack_task(a_id))["already_acked"]
        assert [item["task_id"] for item in (await restarted.list_active_tasks())["tasks"]] == [b_id]
        second_event = await restarted.wait_next_event(1)
        assert second_event["task_id"] == b_id and second_event["unacked_remaining"] == 0
        assert {row["task_id"]: row["acked"] for row in _read_state(bridge_home)["tasks"]} == {
            a_id: True,
            b_id: False,
        }
        assert not (await restarted.ack_task(b_id))["already_acked"]
        assert (await restarted.list_active_tasks())["tasks"] == []
    finally:
        await restarted.stop()


async def test_untagged_and_needs_verification_retention_rules(bridge_home: Path, tmp_path: Path) -> None:
    registry = Registry.create(bridge_home)
    base = utcnow() - timedelta(hours=2)
    rows = [
        _terminal_row(registry, tmp_path, "untagged_done", base=base, finished_offset=10, metadata={}),
        _terminal_row(
            registry,
            tmp_path,
            "needs_check",
            base=base,
            finished_offset=20,
            metadata={},
            status=TaskStatus.failed,
            stop_reason="needs_verification",
        ),
    ]
    _write_rows(bridge_home, rows)
    await registry.start()
    try:
        listed = (await registry.list_active_tasks())["tasks"]
        assert [item["task_id"] for item in listed] == ["needs_check"]
        event = await registry.wait_next_event(1, exclude_task_ids=["needs_check"])
        assert event == {"event": "timeout", "active_count": 0, "unacked_remaining": 0}
        assert all(row["acked"] is False for row in _read_state(bridge_home)["tasks"])
        event = await registry.wait_next_event(1)
        assert event["task_id"] == "needs_check" and event["stop_reason"] == "needs_verification"
        assert event["last_tool"] == "fixture_tool" and event["unacked_remaining"] == 0
        assert all(row["acked"] is False for row in _read_state(bridge_home)["tasks"])
        assert not (await registry.ack_task("needs_check"))["already_acked"]
        assert {row["task_id"]: row["acked"] for row in _read_state(bridge_home)["tasks"]} == {
            "untagged_done": False,
            "needs_check": True,
        }
        assert (await registry.list_active_tasks())["tasks"] == []
        assert (await registry.wait_next_event(1))["event"] == "timeout"
    finally:
        await registry.stop()


def _mcp_payload(result: Any) -> dict[str, Any]:
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        nested = structured.get("result")
        return nested if isinstance(nested, dict) else structured
    text = "".join(getattr(block, "text", "") for block in result.content)
    return json.loads(text)


async def test_schema_budget_and_isolated_stdio_mcp_parameter_passing(bridge_home: Path, tmp_path: Path) -> None:
    tools = await mcp.list_tools()
    assert len(tools) == 14
    payload = [tool.model_dump(by_alias=True, mode="json") for tool in tools]
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    assert len(encoded) <= 13_500
    schema = next(tool.input_schema for tool in tools if tool.name == "wait_next_event")
    excluded = schema["properties"]["exclude_task_ids"]
    assert excluded["default"] is None
    assert {"type": "array", "items": {"type": "string"}} in excluded["anyOf"]
    assert {"type": "null"} in excluded["anyOf"]

    seed = Registry.create(bridge_home)
    base = utcnow() - timedelta(hours=2)
    rows = [
        _terminal_row(seed, tmp_path, "task_a", base=base, finished_offset=10),
        _terminal_row(seed, tmp_path, "task_b", base=base, finished_offset=20),
    ]
    _write_rows(bridge_home, rows)
    env = {
        **os.environ,
        "AGENT_BRIDGE_HOME": str(bridge_home),
        "AGENT_BRIDGE_ENABLE_FAKE": "1",
        "AGENT_BRIDGE_PARENT_CONTEXT": "",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
    }
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", "from agent_bridge.server import mcp; mcp.run(transport='stdio')"],
        env=env,
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    async with (
        stdio_client(params) as (read_stream, write_stream),
        ClientSession(read_stream, write_stream) as session,
    ):
        await session.initialize()
        remote_tools = (await session.list_tools()).tools
        assert len(remote_tools) == 14
        wire_null = _mcp_payload(
            await session.call_tool(
                "wait_next_event", {"timeout_sec": 2, "filter_agent": None, "exclude_task_ids": None}
            )
        )
        assert wire_null["ok"] is True and wire_null["task_id"] == "task_a"
        wire_excluded = _mcp_payload(
            await session.call_tool(
                "wait_next_event",
                {"timeout_sec": 2, "filter_agent": "fake", "exclude_task_ids": ["task_a"]},
            )
        )
        assert wire_excluded["ok"] is True and wire_excluded["task_id"] == "task_b"
        assert wire_excluded["unacked_remaining"] == 0 and wire_excluded["active_count"] == 0
    assert all(row["acked"] is False for row in _read_state(bridge_home)["tasks"])
