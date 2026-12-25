"""Offline Registry cutpoints. Only synthetic turns in a caller-owned home."""

from __future__ import annotations

import asyncio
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

    async def synthetic(self, session, task):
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
        return payload

    FakeAdapter.run_turn = synthetic
    reg._persist_receipt = checkpoint
    if boundary == "committed":
        reg._publish_receipt = lambda row: os._exit(73)
    sent = await reg.dispatch_task("fake", "fixture", str(home), metadata={"ticket": "demo"})
    await reg.wait_task(sent["task_id"], timeout_sec=5)
    raise AssertionError("missed crash checkpoint")


if __name__ == "__main__":
    asyncio.run(main())
