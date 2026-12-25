"""Offline Registry cutpoints. Only synthetic turns in a caller-owned home."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from agent_bridge.adapters.fake import FakeAdapter
from agent_bridge.models import TurnResult
from agent_bridge.registry import Registry


async def main() -> None:
    home, boundary = Path(sys.argv[1]), sys.argv[2]
    reg = Registry.create(home)
    await reg.start()

    released = asyncio.Event()
    staged = asyncio.Event()

    async def synthetic(self, session, task):
        if task.message == "sibling":
            await asyncio.Event().wait()
        task.last_active_step = "tool 1 started"
        task.last_tool = "fixture"
        reg.save()
        assert await reg.flush_state()
        if boundary == "running":
            print(task.task_id, flush=True)
            await asyncio.to_thread(sys.stdin.readline)
            os._exit(73)
        return TurnResult(text="fixture outcome")

    stage = reg._persist_receipt

    async def checkpoint(task, session):
        if boundary == "before":
            os._exit(73)
        payload = await stage(task, session)
        assert payload is not None
        if boundary == "staged":
            os._exit(73)
        if boundary.startswith("public-"):
            staged.set()
            await released.wait()
        return payload

    FakeAdapter.run_turn = synthetic
    reg._persist_receipt = checkpoint
    if boundary == "committed":
        reg._publish_receipt = lambda row: os._exit(73)
    sent = await reg.dispatch_task("fake", "fixture", str(home), metadata={"ticket": "demo"})
    if boundary.startswith("public-"):
        from types import SimpleNamespace

        from agent_bridge import server

        tid = sent["task_id"]
        await asyncio.wait_for(staged.wait(), timeout=8)
        other = await reg.dispatch_task("fake", "sibling", str(home))
        assert other["persisted"] and await reg.flush_state()
        ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=reg))
        evidence = {
            "id": tid,
            "other": other["task_id"],
            "check": await server.check_task(ctx, tid),
            "get": await server.get_result(ctx, tid),
            "wait": await server.wait_task(ctx, tid, timeout_sec=0.01),
            "list": await server.list_active_tasks(ctx, False),
            "event": await server.wait_next_event(ctx, 1),
            "ack": await server.ack_task(ctx, tid),
        }
        print(json.dumps(evidence), flush=True)
        command = await asyncio.wait_for(asyncio.to_thread(sys.stdin.readline), timeout=20)
        if command.strip() != "commit":
            os._exit(73)
        released.set()
        assert (await reg.wait_task(tid, timeout_sec=5))["status"] == "completed"
        await reg.cancel_task(other["task_id"])
        await reg.stop()
        return
    await reg.wait_task(sent["task_id"], timeout_sec=5)
    raise AssertionError("missed crash checkpoint")


if __name__ == "__main__":
    asyncio.run(main())
