"""Disposable Registry process used to exercise hard restart boundaries."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_bridge import registry as registry_module
from agent_bridge.adapters import antigravity
from agent_bridge.agy_slots import select_active_slot
from agent_bridge.config import load_config
from agent_bridge.paths import state_path
from agent_bridge.registry import Registry

HARD_EXIT = 73


async def run(case_path: Path) -> None:
    case = json.loads(case_path.read_bytes())
    profile = case_path.parent.resolve()
    home = profile / "bridge"
    config = load_config(home)
    agy_slots = config.get("antigravity").agy_slots
    slot = next(slot for slot in agy_slots.slots if slot.name == case["slot"])
    clock = next(
        moment
        for offset in range(7)
        if select_active_slot(agy_slots, now=(moment := datetime.now(UTC) - timedelta(days=offset))) == slot
    )
    boundary = case["boundary"]
    workspace = profile / "work"
    messages = iter(case["native_events"])
    spawned = prompts = 0

    def hard_exit(label: str) -> None:
        print(json.dumps({"boundary": label, "spawns": spawned, "prompts": prompts}), flush=True)
        os._exit(HARD_EXIT)

    class CrashRegistry(Registry):
        async def _run_task(self, task_id: str) -> None:
            if boundary == "queued":
                hard_exit("queued")
            await asyncio.sleep(case.get("queue_delay", 0))
            await super()._run_task(task_id)

        def _write_state(self, own: dict[str, list[dict]]) -> None:
            offered_native = any(row.get("native_session_id") == case["native_id"] for row in own["sessions"])
            if boundary == "launch_write_failed" and any(
                row.get("agy_launch_attempted") is True for row in own["tasks"]
            ):
                raise OSError("synthetic launch checkpoint write failure")
            if boundary == "conflict_before_write" and any(
                row.get("agy_native_identity_conflict") for row in own["sessions"]
            ):
                hard_exit("conflict_before_write")
            if offered_native and boundary == "before_native_write":
                hard_exit("before_native_write")
            if offered_native and boundary == "write_failed":
                raise OSError("synthetic native checkpoint write failure")
            super()._write_state(own)

    async def spawn(*args, **kwargs):
        nonlocal spawned
        assert args[0] == "synthetic-agy"
        assert kwargs["cwd"] == str(workspace)
        if boundary == "before_spawn":
            hard_exit("before_spawn")
        spawned += 1
        if boundary == "legacy_buffered":
            assert await registry.flush_state()
        return proc

    async def next_line():
        await asyncio.sleep(case.get("stream_delay", 0))
        event = next(messages, None)
        if event is None:
            if boundary in {"after_init", "legacy_buffered"}:
                hard_exit(boundary)
            if boundary in {"conflict", "conflict_before_write", "result_only", "normal", "write_failed"}:
                return b""
            raise AssertionError("unexpected stage of synthetic AGY stream")
        return json.dumps(event).encode() + b"\n"

    async def no_op(*args):
        return None

    async def no_stderr(*args):
        return ""

    async def wait(*args):
        return 0

    def write_prompt(raw):
        nonlocal prompts
        assert json.loads(raw)["event"] == "user"
        prompts += 1

    proc = SimpleNamespace(
        pid=0,
        returncode=0,
        wait=wait,
        stdin=SimpleNamespace(write=write_prompt, drain=no_op, close=lambda: None),
        stdout=SimpleNamespace(readline=next_line),
    )
    with (
        patch.object(Path, "home", return_value=profile),
        patch.object(registry_module, "install_host_env"),
        patch.object(antigravity, "resolve_command", return_value=["synthetic-agy"]),
        patch.object(antigravity, "build_worker_env", return_value={}),
        patch.object(antigravity, "select_active_slot", side_effect=lambda cfg: select_active_slot(cfg, now=clock)),
        patch.object(antigravity.asyncio, "create_subprocess_exec", side_effect=spawn),
        patch.object(antigravity.AgyAdapter, "_drain_stderr", side_effect=no_stderr),
        patch.object(antigravity, "reap_subprocess", side_effect=no_op),
    ):
        registry = CrashRegistry(home, config, runtime_context="coordinator")
        await registry.start()
        try:
            ticket = await registry.dispatch_task(
                "antigravity",
                "synthetic prompt",
                str(workspace),
                user_requested=True,
                request_id=case["request_id"],
            )
            assert ticket["persisted"]
            await registry.wait_task(ticket["task_id"], timeout_sec=10)
            assert await registry.flush_state()
            assert len(json.loads(state_path(home).read_bytes())["tasks"]) == 1
            print(json.dumps({"boundary": "terminal", "spawns": spawned, "prompts": prompts}), flush=True)
        finally:
            await registry.stop()


if __name__ == "__main__":
    asyncio.run(run(Path(sys.argv[1])))
