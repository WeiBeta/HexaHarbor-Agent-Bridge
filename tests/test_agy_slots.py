from __future__ import annotations

import asyncio
import contextlib
import http.client
import io
import json
import os
import sqlite3
import struct
import subprocess
import sys
import threading
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import psutil
import pytest

from agent_bridge import agy_slot_worker, agy_slots
from agent_bridge.adapters.antigravity import AgyAdapter, agy_projects_dir
from agent_bridge.agy_quarantine import prune_quarantine, quarantine_stats
from agent_bridge.agy_slot_recovery import inspect_or_reconcile
from agent_bridge.agy_slot_worker import parse_rfc3339, run_cleanup_request, validate_loopback_address
from agent_bridge.agy_slots import (
    WORKER_COMMAND,
    CleanerExecutionResult,
    CleanerRequest,
    SlotCleanupConflictError,
    SlotConfigError,
    build_tier3_cleaner_command,
    build_tier3_settings,
    cleanup_agy_slot,
    compute_slot_schedule,
    describe_slots,
    execute_tier3_cleanup,
    select_active_slot,
)
from agent_bridge.config import (
    AgentConfig,
    AgySlotConfig,
    AgySlotSpec,
    load_config,
    resolve_rotation_timezone,
)
from agent_bridge.dashboard_server import DashboardRequestHandler
from agent_bridge.models import ProcState, Session, Task, TaskStatus
from agent_bridge.paths import state_path
from agent_bridge.persist import atomic_write_json

SLOT_A = AgySlotSpec(name="slotA", project_id="11111111-1111-4111-8111-111111111111")
SLOT_B = AgySlotSpec(name="slotB", project_id="22222222-2222-4222-8222-222222222222")
SLOT_C = AgySlotSpec(name="slotC", project_id="33333333-3333-4333-8333-333333333333")
EXTERNAL_PROJECT_ID = "99999999-9999-4999-8999-999999999999"


def _three_slot_cfg(**overrides: Any) -> AgySlotConfig:
    params: dict[str, Any] = {
        "enabled": True,
        "slots": [SLOT_A, SLOT_B, SLOT_C],
        "rotation_tz": "+08:00",
        "grace_hours": 24,
        "cleaner_mode": "cli_run_command",
        "cleaner_model": "gemini-3.8-flash-low",
    }
    params.update(overrides)
    return AgySlotConfig(**params)


def _write_slot_overlay(
    home: Path,
    *,
    enabled: bool = True,
    grace_hours: int = 24,
    cleaner_mode: str = "cli_run_command",
    rotation_policy: str = "grace_hours",
) -> None:
    home.mkdir(parents=True, exist_ok=True)
    toml = f"""
[agents.antigravity.agy_slots]
enabled = {"true" if enabled else "false"}
rotation_tz = "+08:00"
rotation_policy = "{rotation_policy}"
grace_hours = {grace_hours}
cleaner_mode = "{cleaner_mode}"
cleaner_model = "gemini-3.8-flash-low"

[[agents.antigravity.agy_slots.slots]]
name = "{SLOT_A.name}"
project_id = "{SLOT_A.project_id}"

[[agents.antigravity.agy_slots.slots]]
name = "{SLOT_B.name}"
project_id = "{SLOT_B.project_id}"

[[agents.antigravity.agy_slots.slots]]
name = "{SLOT_C.name}"
project_id = "{SLOT_C.project_id}"
"""
    (home / "agents.toml").write_text(toml.strip() + "\n", encoding="utf-8")


def _write_projects(projects_dir: Path, *, make_slot_c_non_empty: bool = False) -> None:
    projects_dir.mkdir(parents=True, exist_ok=True)
    for spec in (SLOT_A, SLOT_B, SLOT_C):
        (projects_dir / f"{spec.project_id}.json").write_text(
            json.dumps({"id": spec.project_id, "name": spec.name, "projectResources": {}}),
            encoding="utf-8",
        )
    if make_slot_c_non_empty:
        (projects_dir / f"{SLOT_C.project_id}.json").write_text(
            json.dumps(
                {
                    "id": SLOT_C.project_id,
                    "name": SLOT_C.name,
                    "projectResources": {"resources": [{"folderUri": "file:///C:/repo"}]},
                }
            ),
            encoding="utf-8",
        )


@pytest.fixture(autouse=True)
def isolated_profile(tmp_path, monkeypatch):
    profile = tmp_path / "os-home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: profile))
    _write_projects(agy_projects_dir())
    monkeypatch.setattr("agent_bridge.adapters.antigravity.discovered_agy_commands", lambda: [])
    monkeypatch.setattr(agy_slots.psutil, "pids", lambda: [])
    monkeypatch.setattr(
        "agent_bridge.agy_slots.build_worker_env",
        lambda *a, **kw: {
            "USERPROFILE": str(profile),
            "ANTIGRAVITY_LS_ADDRESS": "fixture-address",
            "antigravity_csrf_token": "fixture-marker",
            "KEEP_SYNTHETIC_SETTING": "yes",
        },
    )


def _json_req(server, method, path, *, csrf=None, payload=None, extra_headers=None):
    """Exercise the HTTP handler and JSON contract using an in-memory request/response."""
    handler = object.__new__(DashboardRequestHandler)
    handler.server = server
    handler.path = path
    body = json.dumps(payload).encode() if payload is not None else b""
    handler.rfile = io.BytesIO(body)
    host = f"127.0.0.1:{server.bound_port}"
    handler.headers = {
        "Host": host,
        "Origin": f"http://{host}",
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
        **(extra_headers or {}),
    }
    if csrf is not None:
        handler.headers["X-Bridge-CSRF"] = csrf
    responses = []
    handler._send_json = lambda payload, status=HTTPStatus.OK: responses.append((int(status), payload))
    getattr(handler, f"do_{method}")()
    assert len(responses) == 1
    return responses[0]


def _synthetic_cli_profile():
    profile = Path.home() / ".gemini" / "antigravity-cli"
    (profile / "conversations").mkdir(parents=True)
    (profile / "brain").mkdir()
    db = sqlite3.connect(profile / "conversation_summaries.db")
    try:
        db.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY)")
        db.commit()
    finally:
        db.close()
    return profile


def _batch_fields(request):
    return {
        "cutoff_utc": request["cutoff_utc"],
        "batch_number": request["batch_number"],
        "self_conversation_id": "fixture-control",
        "http_200_ids": [],
        "has_more": False,
        "worker_elapsed_ms": 3,
    }


# ---------------------------------------------------------------------------
# 1. Config, timezone resolution, and backward compatibility
# ---------------------------------------------------------------------------


def test_default_config_keeps_agy_slots_disabled(tmp_path: Path):
    cfg = load_config(tmp_path)
    agy = cfg.get("antigravity")
    assert agy.agy_slots.enabled is False
    assert agy.agy_slots.slots == []
    assert agy.agy_slots.grace_hours == 24
    assert agy.agy_slots.cleaner_model == "gemini-4-hydrogen-low"
    assert select_active_slot(agy.agy_slots) is None


def test_overlay_toml_loads_agy_slots_and_preserves_other_agent_fields(tmp_path: Path):
    _write_slot_overlay(tmp_path, enabled=True, grace_hours=36)
    cfg = load_config(tmp_path)
    agy = cfg.get("antigravity")
    assert agy.protocol == "agy"
    assert agy.agy_slots.enabled is True
    assert agy.agy_slots.grace_hours == 36
    assert [s.name for s in agy.agy_slots.slots] == ["slotA", "slotB", "slotC"]


def test_agy_slot_config_validation_rejects_bad_configs():
    # Enabled with < 2 slots
    with pytest.raises(ValueError, match="at least 2"):
        AgySlotConfig(enabled=True, slots=[SLOT_A])
    # Duplicate slot names
    with pytest.raises(ValueError, match="duplicate agy slot name"):
        AgySlotConfig(
            enabled=True,
            slots=[SLOT_A, AgySlotSpec(name=SLOT_A.name, project_id=SLOT_B.project_id)],
        )
    # Duplicate project_ids
    with pytest.raises(ValueError, match="duplicate agy slot project_id"):
        AgySlotConfig(
            enabled=True,
            slots=[SLOT_A, AgySlotSpec(name="slotX", project_id=SLOT_A.project_id)],
        )
    # Invalid slot name
    with pytest.raises(ValueError, match="invalid agy slot name"):
        AgySlotSpec(name="../evil", project_id=SLOT_A.project_id)
    # Invalid cleaner mode
    with pytest.raises(ValueError, match="cleaner_mode"):
        AgySlotConfig(enabled=False, cleaner_mode="desktop_uia")
    # Invalid timezone
    with pytest.raises(ValueError, match="rotation_tz"):
        AgySlotConfig(enabled=False, rotation_tz="Mars/Olympus_Mons")


def test_resolve_rotation_timezone_handles_windows_without_tzdata():
    assert resolve_rotation_timezone("UTC") == UTC
    assert resolve_rotation_timezone("+08:00") == timezone(timedelta(hours=8))
    assert resolve_rotation_timezone("UTC-05:30") == timezone(timedelta(hours=-5, minutes=-30))
    shanghai = resolve_rotation_timezone("Asia/Shanghai")
    sample = datetime(2026, 11, 26, 0, 0, tzinfo=UTC).astimezone(shanghai)
    assert sample.hour == 8
    assert resolve_rotation_timezone("local") is not None


def test_legacy_session_deserializes_without_agy_slot_fields():
    legacy = {
        "session_id": "sess_legacy",
        "agent": "antigravity",
        "cwd": "C:/repo",
        "native_session_id": "conv-old",
        "proc_state": "idle_unloaded",
        "turns": 2,
    }
    session = Session.model_validate(legacy)
    assert session.agy_slot is None
    assert session.agy_project_id is None


# ---------------------------------------------------------------------------
# 2. Natural-day rotation & strict routing boundary
# ---------------------------------------------------------------------------


def test_midnight_rotation_3_slots_and_cooling_windows():
    cfg = _three_slot_cfg(rotation_tz="+08:00", grace_hours=24)
    tz = timezone(timedelta(hours=8))

    before_midnight = datetime(2026, 11, 26, 23, 59, 59, tzinfo=tz)
    after_midnight = datetime(2026, 11, 27, 0, 0, 0, tzinfo=tz)
    midday_next = datetime(2026, 11, 27, 14, 0, 0, tzinfo=tz)

    slot_day1 = select_active_slot(cfg, now=before_midnight)
    slot_day2 = select_active_slot(cfg, now=after_midnight)
    assert slot_day1 is not None and slot_day2 is not None
    assert slot_day1.name != slot_day2.name

    _local_now, timings = compute_slot_schedule(cfg, now=midday_next)
    by_days = {t.days_since_active: t for t in timings}
    # Day 0: active (today)
    assert by_days[0].is_active is True
    assert by_days[0].spec.name == slot_day2.name
    # Day 1: yesterday -> ended 14h ago -> still inside 24h grace window
    assert by_days[1].is_active is False
    assert by_days[1].spec.name == slot_day1.name
    assert by_days[1].cooling_elapsed_hours == pytest.approx(14.0, abs=0.01)
    assert by_days[1].grace_remaining_hours == pytest.approx(10.0, abs=0.01)
    # Day 2: 2 days ago -> ended 38h ago -> grace elapsed (0h remaining)
    assert by_days[2].is_active is False
    assert by_days[2].cooling_elapsed_hours == pytest.approx(38.0, abs=0.01)
    assert by_days[2].grace_remaining_hours == 0.0


def test_midnight_rotation_2_slots_alternates_daily():
    cfg = AgySlotConfig(enabled=True, slots=[SLOT_A, SLOT_B], rotation_tz="UTC", grace_hours=12)
    d1 = select_active_slot(cfg, now=datetime(2026, 11, 26, 12, 0, tzinfo=UTC))
    d2 = select_active_slot(cfg, now=datetime(2026, 11, 27, 12, 0, tzinfo=UTC))
    d3 = select_active_slot(cfg, now=datetime(2026, 11, 28, 12, 0, tzinfo=UTC))
    assert d1 is not None and d2 is not None and d3 is not None
    assert d1.name != d2.name
    assert d1.name == d3.name


CALENDAR_MONDAY = datetime(2027, 1, 11, tzinfo=timezone(timedelta(hours=8)))


async def test_calendar_midnight_keeps_persisted_first_binding(enabled_home, monkeypatch):
    from agent_bridge.models import TurnResult
    from agent_bridge.persist import file_lock
    from agent_bridge.registry import Registry

    home = enabled_home
    _write_slot_overlay(home, rotation_policy="calendar_day")
    tuesday = CALENDAR_MONDAY + timedelta(days=1)
    clock = tuesday - timedelta(seconds=1)
    launched = []
    monkeypatch.setattr(
        "agent_bridge.adapters.antigravity.select_active_slot", lambda cfg: select_active_slot(cfg, now=clock)
    )
    monkeypatch.setattr("agent_bridge.adapters.antigravity.resolve_command", lambda *a: ["fixture"])

    def read_state():
        path = state_path(home)
        with file_lock(path.with_name(f"{path.name}.lock")):
            return json.loads(path.read_bytes())

    async def run(self, session, task):
        nonlocal clock
        clock = tuesday + timedelta(seconds=2)
        disk = await asyncio.to_thread(read_state)
        saved = next(row for row in disk["sessions"] if row["session_id"] == session.session_id)
        argv = AgyAdapter(self.agent, home)._build_cmd(session, task)
        launched.append((saved["agy_project_id"], argv[argv.index("--project") + 1]))
        return TurnResult(text="fixture", native_session_id=f"conv-{len(launched)}")

    monkeypatch.setattr(AgyAdapter, "run_turn", run)
    reg = Registry(home, load_config(home), runtime_context="coordinator")
    await reg.start()
    try:
        ticket = await reg.dispatch_task("antigravity", "fixture", str(home), user_requested=True)
        first = await reg.wait_task(ticket["task_id"], timeout_sec=5)
        assert first["status"] == "completed", first
        rows = {row["name"]: row for row in overview(home, tuesday)["slots"]}
        assert {name: row["slot_role"] for name, row in rows.items()} == {
            SLOT_A.name: "protected_yesterday",
            SLOT_B.name: "active_today",
            SLOT_C.name: "cleanup_eligible",
        }
        clock = tuesday
        ticket = await reg.dispatch_task("antigravity", "fixture", str(home), user_requested=True)
        second = await reg.wait_task(ticket["task_id"], timeout_sec=5)
        assert second["status"] == "completed", second
        assert launched == [(SLOT_A.project_id,) * 2, (SLOT_B.project_id,) * 2]
    finally:
        await reg.stop()


@pytest.mark.parametrize("blocker", ["recent", "queued", "running", "worker", "dead_worker"])
def test_calendar_role_does_not_release_protected_objects(enabled_home, monkeypatch, blocker):
    from agent_bridge.paths import pids_path

    home = enabled_home
    _write_slot_overlay(home, rotation_policy="calendar_day")
    wednesday = CALENDAR_MONDAY + timedelta(days=2, hours=9)
    item = idle_binding(home, SLOT_A, "fixture-cid")
    tasks = []
    if blocker == "recent":
        item["last_active_at"] = (wednesday - timedelta(hours=15)).isoformat()
    elif blocker in {"worker", "dead_worker"}:
        if blocker == "dead_worker":
            item["proc_state"] = "dead"
        atomic_write_json(pids_path(home), {item["session_id"]: {"pid": 505, "create_time": 123.0}})
        monkeypatch.setattr(
            agy_slots.psutil, "Process", lambda pid: SimpleNamespace(is_running=lambda: True, create_time=lambda: 123.0)
        )
    else:
        tasks = [
            Task(
                task_id="test",
                session_id=item["session_id"],
                agent="antigravity",
                message="fixture",
                cwd=str(home),
                status=blocker,
            ).model_dump(mode="json")
        ]
    atomic_write_json(state_path(home), {"sessions": [item], "tasks": tasks})
    [row] = [row for row in overview(home, wednesday)["slots"] if row["name"] == SLOT_A.name]
    assert row["slot_role"] == "cleanup_eligible"
    assert row["cleanup_readiness"] == "blocked"
    assert row["cleanup_block_reasons"] == [
        {
            "recent": "object_protected",
            "queued": "active_task",
            "running": "active_task",
            "worker": "worker_active",
            "dead_worker": "worker_active",
        }[blocker]
    ]
    with pytest.raises(SlotCleanupConflictError, match="blocked"):
        cleanup_agy_slot(
            home, SLOT_A.name, dry_run=False, confirm=SLOT_A.name, now=wednesday, cleaner_runner=unexpected_runner
        )
    assert json.loads(state_path(home).read_bytes())["sessions"] == [item]


def test_calendar_preview_stops_at_new_roles(enabled_home):
    home = enabled_home
    _write_slot_overlay(home, rotation_policy="calendar_day")
    wednesday = CALENDAR_MONDAY + timedelta(days=2)
    preview = cleanup_agy_slot(
        home,
        SLOT_C.name,
        dry_run=True,
        now=wednesday - timedelta(minutes=5),
        cleaner_runner=lambda *_a, **_kw: CleanerExecutionResult(
            True, checked=1, would_delete=1, would_delete_ids=("old",), eligible_ids=("old",)
        ),
    )
    assert preview["slot_status"] == "releasable"
    with pytest.raises(SlotCleanupConflictError, match="active"):
        cleanup_agy_slot(
            home,
            SLOT_C.name,
            dry_run=True,
            now=wednesday,
            cleaner_runner=unexpected_runner,
        )
    with pytest.raises(SlotCleanupConflictError, match="active"):
        cleanup_agy_slot(
            home,
            SLOT_C.name,
            dry_run=False,
            confirm=SLOT_C.name,
            preview_operation_id=preview["operation_id"],
            now=wednesday + timedelta(minutes=5),
            cleaner_runner=unexpected_runner,
        )


async def test_calendar_reopen_skips_missed_days_without_reassigning_a_binding(enabled_home, monkeypatch):
    from agent_bridge.models import TurnResult
    from agent_bridge.registry import Registry

    home = enabled_home
    _write_slot_overlay(home, rotation_policy="calendar_day")
    clock = CALENDAR_MONDAY
    monkeypatch.setattr(
        "agent_bridge.adapters.antigravity.select_active_slot", lambda cfg: select_active_slot(cfg, now=clock)
    )
    monkeypatch.setattr("agent_bridge.adapters.antigravity.resolve_command", lambda *a: ["fixture"])
    commands = []

    async def run(self, session, task):
        commands.append(self._build_cmd(session, task))
        return TurnResult(text="fixture", native_session_id=session.native_session_id or f"conv-{len(commands)}")

    monkeypatch.setattr(AgyAdapter, "run_turn", run)

    async def dispatch(session_id=None):
        reg = Registry(home, load_config(home), runtime_context="coordinator")
        await reg.start()
        try:
            ticket = await reg.dispatch_task(
                "antigravity", "fixture", str(home), session_id=session_id, user_requested=True
            )
            await reg.wait_task(ticket["task_id"], timeout_sec=5)
            assert reg.tasks[ticket["task_id"]].status is TaskStatus.completed
            return ticket["session_id"]
        finally:
            await reg.stop()

    original_id = await dispatch()
    clock += timedelta(days=2, hours=9)
    await dispatch(original_id)
    await dispatch()
    assert commands[0][commands[0].index("--project") + 1] == SLOT_A.project_id
    assert commands[1][commands[1].index("--conversation") + 1] == "conv-1"
    assert "--project" not in commands[1]
    assert commands[2][commands[2].index("--project") + 1] == SLOT_C.project_id
    old = next(s for s in json.loads(state_path(home).read_bytes())["sessions"] if s["session_id"] == original_id)
    assert old["agy_project_id"] == SLOT_A.project_id


@pytest.mark.parametrize(
    "policy,hours,expected",
    [
        ("grace_hours", 12, 24),
        ("grace_hours", 0, 24),
        ("grace_hours", 36, 36),
        ("calendar_day", 36, 36),
    ],
)
def test_empty_idle_cleanup_never_shortens_the_object_cutoff(enabled_home, policy, hours, expected):
    _write_slot_overlay(enabled_home, rotation_policy=policy, grace_hours=hours)
    wednesday = CALENDAR_MONDAY + timedelta(days=2, hours=20)

    def cleaner(request, **kw):
        assert request.cutoff_utc == wednesday.astimezone(UTC) - timedelta(hours=expected)
        return CleanerExecutionResult(True)

    for dry_run in (True, False):
        result = cleanup_agy_slot(
            enabled_home,
            SLOT_A.name,
            dry_run=dry_run,
            confirm=SLOT_A.name,
            now=wednesday,
            cleaner_runner=cleaner,
        )
        assert result["ok"]


def test_calendar_requires_three_slots_and_respects_disabled_cleaner(enabled_home):
    assert AgySlotConfig(enabled=True, slots=[SLOT_A, SLOT_B]).rotation_policy == "grace_hours"
    with pytest.raises(ValueError, match="exactly 3 slots"):
        AgySlotConfig(enabled=True, slots=[SLOT_A, SLOT_B], rotation_policy="calendar_day")
    _write_slot_overlay(enabled_home, rotation_policy="calendar_day", cleaner_mode="disabled")
    now = CALENDAR_MONDAY + timedelta(days=2)
    [row] = [row for row in overview(enabled_home, now)["slots"] if row["name"] == SLOT_A.name]
    assert row["slot_role"] == "cleanup_eligible" and row["cleanup_readiness"] == "disabled"
    for dry_run in (True, False):
        with pytest.raises(SlotConfigError, match="disabled"):
            cleanup_agy_slot(
                enabled_home,
                SLOT_A.name,
                dry_run=dry_run,
                confirm=SLOT_A.name,
                now=now,
                cleaner_runner=unexpected_runner,
            )


def test_calendar_short_day_uses_local_role_and_elapsed_cutoff(enabled_home, monkeypatch):
    # A synthetic TZif avoids requiring a Windows time-zone data installation.
    # On Sunday at 07:00 UTC the offset advances from -05:00 to -04:00.
    transition = int(datetime(2027, 3, 14, 7, tzinfo=UTC).timestamp())
    header = b"TZif" + bytes(16) + struct.pack(">6i", 0, 0, 0, 1, 2, 8)
    body = struct.pack(">iB", transition, 1) + struct.pack(">iBBiBB", -18000, 0, 0, -14400, 1, 4)
    tz = ZoneInfo.from_file(io.BytesIO(header + body + b"EST\0EDT\0"))
    monday = datetime(2027, 3, 15, tzinfo=tz)
    monkeypatch.setattr(agy_slots, "resolve_rotation_timezone", lambda _: tz)
    _write_slot_overlay(enabled_home, rotation_policy="calendar_day", grace_hours=0)
    cfg = load_config(enabled_home).get("antigravity").agy_slots
    _, schedule = compute_slot_schedule(cfg, now=monday)
    [eligible] = [entry for entry in schedule if entry.role == "cleanup_eligible"]
    assert not eligible.cooling(monday)
    assert monday.astimezone(UTC) - eligible.last_active_end.astimezone(UTC) == timedelta(hours=23)

    def preview(request, **kwargs):
        assert request.cutoff_utc == monday.astimezone(UTC) - timedelta(hours=24)
        return CleanerExecutionResult(True)

    assert cleanup_agy_slot(enabled_home, eligible.spec.name, dry_run=True, now=monday, cleaner_runner=preview)["ok"]


def test_agy_adapter_disabled_matches_v014_behavior(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("agent_bridge.adapters.antigravity.resolve_command", lambda cmd, fb=None: ["agy"])
    monkeypatch.setattr("agent_bridge.adapters.antigravity.agy_projects_dir", lambda: tmp_path / "empty_projects")
    adapter = AgyAdapter(
        AgentConfig(name="antigravity", protocol="agy", command=["agy"]),
        tmp_path,
    )
    session = Session(session_id="s1", agent="antigravity", cwd=str(tmp_path))
    task = Task(task_id="t1", session_id="s1", agent="antigravity", message="hi", cwd=str(tmp_path))
    cmd = adapter._build_cmd(session, task)
    assert "--new-project" in cmd
    assert "--project" not in cmd
    assert "--add-dir" in cmd
    assert session.agy_slot is None
    assert session.agy_project_id is None


def test_agy_adapter_routes_new_session_to_active_slot_and_pins_followup(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("agent_bridge.adapters.antigravity.resolve_command", lambda cmd, fb=None: ["agy"])
    # Even if an old folder-bound project exists, slot mode routes new sessions to the active empty slot.
    projects_dir = tmp_path / "projects"
    _write_projects(projects_dir)
    (projects_dir / "legacy.json").write_text(
        json.dumps(
            {
                "id": "legacy-folder-project",
                "projectResources": {"resources": [{"folderUri": "file://" + tmp_path.as_posix()}]},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("agent_bridge.adapters.antigravity.agy_projects_dir", lambda: projects_dir)

    cfg = _three_slot_cfg()
    day1_slot = SLOT_A
    day2_slot = SLOT_B
    chosen = [day1_slot]
    monkeypatch.setattr("agent_bridge.adapters.antigravity.select_active_slot", lambda _cfg: chosen[0])

    adapter = AgyAdapter(
        AgentConfig(name="antigravity", protocol="agy", command=["agy"], agy_slots=cfg),
        tmp_path,
    )
    session = Session(session_id="s_slot", agent="antigravity", cwd=str(tmp_path))
    task1 = Task(task_id="t1", session_id=session.session_id, agent="antigravity", message="first", cwd=str(tmp_path))

    # prepare_turn persists metadata before spawn and pins slot across midnight before _build_cmd.
    adapter.prepare_turn(session)
    assert session.agy_slot == day1_slot.name
    assert session.agy_project_id == day1_slot.project_id

    chosen[0] = day2_slot  # simulate midnight tick between prepare_turn and _build_cmd
    cmd1 = adapter._build_cmd(session, task1)
    assert cmd1[cmd1.index("--add-dir") + 1] == str(tmp_path)
    assert cmd1[cmd1.index("--project") + 1] == day1_slot.project_id
    assert "--new-project" not in cmd1
    assert "--conversation" not in cmd1

    # Turn 1 completes and gets native_session_id; Turn 2 next day MUST stay on --conversation, never re-slot.
    session.native_session_id = "conv-day1-xyz"
    task2 = Task(
        task_id="t2", session_id=session.session_id, agent="antigravity", message="follow up", cwd=str(tmp_path)
    )
    adapter.prepare_turn(session)
    cmd2 = adapter._build_cmd(session, task2)
    assert cmd2[cmd2.index("--conversation") + 1] == "conv-day1-xyz"
    assert "--project" not in cmd2
    assert "--new-project" not in cmd2
    assert session.agy_slot == day1_slot.name
    assert session.agy_project_id == day1_slot.project_id


# ---------------------------------------------------------------------------
# 3. Three-lock Drain Guard & Bridge session blocking
# ---------------------------------------------------------------------------


def _find_roles_for_now(cfg: AgySlotConfig, now: datetime) -> dict[str, AgySlotSpec]:
    _, timings = compute_slot_schedule(cfg, now=now)
    roles: dict[str, AgySlotSpec] = {}
    for t in timings:
        if t.days_since_active == 0:
            roles["active"] = t.spec
        elif t.days_since_active == 1:
            roles["cooling"] = t.spec
        elif t.days_since_active == 2:
            roles["releasable"] = t.spec
    return roles


def test_drain_guard_three_locks_and_session_lifecycle(tmp_path: Path):
    _write_slot_overlay(tmp_path, enabled=True, grace_hours=24)
    projects_dir = tmp_path / "agy_projects"
    _write_projects(projects_dir)

    tz = timezone(timedelta(hours=8))
    now = datetime(2026, 11, 27, 14, 0, 0, tzinfo=tz)
    cfg = load_config(tmp_path).get("antigravity").agy_slots
    roles = _find_roles_for_now(cfg, now)
    rel_slot = roles["releasable"]

    # Bind one unclosed (idle_unloaded) Bridge session to the otherwise releasable slot.
    atomic_write_json(
        state_path(tmp_path),
        {
            "sessions": [
                {
                    "session_id": "sess_unclosed",
                    "agent": "antigravity",
                    "cwd": str(tmp_path),
                    "native_session_id": "conv-1",
                    "proc_state": ProcState.idle_unloaded.value,
                    "agy_slot": rel_slot.name,
                    "agy_project_id": rel_slot.project_id,
                },
                {
                    "session_id": "sess_dead",
                    "agent": "antigravity",
                    "cwd": str(tmp_path),
                    "native_session_id": "conv-dead",
                    "proc_state": ProcState.dead.value,
                    "agy_slot": rel_slot.name,
                    "agy_project_id": rel_slot.project_id,
                },
            ],
            "tasks": [],
            "requests": [],
        },
    )

    desc = describe_slots(tmp_path, now=now, projects_dir=projects_dir, cleaner_available=True)
    by_name = {row["name"]: row for row in desc["slots"]}
    assert by_name[roles["active"].name]["status"] == "active"
    assert by_name[roles["cooling"].name]["status"] == "cooling"
    assert by_name[rel_slot.name]["status"] == "blocked"
    assert [b["session_id"] for b in by_name[rel_slot.name]["blocked_sessions"]] == ["sess_unclosed"]
    assert by_name[SLOT_C.name]["project_is_empty"] is True

    called = False

    def fake_runner(req: CleanerRequest, **_kw: Any) -> CleanerExecutionResult:
        nonlocal called
        called = True
        assert req.slot == rel_slot.name
        return CleanerExecutionResult(ok=True, checked=1, skipped_recent=1)

    # Lock 1: active & cooling refused for live cleanup without invoking cleaner
    for lock_role in ("active", "cooling"):
        slot = roles[lock_role]
        with pytest.raises(SlotCleanupConflictError) as exc_info:
            cleanup_agy_slot(
                tmp_path,
                slot.name,
                dry_run=False,
                confirm=slot.name,
                now=now,
                projects_dir=projects_dir,
                cleaner_runner=fake_runner,
            )
        assert exc_info.value.payload["ok"] is False
        assert called is False

    # Lock 2: blocked slot refused for live cleanup and reports blocked_sessions
    with pytest.raises(SlotCleanupConflictError) as blocked_exc:
        cleanup_agy_slot(
            tmp_path,
            rel_slot.name,
            dry_run=False,
            confirm=rel_slot.name,
            now=now,
            projects_dir=projects_dir,
            cleaner_runner=fake_runner,
        )
    assert [b["session_id"] for b in blocked_exc.value.payload["blocked_sessions"]] == ["sess_unclosed"]
    assert called is False

    # dry_run=True is still allowed to inspect a blocked slot without deleting anything
    preview = cleanup_agy_slot(
        tmp_path,
        rel_slot.name,
        dry_run=True,
        now=now,
        projects_dir=projects_dir,
        cleaner_runner=fake_runner,
    )
    assert preview["ok"] is True
    assert preview["dry_run"] is True
    assert preview["deleted"] == 0
    assert [b["session_id"] for b in preview["blocked_sessions"]] == ["sess_unclosed"]
    assert called is True

    # Closing the Bridge session clears its drain guard for the confirmed live operation.
    atomic_write_json(
        state_path(tmp_path),
        {
            "agy_slot_epoch": json.loads(state_path(tmp_path).read_text())["agy_slot_epoch"],
            "sessions": [
                {
                    "session_id": "sess_unclosed",
                    "agent": "antigravity",
                    "cwd": str(tmp_path),
                    "native_session_id": "conv-1",
                    "proc_state": ProcState.dead.value,
                    "agy_slot": rel_slot.name,
                    "agy_project_id": rel_slot.project_id,
                }
            ],
            "tasks": [],
            "requests": [],
        },
    )
    desc_after = describe_slots(tmp_path, now=now, projects_dir=projects_dir, cleaner_available=True)
    by_name_after = {row["name"]: row for row in desc_after["slots"]}
    assert by_name_after[rel_slot.name]["status"] == "releasable"

    called = False
    live = cleanup_agy_slot(
        tmp_path,
        rel_slot.name,
        dry_run=False,
        confirm=rel_slot.name,
        now=now,
        projects_dir=projects_dir,
        cleaner_runner=fake_runner,
    )
    assert live["outcome"] == "completed" and called


def test_whitelist_and_confirm_guards_reject_external_targets(tmp_path: Path):
    _write_slot_overlay(tmp_path, enabled=True, grace_hours=24)
    now = datetime(2026, 11, 27, 14, 0, 0, tzinfo=timezone(timedelta(hours=8)))
    cfg = load_config(tmp_path).get("antigravity").agy_slots
    rel_slot = _find_roles_for_now(cfg, now)["releasable"]

    with pytest.raises(SlotConfigError, match="unknown AGY slot"):
        cleanup_agy_slot(tmp_path, "external-user-project", dry_run=True, now=now)

    with pytest.raises(SlotConfigError, match="project_id override is forbidden"):
        cleanup_agy_slot(
            tmp_path,
            rel_slot.name,
            dry_run=True,
            requested_project_id=EXTERNAL_PROJECT_ID,
            now=now,
        )

    with pytest.raises(SlotConfigError, match="confirmation required"):
        cleanup_agy_slot(tmp_path, rel_slot.name, dry_run=False, confirm="WRONG", now=now)


# ---------------------------------------------------------------------------
# 4. Official ConversationService worker protocol & whitelist tests (offline mock HTTP)
# ---------------------------------------------------------------------------


def test_worker_timestamp_and_loopback_validation():
    dt = parse_rfc3339("2026-11-26T06:01:17.748011700Z")
    assert dt == datetime(2026, 11, 26, 6, 1, 17, 748011, tzinfo=UTC)
    assert parse_rfc3339("not-a-timestamp") is None
    assert validate_loopback_address("127.0.0.1:5387") == "127.0.0.1:5387"
    with pytest.raises(ValueError, match="loopback"):
        validate_loopback_address("evil.example:5387")


def test_worker_protocol_filters_whitelist_self_running_recent_and_redacts_token(monkeypatch):
    secret_token = "synthetic-transport-marker"
    self_conv_id = "conv-cleaner-self"
    cutoff = datetime(2026, 11, 26, 6, 0, 0, tzinfo=UTC)

    pages = [
        [
            # Eligible old IDLE conversation (9-digit nanos)
            {
                "id": "conv-old-idle-1",
                "metadata": {"projectId": SLOT_B.project_id},
                "state": {"runState": "RUN_STATE_IDLE", "updateTime": "2026-11-25T05:59:59.123456789Z"},
            },
            # Scheme A own control conversation (MUST skip even if state were IDLE)
            {
                "id": self_conv_id,
                "metadata": {"projectId": SLOT_B.project_id},
                "state": {"runState": "RUN_STATE_IDLE", "updateTime": "2026-11-24T00:00:00Z"},
            },
            # Active running conversation
            {
                "id": "conv-running",
                "metadata": {"projectId": SLOT_B.project_id},
                "state": {"runState": "RUN_STATE_RUNNING", "updateTime": "2026-11-24T00:00:00Z"},
            },
            # Recent IDLE conversation (inside grace window)
            {
                "id": "conv-recent",
                "metadata": {"projectId": SLOT_B.project_id},
                "state": {"runState": "RUN_STATE_IDLE", "updateTime": "2026-11-26T06:00:00Z"},
            },
        ],
        [
            # Second page eligible old IDLE conversation (will simulate delete failure to test redaction)
            {
                "id": "conv-old-fail",
                "metadata": {"projectId": SLOT_B.project_id},
                "state": {"runState": "RUN_STATE_IDLE", "updateTime": "2026-11-24T12:00:00Z"},
            },
            # Out-of-whitelist rogue item returned by server (defense-in-depth must skip)
            {
                "id": "conv-rogue-external",
                "metadata": {"projectId": EXTERNAL_PROJECT_ID},
                "state": {"runState": "RUN_STATE_IDLE", "updateTime": "2026-11-20T00:00:00Z"},
            },
        ],
    ]

    list_calls = []
    delete_calls = []

    def list_page(address, marker, method, body, **kw):
        if method == "DeleteConversation":
            delete_calls.append(body["conversationId"])
            return (
                {"ok": False, "rejected": True}
                if body["conversationId"] == "conv-old-fail"
                else {"ok": True, "http_status": 200}
            )
        assert method == "ListConversations"
        list_calls.append(body)
        index = int(body.get("pageToken", 0))
        return {"ok": True, "body": {"conversations": pages[index], "nextPageToken": "1" if index == 0 else ""}}

    monkeypatch.setattr("agent_bridge.agy_slot_worker._call_rpc", list_page)
    env = {
        "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:12000",
        "ANTIGRAVITY_CSRF_TOKEN": secret_token,
        "ANTIGRAVITY_CONVERSATION_ID": self_conv_id,
    }
    allowed = [SLOT_B.project_id]

    # 1. External project_id refused with ZERO RPC calls
    rejected = run_cleanup_request(
        {
            "operation_id": str(uuid.uuid4()),
            "slot": "evil",
            "project_id": EXTERNAL_PROJECT_ID,
            "allowed_project_ids": allowed,
            "cutoff_utc": cutoff.isoformat(),
            "dry_run": False,
        },
        env=env,
    )
    assert rejected["ok"] is False
    assert list_calls == []

    # 2. dry_run=True lists both pages, skips non-eligible, executes ZERO deletes
    dry = run_cleanup_request(
        {
            "operation_id": str(uuid.uuid4()),
            "slot": SLOT_B.name,
            "project_id": SLOT_B.project_id,
            "allowed_project_ids": allowed,
            "cutoff_utc": cutoff.isoformat(),
            "dry_run": True,
        },
        env=env,
    )
    assert len(list_calls) == 2
    assert list_calls[0]["projectId"] == SLOT_B.project_id
    assert list_calls[0]["includeArchived"] is True
    assert dry["checked"] == 6
    assert dry["deleted"] == 0
    assert dry["would_delete"] == 2 and dry["would_delete_ids"] == dry["eligible_ids"]
    assert not delete_calls
    assert dry["eligible_ids"] == ["conv-old-idle-1", "conv-old-fail"]
    assert dry["skipped_running"] == 2
    assert dry["skipped_recent"] == 1
    assert len(dry["errors"]) == 1  # rogue external projectId flagged

    # Only same-project, old, idle non-self IDs are submitted; count confirmed successes only.
    live = run_cleanup_request(
        {
            "operation_id": str(uuid.uuid4()),
            "slot": SLOT_B.name,
            "project_id": SLOT_B.project_id,
            "allowed_project_ids": allowed,
            "cutoff_utc": cutoff.isoformat(),
            "dry_run": False,
        },
        env=env,
    )
    assert live["checked"] == 6 and len(list_calls) == 4
    assert live["errors"] == ["unexpected_project", "delete_rejected"]
    assert delete_calls == ["conv-old-idle-1", "conv-old-fail"]
    assert live["deleted"] == 1 and live["deleted_ids"] == ["conv-old-idle-1"]
    assert live["rejected_delete_ids"] == ["conv-old-fail"] and not live["unconfirmed_delete_ids"]
    assert live["ok"] is False
    assert secret_token not in json.dumps(live)


# ---------------------------------------------------------------------------
# 5. Tier 3 cleaner command builder & isolated subprocess execution
# ---------------------------------------------------------------------------


def test_tier3_cleaner_uses_scheme_a_and_minimal_allowlist(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("agent_bridge.agy_slots.resolve_command", lambda cmd, fb=None: ["agy"])
    captured: dict[str, Any] = {}

    def fake_process(argv, **kwargs):
        captured["argv"] = argv
        captured["cwd"] = kwargs["cwd"]
        captured["env"] = kwargs["env"]
        runner_dir = Path(kwargs["cwd"])
        captured["settings"] = json.loads((runner_dir / "minimal-settings.json").read_text(encoding="utf-8"))
        captured["request"] = json.loads((runner_dir / "request.json").read_text(encoding="utf-8"))
        captured["worker_exists"] = (runner_dir / "cleanup_worker.py").is_file()
        (runner_dir / "result.json").write_text(
            json.dumps(
                {
                    **{k: captured["request"][k] for k in ("operation_id", "slot", "project_id", "dry_run")},
                    **_batch_fields(captured["request"]),
                    "skipped_unverified": 0,
                    "rejected_delete_ids": [],
                    "unconfirmed_delete_ids": [],
                    "eligible_ids": ["c1", "c2"],
                    "ok": True,
                    "checked": 3,
                    "deleted": 0,
                    "would_delete": 2,
                    "deleted_ids": [],
                    "would_delete_ids": ["c1", "c2"],
                    "skipped_running": 1,
                    "skipped_recent": 0,
                    "errors": [],
                }
            ),
            encoding="utf-8",
        )
        return SimpleNamespace(communicate=lambda **kw: (None, b""), returncode=0)

    monkeypatch.setattr("agent_bridge.agy_slots.subprocess.Popen", fake_process)
    agent = AgentConfig(name="antigravity", protocol="agy", command=["agy"], agy_slots=_three_slot_cfg())
    res = execute_tier3_cleanup(
        CleanerRequest(
            slot=SLOT_B.name,
            project_id=SLOT_B.project_id,
            allowed_project_ids=(SLOT_A.project_id, SLOT_B.project_id, SLOT_C.project_id),
            cutoff_utc=datetime(2026, 11, 26, 0, 0, tzinfo=UTC),
            dry_run=True,
        ),
        agent_cfg=agent,
        home=tmp_path,
    )
    assert res.ok is True
    assert res.checked == 3
    assert res.deleted == 0
    assert res.eligible_ids == ("c1", "c2")
    assert res.skipped_running == 1
    assert captured["worker_exists"] is True
    argv = captured["argv"]
    # Scheme A: cleaner runs inside the target slot project, never default-cli-project
    assert argv[argv.index("--project") + 1] == SLOT_B.project_id
    assert "--disable-slash-commands" in argv
    assert argv[argv.index("--model") + 1] == "gemini-3.8-flash-low"
    assert captured["settings"] == build_tier3_settings(WORKER_COMMAND)
    assert captured["settings"]["allowNonWorkspaceAccess"] is False
    assert captured["settings"]["permissions"]["allow"] == [f"command({WORKER_COMMAND})"]
    assert captured["env"]["KEEP_SYNTHETIC_SETTING"] == "yes"
    assert not any(k.upper().startswith("ANTIGRAVITY_") for k in captured["env"])

    # Direct helper check
    cmd = build_tier3_cleaner_command(
        agy_cmd=["agy"],
        slot_cfg=_three_slot_cfg(),
        target_project_id=SLOT_B.project_id,
        runner_dir=tmp_path,
        settings_path=tmp_path / "s.json",
    )
    assert cmd[cmd.index("--project") + 1] == SLOT_B.project_id


# ---------------------------------------------------------------------------
# 6. Dashboard HTTP API: GET /api/agy/slots & POST /api/agy/slots/cleanup
# ---------------------------------------------------------------------------


def test_dashboard_agy_slots_api_auth_dry_run_confirm_and_live_cleanup(tmp_path: Path):
    _write_slot_overlay(tmp_path, enabled=True, grace_hours=24)
    projects_dir = tmp_path / "agy_projects"
    _write_projects(projects_dir)

    tz = timezone(timedelta(hours=8))
    fixed_now = datetime(2026, 11, 27, 14, 0, 0, tzinfo=tz)
    cfg = load_config(tmp_path).get("antigravity").agy_slots
    roles = _find_roles_for_now(cfg, fixed_now)
    rel_slot = roles["releasable"]
    act_slot = roles["active"]

    calls: list[CleanerRequest] = []

    def fake_cleaner(req: CleanerRequest, **_kw: Any) -> CleanerExecutionResult:
        calls.append(req)
        ids = ("c1", "c2")
        if not req.dry_run:
            return CleanerExecutionResult(ok=True, checked=2, eligible_ids=ids, deleted_ids=ids, deleted=2)
        return CleanerExecutionResult(
            ok=True,
            checked=4,
            eligible_ids=ids,
            would_delete=2,
            would_delete_ids=ids,
            skipped_running=1,
            skipped_recent=1,
        )

    atomic_write_json(state_path(tmp_path), {"sessions": [], "tasks": []})
    server = SimpleNamespace(
        home=tmp_path,
        host="127.0.0.1",
        csrf_token="unit-marker",
        bound_port=5000,
        agy_cleaner_runner=fake_cleaner,
        agy_projects_dir_override=projects_dir,
        agy_now_fn=lambda: fixed_now,
    )
    # 1. Host header guard on GET
    st, _ = _json_req(server, "GET", "/api/agy/slots", extra_headers={"Host": "evil.example"})
    assert st == 403

    # 2. GET /api/agy/slots returns full structured slot overview
    st, overview = _json_req(server, "GET", "/api/agy/slots")
    assert st == 200 and overview["ok"] is True
    assert overview["enabled"] is True
    assert overview["active_slot"] == act_slot.name
    assert overview["cleaner"]["available"] is True
    assert overview["last_cleanup"] is None
    by_name = {row["name"]: row for row in overview["slots"]}
    assert by_name[act_slot.name]["status"] == "active"
    assert by_name[rel_slot.name]["status"] == "releasable"
    assert by_name[SLOT_A.name]["project_file_exists"] is True
    assert by_name[SLOT_A.name]["project_is_empty"] is True

    # 3. POST security guards: missing CSRF & cross-origin Origin rejected
    st, _ = _json_req(server, "POST", "/api/agy/slots/cleanup", payload={"slot": rel_slot.name, "dry_run": True})
    assert st == 403
    st, _ = _json_req(
        server,
        "POST",
        "/api/agy/slots/cleanup",
        csrf=server.csrf_token,
        payload={"slot": rel_slot.name, "dry_run": True},
        extra_headers={"Origin": "http://evil.example"},
    )
    assert st == 403

    # 4. Input validation: non-boolean dry_run, missing/wrong confirm, unknown slot
    st, _ = _json_req(
        server,
        "POST",
        "/api/agy/slots/cleanup",
        csrf=server.csrf_token,
        payload={"slot": rel_slot.name, "dry_run": "false"},
    )
    assert st == 400

    st, _ = _json_req(
        server,
        "POST",
        "/api/agy/slots/cleanup",
        csrf=server.csrf_token,
        payload={"slot": rel_slot.name, "dry_run": False, "confirm": "wrong"},
    )
    assert st == 400

    st, _ = _json_req(
        server,
        "POST",
        "/api/agy/slots/cleanup",
        csrf=server.csrf_token,
        payload={"slot": "nonexistent", "dry_run": True},
    )
    assert st == 400

    # 5. Live cleanup on active slot blocked with 409 Conflict
    st, conflict = _json_req(
        server,
        "POST",
        "/api/agy/slots/cleanup",
        csrf=server.csrf_token,
        payload={"slot": act_slot.name, "dry_run": False, "confirm": act_slot.name},
    )
    assert st == 409
    assert conflict["ok"] is False
    assert conflict["slot"] == act_slot.name
    assert conflict["errors"]

    # 6. dry_run=True preview returns structured counts without deleting
    st, dry_resp = _json_req(
        server,
        "POST",
        "/api/agy/slots/cleanup",
        csrf=server.csrf_token,
        payload={"slot": rel_slot.name, "dry_run": True},
    )
    assert st == 200
    for key in (
        "ok",
        "slot",
        "project_id",
        "dry_run",
        "checked",
        "deleted",
        "skipped_running",
        "skipped_recent",
        "blocked_sessions",
        "errors",
    ):
        assert key in dry_resp
    assert dry_resp["ok"] is True
    assert dry_resp["dry_run"] is True
    assert dry_resp["checked"] == 4
    assert dry_resp["deleted"] == 0
    assert dry_resp["would_delete"] == 2 and dry_resp["would_delete_ids"] == dry_resp["eligible_ids"] == ["c1", "c2"]

    # 7. Confirmed live cleanup returns the runner's confirmed counts.
    st, live_resp = _json_req(
        server,
        "POST",
        "/api/agy/slots/cleanup",
        csrf=server.csrf_token,
        payload={"slot": rel_slot.name, "dry_run": False, "confirm": rel_slot.name},
    )
    assert st == 200 and live_resp["outcome"] == "completed"
    assert live_resp["deleted"] == 2 and live_resp["deleted_ids"] == ["c1", "c2"]
    assert len(calls) == 2

    # 8. Subsequent GET /api/agy/slots surfaces the latest cleanup receipt
    st, after_overview = _json_req(server, "GET", "/api/agy/slots")
    assert st == 200
    assert after_overview["last_cleanup"]["slot"] == rel_slot.name
    assert after_overview["last_cleanup"] == live_resp
    after_by_name = {row["name"]: row for row in after_overview["slots"]}
    assert after_by_name[rel_slot.name]["last_cleanup"] == live_resp


def test_dashboard_agy_slots_api_default_disabled(tmp_path: Path):
    atomic_write_json(state_path(tmp_path), {"sessions": [], "tasks": []})
    server = SimpleNamespace(
        home=tmp_path,
        agy_now_fn=None,
        agy_cleaner_runner=None,
        host="127.0.0.1",
        csrf_token="unit-marker",
        bound_port=5000,
        agy_projects_dir_override=tmp_path / "missing_projects",
    )
    st, payload = _json_req(server, "GET", "/api/agy/slots")
    assert st == 200
    assert payload["ok"] is True
    assert payload["enabled"] is False
    assert payload["active_slot"] is None
    assert payload["slots"] == []
    assert payload["cleaner"]["available"] is False
    assert payload["cleaner"]["live_cleanup_available"] is False

    st, err = _json_req(
        server,
        "POST",
        "/api/agy/slots/cleanup",
        csrf=server.csrf_token,
        payload={"slot": "slotA", "dry_run": True},
    )
    assert st == 400
    assert err["ok"] is False


def test_queued_task_blocks_slot_even_when_session_state_is_dead(tmp_path: Path):
    _write_slot_overlay(tmp_path, enabled=True, grace_hours=24)
    now = datetime(2026, 11, 27, 14, 0, 0, tzinfo=timezone(timedelta(hours=8)))
    cfg = load_config(tmp_path).get("antigravity").agy_slots
    rel_slot = _find_roles_for_now(cfg, now)["releasable"]

    atomic_write_json(
        state_path(tmp_path),
        {
            "sessions": [
                {
                    "session_id": "sess_queued",
                    "agent": "antigravity",
                    "cwd": str(tmp_path),
                    "proc_state": ProcState.dead.value,
                    "agy_slot": rel_slot.name,
                    "agy_project_id": rel_slot.project_id,
                }
            ],
            "tasks": [
                {
                    "task_id": "task_queued_1",
                    "session_id": "sess_queued",
                    "agent": "antigravity",
                    "message": "pending",
                    "cwd": str(tmp_path),
                    "status": TaskStatus.queued.value,
                }
            ],
            "requests": [],
        },
    )
    desc = describe_slots(tmp_path, now=now, projects_dir=tmp_path / "missing", cleaner_available=True)
    by_name = {row["name"]: row for row in desc["slots"]}
    assert by_name[rel_slot.name]["status"] == "unknown"
    assert by_name[rel_slot.name]["blocked_sessions"][0]["reason"] == "active_task"


def test_tier3_cleaner_handles_timeout_and_missing_result_with_redaction(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("agent_bridge.agy_slots.resolve_command", lambda cmd, fb=None: ["agy"])
    agent = AgentConfig(name="antigravity", protocol="agy", command=["agy"], agy_slots=_three_slot_cfg())
    req = CleanerRequest(
        slot=SLOT_B.name,
        project_id=SLOT_B.project_id,
        allowed_project_ids=(SLOT_A.project_id, SLOT_B.project_id, SLOT_C.project_id),
        cutoff_utc=datetime(2026, 11, 26, 0, 0, tzinfo=UTC),
        dry_run=True,
    )

    actions = []

    class TimedOutProcess:
        def communicate(self, **kwargs):
            actions.append("communicate")
            raise subprocess.TimeoutExpired("fixture", timeout=10)

        def poll(self):
            return None

        def kill(self):
            actions.append("kill")

        def wait(self, timeout):
            actions.append(("wait", timeout))
            raise subprocess.TimeoutExpired("fixture", timeout=timeout)

    monkeypatch.setattr("agent_bridge.agy_slots.subprocess.Popen", lambda *a, **kw: TimedOutProcess())
    timeout_res = execute_tier3_cleanup(req, agent_cfg=agent, home=tmp_path)
    assert timeout_res.outcome_unknown
    assert actions == ["communicate", "kill", ("wait", 1)]
    assert any("timed out" in e for e in timeout_res.errors)

    marker = b"synthetic-stderr-marker"
    raw_stderr = b"token=" + b"a" * 510 + marker + b" " + marker
    monkeypatch.setattr(
        "agent_bridge.agy_slots.subprocess.Popen",
        lambda *a, **kw: SimpleNamespace(communicate=lambda **kw: (None, raw_stderr), returncode=1),
    )
    duplicate = execute_tier3_cleanup(req, agent_cfg=agent, home=tmp_path)
    assert duplicate.outcome_unknown and duplicate.errors == ("cleanup operation already has a workspace",)
    other = replace(req, operation_id=str(uuid.uuid4()))
    missing_res = execute_tier3_cleanup(other, agent_cfg=agent, home=tmp_path)
    assert missing_res.outcome_unknown
    assert any("no valid result.json" in e for e in missing_res.errors)
    assert marker.decode() not in str(missing_res)


async def test_registry_persists_agy_slot_metadata_before_turn_completes(tmp_path: Path, monkeypatch):
    from agent_bridge.models import TurnResult
    from agent_bridge.registry import Registry

    _write_slot_overlay(tmp_path, enabled=True, grace_hours=24)
    monkeypatch.setattr("agent_bridge.adapters.antigravity.select_active_slot", lambda _cfg: SLOT_A)
    observed_mid_turn: list[tuple[str | None, str | None]] = []

    async def fake_run_turn(self: AgyAdapter, session: Session, task: Task) -> TurnResult:
        observed_mid_turn.append((session.agy_slot, session.agy_project_id))
        return TurnResult(text="ok", native_session_id="conv-mid-1")

    monkeypatch.setattr(AgyAdapter, "run_turn", fake_run_turn)

    reg = Registry(tmp_path, load_config(tmp_path), runtime_context="coordinator")
    await reg.start()
    try:
        dispatched = await reg.dispatch_task(
            agent="antigravity",
            message="hello slot",
            cwd=str(tmp_path),
            user_requested=True,
        )
        await reg.wait_task(dispatched["task_id"], timeout_sec=10)
        await reg.flush_state()
        assert observed_mid_turn == [(SLOT_A.name, SLOT_A.project_id)]
        disk = json.loads(state_path(tmp_path).read_text(encoding="utf-8"))
        sess_row = next(row for row in disk["sessions"] if row["session_id"] == dispatched["session_id"])
        assert sess_row["agy_slot"] == SLOT_A.name
        assert sess_row["agy_project_id"] == SLOT_A.project_id
        assert sess_row["native_session_id"] == "conv-mid-1"
    finally:
        await reg.stop()


FIXED_NOW = datetime(2026, 11, 27, 14, tzinfo=timezone(timedelta(hours=8)))


@pytest.fixture
def enabled_home(tmp_path):
    _write_slot_overlay(tmp_path)
    atomic_write_json(state_path(tmp_path), {"sessions": [], "tasks": [], "requests": []})
    return tmp_path


def overview(home, now=FIXED_NOW):
    return describe_slots(home, now=now, projects_dir=agy_projects_dir(), cleaner_available=True)


def releasable_slot(home):
    cfg = load_config(home).get("antigravity").agy_slots
    return _find_roles_for_now(cfg, FIXED_NOW)["releasable"]


def run_slot(home, spec, runner, *, dry_run=True):
    return cleanup_agy_slot(
        home,
        spec.name,
        dry_run=dry_run,
        confirm=spec.name,
        now=FIXED_NOW,
        cleaner_runner=runner,
        projects_dir=agy_projects_dir(),
    )


@pytest.mark.parametrize("dry_run", [True, False])
def test_cleaner_model_rejection_releases_only_failed_preview(enabled_home, monkeypatch, dry_run):
    spec = releasable_slot(enabled_home)
    monkeypatch.setattr(agy_slots, "resolve_command", lambda *args, **kwargs: ["agy"])
    stderr = b'Error: invalid model selection (--model "gemini-3.8-flash-low" --effort ""): private-detail'
    process = SimpleNamespace(communicate=lambda **kw: (None, stderr), returncode=1)
    monkeypatch.setattr(agy_slots.subprocess, "Popen", lambda *a, **kw: process)

    receipt = run_slot(enabled_home, spec, None, dry_run=dry_run)
    assert receipt["errors"] == ["agy rejected cleaner_model; check agy models and agents.toml"]
    assert receipt["outcome"] == ("failed" if dry_run else "unknown")
    row = next(r for r in overview(enabled_home)["slots"] if r["name"] == spec.name)
    assert row["status"] == ("releasable" if dry_run else "unknown")
    assert row["unconfirmed_operation_id"] == (None if dry_run else receipt["operation_id"])
    assert "private-detail" not in str(row)


def unexpected_runner(*args, **kwargs):
    pytest.fail("cleaner must not be invoked")


def idle_binding(home, spec, cid):
    return Session(
        session_id=f"sess_{cid}",
        agent="antigravity",
        cwd=str(home),
        agy_slot=spec.name,
        agy_project_id=spec.project_id,
        native_session_id=cid,
        proc_state=ProcState.idle_unloaded,
        last_active_at="2000-01-01T00:00:00Z",
    ).model_dump(mode="json")


def preview_one(request, **kwargs):
    assert request.dry_run and request.target_ids is None
    assert request.cutoff_utc == FIXED_NOW - timedelta(hours=24)
    return CleanerExecutionResult(True, checked=1, would_delete=1, eligible_ids=("old",), would_delete_ids=("old",))


async def test_confirmed_cleanup_ends_only_listed_bindings_and_blocks_stale_registry(enabled_home, monkeypatch):
    from agent_bridge.registry import Registry

    home = enabled_home
    spec = releasable_slot(home)
    rows = [idle_binding(home, spec, cid) for cid in ("old", "recent_native")]
    atomic_write_json(state_path(home), {"sessions": rows, "tasks": [], "requests": []})
    monkeypatch.setattr(agy_slots, "resolve_command", lambda *a, **kw: ["agy"])
    reg = Registry(home, load_config(home), runtime_context="coordinator")
    await reg.start()
    try:
        before_cleanup = reg._own_rows()
        preview = run_slot(home, spec, preview_one)
        assert [s["session_id"] for s in preview["closing_sessions"]] == ["sess_old"]
        assert overview(home)["last_cleanup"] == preview
        for token in (None, str(uuid.uuid4())):
            with pytest.raises(SlotCleanupConflictError, match="preview"):
                cleanup_agy_slot(
                    home,
                    spec.name,
                    dry_run=False,
                    confirm=spec.name,
                    preview_operation_id=token,
                    now=FIXED_NOW,
                    cleaner_runner=unexpected_runner,
                )

        def clean(request, **kwargs):
            assert request.target_ids == ("old",)
            assert all(
                r["proc_state"] == "idle_unloaded" for r in json.loads(state_path(home).read_bytes())["sessions"]
            )
            return CleanerExecutionResult(True, checked=1, eligible_ids=("old",), deleted=1, deleted_ids=("old",))

        result = cleanup_agy_slot(
            home,
            spec.name,
            dry_run=False,
            confirm=spec.name,
            preview_operation_id=preview["operation_id"],
            now=FIXED_NOW,
            cleaner_runner=clean,
        )
        assert result["closed_session_ids"] == ["sess_old"]
        assert overview(home)["last_cleanup"] == result
        reg._write_state(before_cleanup)
        disk = {r["session_id"]: r for r in json.loads(state_path(home).read_bytes())["sessions"]}
        assert disk["sess_old"]["proc_state"] == "dead"
        assert disk["sess_old"]["agy_cleanup_id"] == result["operation_id"]
        assert disk["sess_recent_native"]["proc_state"] == "idle_unloaded"
        with pytest.raises(agy_slots.SlotGuardError, match="ended by confirmed"):
            await reg.dispatch_task("antigravity", "resume", str(home), session_id="sess_old", user_requested=True)
        assert next(s for s in reg.list_sessions() if s["session_id"] == "sess_old")["proc_state"] == "dead"
    finally:
        await reg.stop()

    restarted = Registry(home, load_config(home), runtime_context="coordinator")
    await restarted.start()
    try:
        # The normal retention policy prunes the old dead row, including its marker.
        assert set(restarted.sessions) == {"sess_recent_native"}
        with pytest.raises(KeyError, match="unknown session"):
            await restarted.dispatch_task(
                "antigravity", "resume", str(home), session_id="sess_old", user_requested=True
            )
        with (
            pytest.raises(agy_slots.SlotGuardError, match="missing"),
            agy_slots.slot_admission(home, spec, agy_projects_dir(), resume_session_id="sess_old"),
        ):
            pytest.fail("a pruned binding was admitted")
        with pytest.raises(agy_slots.SlotGuardError, match="missing"):
            reg._write_state(before_cleanup)
        persisted = json.loads(state_path(home).read_bytes())
        assert [r["session_id"] for r in persisted["sessions"]] == ["sess_recent_native"]
    finally:
        await restarted.stop()


def test_idle_confirmation_requires_latest_complete_preview(enabled_home):
    home = enabled_home
    spec = releasable_slot(home)
    atomic_write_json(state_path(home), {"sessions": [idle_binding(home, spec, "old")], "tasks": []})
    first = run_slot(home, spec, preview_one)
    latest = run_slot(home, spec, preview_one)
    for preview in (first, latest):
        if preview is latest:
            path = agy_slots.agy_slot_receipts_path(home)
            store = json.loads(path.read_bytes())
            store["last_cleanup"]["closing_sessions"] = []
            store["by_slot"][spec.name]["closing_sessions"] = []
            atomic_write_json(path, store)
        with pytest.raises(SlotCleanupConflictError):
            cleanup_agy_slot(
                home,
                spec.name,
                dry_run=False,
                confirm=spec.name,
                preview_operation_id=preview["operation_id"],
                now=FIXED_NOW,
                cleaner_runner=unexpected_runner,
            )


def test_idle_cleanup_state_save_failure_retains_hold(enabled_home, monkeypatch):
    home = enabled_home
    spec = releasable_slot(home)
    _write_slot_overlay(home, grace_hours=1)
    atomic_write_json(state_path(home), {"sessions": [idle_binding(home, spec, "old")], "tasks": []})
    preview = run_slot(home, spec, preview_one)
    write = agy_slots.atomic_write_json

    def fail_state(path, data):
        if path == state_path(home):
            raise OSError("mock state write failure")
        write(path, data)

    monkeypatch.setattr(agy_slots, "atomic_write_json", fail_state)
    result = cleanup_agy_slot(
        home,
        spec.name,
        dry_run=False,
        confirm=spec.name,
        preview_operation_id=preview["operation_id"],
        now=FIXED_NOW,
        cleaner_runner=lambda *a, **kw: CleanerExecutionResult(
            True, checked=1, eligible_ids=("old",), deleted=1, deleted_ids=("old",)
        ),
    )
    assert result["outcome"] == "unknown" and result["receipt_saved"]
    assert result["errors"] == ["failed to persist closed Bridge sessions"]
    assert overview(home)["last_cleanup"] == result
    assert next(s for s in overview(home)["slots"] if s["name"] == spec.name)["status"] == "unknown"


@pytest.mark.parametrize("grace_hours", [1, 36])
def test_idle_binding_and_completed_task_must_both_exceed_cutoff(enabled_home, grace_hours):
    home = enabled_home
    _write_slot_overlay(home, grace_hours=grace_hours)
    spec = releasable_slot(home)
    row = idle_binding(home, spec, "old")
    cutoff = FIXED_NOW - timedelta(hours=max(24, grace_hours))
    before = (cutoff - timedelta(microseconds=1)).isoformat()
    task = Task(
        task_id="task_old",
        session_id=row["session_id"],
        agent="antigravity",
        message="old",
        cwd=str(home),
        status=TaskStatus.completed,
        finished_at=before,
    ).model_dump(mode="json")
    for last, finished, status in (
        (cutoff.isoformat(), before, "blocked"),
        (before, cutoff.isoformat(), "blocked"),
        (before, before, "releasable"),
    ):
        row["last_active_at"] = last
        task["finished_at"] = finished
        atomic_write_json(state_path(home), {"sessions": [row], "tasks": [task]})
        slot = next(s for s in overview(home)["slots"] if s["name"] == spec.name)
        assert slot["status"] == status
        assert bool(slot["idle_sessions"]) == (status == "releasable")


@pytest.mark.parametrize(
    "change",
    ["running", "queued", "recent", "unknown_end", "boundary", "new_binding", "native", "pid"],
)
def test_stale_preview_rejected_before_cleanup(enabled_home, change):
    home = enabled_home
    spec = releasable_slot(home)
    row = idle_binding(home, spec, "old")
    atomic_write_json(state_path(home), {"sessions": [row], "tasks": []})
    preview = run_slot(home, spec, preview_one)
    state = json.loads(state_path(home).read_bytes())
    row = state["sessions"][0]
    if change in {"running", "queued", "recent", "unknown_end"}:
        state["tasks"].append(
            Task(
                task_id="task_new",
                agent="antigravity",
                message="new",
                cwd=str(home),
                session_id=row["session_id"],
                status=change if change in {"running", "queued"} else "completed",
                finished_at=FIXED_NOW.isoformat() if change == "recent" else None,
            ).model_dump(mode="json")
        )
    elif change == "boundary":
        row["last_active_at"] = (FIXED_NOW - timedelta(hours=24)).isoformat()
    elif change == "new_binding":
        state["sessions"].append(idle_binding(home, spec, "added"))
    elif change == "native":
        row["native_session_id"] = "changed"
    else:
        row["pid"] = 100
    atomic_write_json(state_path(home), state)
    with pytest.raises(SlotCleanupConflictError):
        cleanup_agy_slot(
            home,
            spec.name,
            dry_run=False,
            confirm=spec.name,
            preview_operation_id=preview["operation_id"],
            now=FIXED_NOW,
            cleaner_runner=unexpected_runner,
        )
    assert json.loads(state_path(home).read_bytes()) == state


@pytest.fixture
def claimed_home(enabled_home):
    for spec in (SLOT_A, SLOT_B, SLOT_C):
        with agy_slots.slot_admission(enabled_home, spec, agy_projects_dir()):
            pass
    return enabled_home


def test_reconcile_missing_epoch_preserves_rows_and_releases_only_confirmed_operation(claimed_home):
    home = claimed_home
    spec = releasable_slot(home)
    receipt = run_slot(home, spec, lambda *a, **kw: CleanerExecutionResult(True))
    state = json.loads(state_path(home).read_bytes())
    # Simulate a completed cleaner whose last owner write did not commit.
    owner_path = agy_slots._owner_path(spec)
    owner = json.loads(owner_path.read_bytes())
    atomic_write_json(owner_path, {**owner, "operation_id": receipt["operation_id"]})
    atomic_write_json(state_path(home), {k: v for k, v in state.items() if k != "agy_slot_epoch"})
    before = (state_path(home).read_bytes(), owner_path.read_bytes())
    doctor = inspect_or_reconcile(home)
    assert doctor["needs_repair"] and not doctor["force_required"]
    assert before == (state_path(home).read_bytes(), owner_path.read_bytes())
    assert inspect_or_reconcile(home, apply=True)["applied"]
    assert json.loads(state_path(home).read_bytes()) == state and json.loads(owner_path.read_bytes()) == owner
    assert not inspect_or_reconcile(home, apply=True)["applied"]


def test_reconcile_fork_and_unconfirmed_receipt_require_explicit_reset(claimed_home, monkeypatch, capsys):
    from agent_bridge.cli import main

    home = claimed_home
    monkeypatch.setenv("AGENT_BRIDGE_HOME", str(home))
    spec = releasable_slot(home)
    unknown = run_slot(home, spec, lambda *a, **kw: CleanerExecutionResult(False, outcome_unknown=True))
    assert unknown["outcome"] == "unknown"
    oid = unknown["operation_id"]
    owner_path = agy_slots._owner_path(spec)
    owner = json.loads(owner_path.read_bytes())
    atomic_write_json(owner_path, {**owner, "epoch": str(uuid.uuid4())})
    with pytest.raises(SystemExit):
        main(["agy-slots", "reconcile", "--force-reset"])
    with pytest.raises(SystemExit):
        main(["agy-slots", "reconcile", "--confirm"])
    assert json.loads(owner_path.read_bytes())["operation_id"] == oid
    capsys.readouterr()
    main(["agy-slots", "reconcile", "--force-reset", "--confirm"])
    out, err = capsys.readouterr()
    assert json.loads(out)["applied"] and json.loads(err)["unconfirmed_operations"][0]["operation_id"] == oid
    epoch = json.loads(state_path(home).read_bytes())["agy_slot_epoch"]
    assert all(json.loads(agy_slots._owner_path(s).read_bytes())["epoch"] == epoch for s in (SLOT_A, SLOT_B, SLOT_C))
    receipts = agy_slots._load_cleanup_receipts(home)
    assert receipts["by_slot"][spec.name]["outcome"] == "unknown"
    assert receipts["reconciliations"][-1]["operations"][0]["original_receipt"]["operation_id"] == oid
    assert not agy_slots._unconfirmed_operation(receipts, spec.project_id)
    assert not inspect_or_reconcile(home, apply=True, force=True)["applied"]


@pytest.mark.parametrize("guard", ["cli", "missing_owner", "foreign_owner", "session", "nonempty", "lock"])
def test_both_reconcile_modes_respect_shutdown_checks(claimed_home, monkeypatch, guard):
    from contextlib import ExitStack

    from agent_bridge.persist import FileLockTimeout, file_lock

    home = claimed_home
    owner_path = agy_slots._owner_path(SLOT_B)
    state = json.loads(state_path(home).read_bytes())
    state.pop("agy_slot_epoch")
    with ExitStack() as holds:
        if guard == "cli":
            monkeypatch.setattr(
                agy_slots, "_running_agy_cli_processes", lambda: ([{"name": "agy.exe", "pid": 45}], True)
            )
        elif guard == "missing_owner":
            state["sessions"].append(
                Session(
                    session_id="old",
                    agent="antigravity",
                    cwd=str(home),
                    agy_slot=SLOT_B.name,
                    agy_project_id=SLOT_B.project_id,
                    proc_state=ProcState.dead,
                ).model_dump(mode="json")
            )
            owner_path.unlink()
        elif guard == "foreign_owner":
            atomic_write_json(owner_path, {"home": "other", "epoch": str(uuid.uuid4())})
        elif guard == "session":
            session = Session(
                session_id="held",
                agent="antigravity",
                cwd=str(home),
                agy_slot=SLOT_B.name,
                agy_project_id=SLOT_B.project_id,
                proc_state=ProcState.busy,
            )
            state["sessions"].append(session.model_dump(mode="json"))
        elif guard == "nonempty":
            _write_projects(agy_projects_dir(), make_slot_c_non_empty=True)
        else:
            holds.enter_context(file_lock(owner_path.with_suffix(".lock"), timeout_sec=0))
        atomic_write_json(state_path(home), state)
        for force in (False, True):
            if guard in {"lock", "foreign_owner"}:
                with pytest.raises((FileLockTimeout, agy_slots.SlotGuardError)):
                    inspect_or_reconcile(home, apply=True, force=force)
            else:
                result = inspect_or_reconcile(home, apply=True, force=force)
                assert not result["ok"] and not result["applied"]
            assert json.loads(state_path(home).read_bytes()) == state


@pytest.mark.parametrize("force", [False, True])
def test_recovery_before_all_slots_have_rotated(enabled_home, force):
    home = enabled_home
    with agy_slots.slot_admission(home, SLOT_A, agy_projects_dir()) as owner:
        expected = owner["epoch"]
    state = json.loads(state_path(home).read_bytes())
    state.pop("agy_slot_epoch")
    atomic_write_json(state_path(home), state)
    report = inspect_or_reconcile(home, apply=True, force=force)
    assert report["applied"] and report["target_epoch"] == expected
    assert set(report["unclaimed_project_ids"]) == {SLOT_B.project_id, SLOT_C.project_id}
    assert not agy_slots._owner_path(SLOT_B).exists() and not agy_slots._owner_path(SLOT_C).exists()


def test_displaced_pending_operation_stays_protected_while_current_slots_recover(claimed_home):
    home = claimed_home
    spec = releasable_slot(home)
    pending = run_slot(home, spec, lambda *a, **kw: CleanerExecutionResult(False, outcome_unknown=True))
    owner = agy_slots._owner_path(spec).read_bytes()
    config = home / "agents.toml"
    config.write_text(config.read_text().replace(spec.project_id, EXTERNAL_PROJECT_ID))
    atomic_write_json(
        agy_projects_dir() / f"{EXTERNAL_PROJECT_ID}.json", {"id": EXTERNAL_PROJECT_ID, "projectResources": {}}
    )
    state = json.loads(state_path(home).read_bytes())
    del state["agy_slot_epoch"]
    atomic_write_json(state_path(home), state)
    result = inspect_or_reconcile(home, apply=True)
    assert result["applied"] and result["untouched_pending_operations"] == [pending["operation_id"]]
    assert agy_slots._owner_path(spec).read_bytes() == owner
    assert (
        agy_slots._unconfirmed_operation(agy_slots._load_cleanup_receipts(home), spec.project_id)
        == pending["operation_id"]
    )


async def test_live_registry_rotates_and_keeps_previously_bound_native_session(enabled_home, monkeypatch):
    from agent_bridge.models import TurnResult
    from agent_bridge.registry import Registry

    home = enabled_home
    monkeypatch.setattr("agent_bridge.adapters.antigravity.select_active_slot", lambda cfg: cfg.slots[0])
    monkeypatch.setattr("agent_bridge.adapters.antigravity.resolve_command", lambda *args: ["fixture-agy"])
    commands = []

    async def run_turn(self, session, task):
        commands.append(self._build_cmd(session, task))
        return TurnResult(text="done", native_session_id=session.native_session_id or session.session_id)

    monkeypatch.setattr(AgyAdapter, "run_turn", run_turn)
    reg = Registry(home, load_config(home))
    await reg.start()

    async def dispatch(sid=None):
        row = await reg.dispatch_task("antigravity", "turn", str(home), session_id=sid, user_requested=True)
        await reg.wait_task(row["task_id"], timeout_sec=5)
        assert reg.tasks[row["task_id"]].status == TaskStatus.completed
        return row["session_id"]

    try:
        path = home / "agents.toml"
        touched = path.stat()
        first = await dispatch()
        path.write_text(path.read_text().replace(SLOT_A.project_id, EXTERNAL_PROJECT_ID))
        os.utime(path, ns=(touched.st_atime_ns, touched.st_mtime_ns))
        atomic_write_json(
            agy_projects_dir() / f"{EXTERNAL_PROJECT_ID}.json", {"id": EXTERNAL_PROJECT_ID, "projectResources": {}}
        )
        await dispatch()
        assert commands[-1][commands[-1].index("--project") + 1] == EXTERNAL_PROJECT_ID
        await dispatch(first)
        assert commands[-1][commands[-1].index("--conversation") + 1] == first
        assert reg.sessions[first].agy_project_id == SLOT_A.project_id and reg._slot_rotation
        path.write_bytes(b"")
        with pytest.raises(agy_slots.SlotGuardError, match="empty"):
            await dispatch()
        path.write_text("broken [")
        with pytest.raises(agy_slots.SlotGuardError, match="configuration"):
            await dispatch()
        path.unlink()
        await dispatch(first)
        assert not reg._slot_rotation and "--conversation" in commands[-1]
    finally:
        await reg.stop()


@pytest.mark.parametrize("fault", ("missing", "denied", "json", "root", "session", "task", "orphan", "duplicate"))
def test_unknown_bridge_state_is_never_treated_as_drained(enabled_home, fault, monkeypatch):
    home = enabled_home
    rel = releasable_slot(home)
    path = state_path(home)
    if fault == "missing":
        path.unlink()
    elif fault == "denied":
        read = agy_slots.read_json_strict

        def denied(p, default):
            if p == path:
                raise PermissionError
            return read(p, default)

        monkeypatch.setattr(agy_slots, "read_json_strict", denied)
    elif fault == "json":
        path.write_text("{")
    elif fault == "root":
        atomic_write_json(path, [])
    elif fault == "session":
        atomic_write_json(path, {"sessions": [{"proc_state": "unrecognized"}], "tasks": []})
    elif fault == "task":
        atomic_write_json(path, {"sessions": [], "tasks": [{"status": None}]})
    elif fault == "duplicate":
        row = Session(session_id="s", agent="antigravity", cwd=str(home)).model_dump(mode="json")
        atomic_write_json(path, {"sessions": [row, row], "tasks": []})
    else:
        task = Task(task_id="fixture", session_id="unattributed", agent="antigravity", cwd=str(home), message="")
        atomic_write_json(path, {"sessions": [], "tasks": [task.model_dump(mode="json")]})
    desc = overview(home)
    assert desc["state_error"] and all(
        r["status"] == "unknown" and r["bound_sessions_count"] is None for r in desc["slots"]
    )
    with pytest.raises(SlotCleanupConflictError) as conflict:
        run_slot(home, rel, unexpected_runner, dry_run=False)
    assert conflict.value.payload["outcome"] == "not_started"


@pytest.mark.parametrize(
    "resources,body_id,expected",
    [
        ({}, None, True),
        ({"resources": []}, None, True),
        (None, None, False),
        ("omit", None, False),
        ({"resources": [{"folderUri": "fixture"}]}, None, False),
        ({"resources": [], "unknownResources": [1]}, None, False),
        ({}, EXTERNAL_PROJECT_ID, False),
    ],
)
def test_project_evidence_required_for_dispatch_preview_and_live(
    enabled_home, monkeypatch, resources, body_id, expected
):
    home = enabled_home
    spec = releasable_slot(home)
    path = agy_projects_dir() / f"{spec.project_id}.json"
    doc = {"id": body_id or spec.project_id}
    if resources != "omit":
        doc["projectResources"] = resources
    atomic_write_json(path, doc)
    monkeypatch.setattr("agent_bridge.adapters.antigravity.select_active_slot", lambda cfg: spec)
    adapter = AgyAdapter(load_config(home).get("antigravity"), home)
    session = Session(session_id="s", agent="antigravity", cwd=str(home))
    row = next(r for r in overview(home)["slots"] if r["name"] == spec.name)
    if expected:
        adapter.prepare_turn(session)
        assert row["project_is_empty"] is True and session.agy_project_id == spec.project_id
        assert run_slot(home, spec, lambda *a, **kw: CleanerExecutionResult(True))["ok"]
    else:
        assert row["guard_error"] and row["status"] == "unknown"
        with pytest.raises(agy_slots.SlotGuardError):
            adapter.prepare_turn(session)
        for mode in (True, False):
            with pytest.raises(SlotCleanupConflictError):
                run_slot(home, spec, unexpected_runner, dry_run=mode)


def test_duplicate_normalized_project_and_registration_path_rejected():
    upper_id = "ABCDEF12-1111-4111-8111-111111111111"
    with pytest.raises(ValueError, match="duplicate agy slot project_id"):
        AgySlotConfig(
            enabled=True,
            slots=[AgySlotSpec(name="a", project_id=upper_id), AgySlotSpec(name="b", project_id=upper_id.lower())],
        )
    placeholder = AgySlotSpec(name="a", project_id="not-a-registration")
    assert AgySlotConfig(enabled=False, slots=[placeholder]).slots == [placeholder]
    with pytest.raises(ValueError, match="expected a UUID"):
        AgySlotConfig(enabled=True, slots=[placeholder, SLOT_A])


def test_worker_only_connects_to_selected_numeric_loopback(monkeypatch):
    calls = []
    replies = iter((307, 200))

    class MemoryConnection:
        def __init__(self, host, port, *, timeout):
            calls.append((host, port))

        def request(self, method, path, body, headers):
            assert method == "POST" and path == "/product.v1.ConversationService/ListConversations"
            assert headers["x-antigravity-csrf-token"] == "fixture-marker"

        def getresponse(self):
            return SimpleNamespace(status=next(replies), read=lambda: b"{}")

        def close(self):
            pass

    monkeypatch.setenv("HTTP_PROXY", "http://unused.invalid:1234")
    monkeypatch.setattr(agy_slot_worker.http.client, "HTTPConnection", MemoryConnection)
    first = agy_slot_worker._call_rpc("localhost:6001", "fixture-marker", "ListConversations", {})
    second = agy_slot_worker._call_rpc("[::1]:6002", "fixture-marker", "ListConversations", {})
    assert first == {"ok": False} and second["ok"]
    assert calls == [("127.0.0.1", 6001), ("::1", 6002)]


@pytest.mark.parametrize(
    "mode,own_id,error",
    [
        (False, "", "missing_identity"),
        ("false", "own", "invalid_mode"),
        (None, "own", "invalid_mode"),
        (0, "own", "invalid_mode"),
    ],
)
def test_invalid_worker_mode_or_identity_stops_before_rpc(monkeypatch, mode, own_id, error):
    monkeypatch.setattr(agy_slot_worker, "_call_rpc", unexpected_runner)
    result = run_cleanup_request(
        {
            "operation_id": str(uuid.uuid4()),
            "slot": SLOT_A.name,
            "project_id": SLOT_A.project_id,
            "allowed_project_ids": [SLOT_A.project_id],
            "dry_run": mode,
            "cutoff_utc": FIXED_NOW.isoformat(),
        },
        env={
            "ANTIGRAVITY_CONVERSATION_ID": own_id,
            "ANTIGRAVITY_CSRF_TOKEN": "marker",
            "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:12000",
        },
    )
    assert result["errors"] == [error] and result["deleted"] == 0


def test_grace_admission_uses_exact_boundary(enabled_home):
    home = enabled_home
    _write_slot_overlay(home, grace_hours=12)
    exact = FIXED_NOW.replace(hour=12)
    cfg = load_config(home).get("antigravity").agy_slots
    yesterday = _find_roles_for_now(cfg, exact)["cooling"]
    before = next(r for r in overview(home, exact - timedelta(seconds=1))["slots"] if r["name"] == yesterday.name)
    after = next(r for r in overview(home, exact)["slots"] if r["name"] == yesterday.name)
    assert before["status"] == "cooling" and after["status"] == "releasable"


def test_slot_becomes_active_before_admission(enabled_home, monkeypatch):
    from contextlib import contextmanager

    home = enabled_home
    spec = releasable_slot(home)
    clock = [FIXED_NOW.replace(hour=23, minute=59, second=59)]
    monkeypatch.setattr(agy_slots, "_ensure_aware", lambda now: now or clock[0])
    admit = agy_slots.slot_admission

    @contextmanager
    def crosses_midnight(*args, **kw):
        with admit(*args, **kw) as owner:
            clock[0] += timedelta(seconds=1)
            yield owner

    monkeypatch.setattr(agy_slots, "slot_admission", crosses_midnight)
    with pytest.raises(SlotCleanupConflictError) as conflict:
        cleanup_agy_slot(
            home,
            spec.name,
            dry_run=False,
            confirm=spec.name,
            projects_dir=agy_projects_dir(),
            cleaner_runner=unexpected_runner,
        )
    assert conflict.value.payload["slot_status"] == "active"


@pytest.mark.parametrize(
    "scenario",
    [
        "cli",
        "list_failure",
        "name_denied",
        "desktop",
        "none",
        "preview",
        "partial",
        "failed",
        "unknown",
        "confirmed_idle",
        "native_resumed",
        "partial_idle",
        "unconfirmed_idle",
        "residual_idle",
    ],
)
def test_production_cleanup_http_process_guard_and_service_receipts(enabled_home, monkeypatch, scenario):
    home = enabled_home
    spec = releasable_slot(home)
    cli_names = {501: r"C:\fixtures\AGY.EXE", 503: "agy.exe"}
    names = {502: "Antigravity.exe", 504: "agy.exe.helper", 505: "not-agy.exe", 506: None, 508: ""}
    if scenario in {"cli", "preview", "name_denied"}:
        names.update(cli_names)
    if scenario == "name_denied":
        names[507] = "denied"
    if scenario == "none":
        names.clear()
    calls, scans, launches = [], [], []

    def pids():
        scans.append(True)
        # The preflight runs inside the same project lock used by Bridge dispatch.
        with (
            pytest.raises(agy_slots.FileLockTimeout),
            agy_slots.file_lock(agy_slots._owner_path(spec).with_suffix(".lock"), timeout_sec=0),
        ):
            pass
        if scenario == "list_failure":
            raise OSError("synthetic process list failure")
        return list(reversed(names))

    def process(pid):
        def name():
            if names[pid] is None:
                raise agy_slots.psutil.NoSuchProcess(pid)
            if names[pid] == "denied":
                raise agy_slots.psutil.AccessDenied(pid)
            return names[pid]

        return SimpleNamespace(name=name)

    ps = agy_slots.psutil
    monkeypatch.setattr(
        agy_slots,
        "psutil",
        SimpleNamespace(
            pids=pids,
            Process=process,
            Error=ps.Error,
            NoSuchProcess=ps.NoSuchProcess,
            AccessDenied=ps.AccessDenied,
        ),
    )
    monkeypatch.setattr(agy_slots, "resolve_command", lambda *args: ["fixture-agy"])
    ids = [str(uuid.uuid4()) for _ in range(3)]
    profile = _synthetic_cli_profile()
    if scenario == "residual_idle":
        monkeypatch.setattr(agy_slots, "_WINDOWS_RESIDUALS", True)
        db = sqlite3.connect(profile / "conversation_summaries.db")
        try:
            db.execute("INSERT INTO conversation_summaries (conversation_id) VALUES (?)", (ids[0],))
            db.commit()
        finally:
            db.close()

    def service_response(method, payload):
        if method == "ListConversations":
            assert payload["projectId"] == spec.project_id
            items = [
                {
                    "id": cid,
                    "metadata": {"projectId": spec.project_id},
                    "state": {"runState": "RUN_STATE_IDLE", "updateTime": "2000-01-01T00:00:00Z"},
                }
                for cid in [*ids, "fixture-control", ids[0], "changed"]
            ]
            items.append({**items[-1], "state": {"runState": "RUN_STATE_RUNNING"}})
            if len(launches) == 2 and scenario == "native_resumed":
                items[1]["state"]["runState"] = "RUN_STATE_RUNNING"
            return 200, {"conversations": items}
        assert method == "DeleteConversation" and set(payload) == {"conversationId"}
        cid = payload["conversationId"]
        calls.append(cid)
        if scenario == "failed":
            return 403, {}
        if cid == ids[1] and scenario in {"partial", "unknown", "partial_idle", "unconfirmed_idle"}:
            if scenario in {"unknown", "unconfirmed_idle"}:
                raise TimeoutError("fixture acknowledgement unavailable")
            return 404, {}
        return 200, {}

    class MemoryService:
        def __init__(self, host, port, *, timeout):
            assert (host, port) == ("127.0.0.1", 43111)

        def request(self, method, path, body, headers):
            assert method == "POST" and path.startswith("/product.v1.ConversationService/")
            self.method = path.rsplit("/", 1)[1]
            self.payload = json.loads(body)

        def getresponse(self):
            status, body = service_response(self.method, self.payload)
            return SimpleNamespace(status=status, read=lambda: json.dumps(body).encode())

        def close(self):
            pass

    monkeypatch.setattr(agy_slot_worker.http.client, "HTTPConnection", MemoryService)

    def launch(argv, *, cwd, **kwargs):
        launches.append(argv)
        assert argv[argv.index("--project") + 1] == spec.project_id
        request = json.loads((Path(cwd) / "request.json").read_text())
        assert request["allowed_project_ids"] == [spec.project_id]
        output = run_cleanup_request(
            request,
            env={
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:43111",
                "ANTIGRAVITY_CSRF_TOKEN": "fixture-marker",
                "ANTIGRAVITY_CONVERSATION_ID": "fixture-control",
            },
        )
        atomic_write_json(Path(cwd) / "result.json", output)
        return SimpleNamespace(communicate=lambda **kw: (None, b""), returncode=0 if output["ok"] else 1)

    monkeypatch.setattr(agy_slots.subprocess, "Popen", launch)
    server = SimpleNamespace(
        home=home,
        bound_port=5001,
        csrf_token="fixture-csrf",
        agy_now_fn=lambda: FIXED_NOW,
        agy_projects_dir_override=agy_projects_dir(),
        agy_cleaner_runner=None,
    )
    if scenario in {"confirmed_idle", "native_resumed", "partial_idle", "unconfirmed_idle", "residual_idle"}:
        rows = [idle_binding(home, spec, cid) for cid in ids]
        atomic_write_json(state_path(home), {"sessions": rows, "tasks": []})
        path = "/api/agy/slots/cleanup"
        status, preview = _json_req(
            server, "POST", path, csrf=server.csrf_token, payload={"slot": spec.name, "dry_run": True}
        )
        assert status == 200 and len(preview["closing_sessions"]) == 3 and not calls
        expected = ids.copy()
        ids.append(str(uuid.uuid4()))  # This new conversation was never previewed.
        status, result = _json_req(
            server,
            "POST",
            path,
            csrf=server.csrf_token,
            payload={
                "slot": spec.name,
                "confirm": spec.name,
                "dry_run": False,
                "preview_operation_id": preview["operation_id"],
            },
        )
        assert result["receipt_saved"] and result["target_ids"] == expected
        assert result["ok"] == (scenario == "confirmed_idle")
        if scenario == "native_resumed":
            assert not calls and result["stop_reason"] == "targets_changed"
            expected = []
        elif scenario == "unconfirmed_idle":
            assert status == 502 and result["outcome"] == "unknown"
            assert calls == expected[:2] and result["unconfirmed_delete_ids"] == [expected[1]]
            expected = expected[:1]
        else:
            assert calls == expected
            if scenario == "partial_idle":
                expected.pop(1)
            if scenario == "residual_idle":
                assert result["stop_reason"] == "residual_locked" and result["residual_locked"] >= 1
        assert result["closed_session_ids"] == sorted(f"sess_{cid}" for cid in expected)
        assert overview(home)["last_cleanup"] == result
        assert [
            r["native_session_id"]
            for r in json.loads(state_path(home).read_bytes())["sessions"]
            if r["proc_state"] == "dead"
        ] == expected
        return
    state = _json_req(server, "GET", "/api/agy/slots")[1]
    assert state["cleaner"]["live_cleanup_available"] and state["cleaner"]["conditional_delete_available"] is False
    assert state["cleaner"]["live_block_reason"] is None and not scans
    dry_run = scenario == "preview"
    status, result = _json_req(
        server,
        "POST",
        "/api/agy/slots/cleanup",
        csrf=server.csrf_token,
        payload={"slot": spec.name, "dry_run": dry_run, "confirm": spec.name},
    )
    assert len(scans) == int(not dry_run) + (
        len(result.get("http_200_ids", [])) if agy_slots.sys.platform == "win32" else 0
    )
    if scenario in {"cli", "list_failure", "name_denied"}:
        assert status == 409 and result["outcome"] == "not_started" and not launches and not calls
        assert not result["receipt_saved"] and result["deleted"] == 0
        error = {
            "cli": "agy_cli_running",
            "list_failure": "agy_cli_process_list_failed",
            "name_denied": "agy_cli_process_name_unavailable",
        }[scenario]
        assert result["errors"] == [error]
        if scenario != "list_failure":
            assert result["blocking_processes"] == [{"pid": 501, "name": "AGY.EXE"}, {"pid": 503, "name": "agy.exe"}]
        assert _json_req(server, "GET", "/api/agy/slots")[1]["last_cleanup"] is None
        return
    assert len(launches) == 1 and result["eligible_ids"] == ids and result["skipped_running"] == 2
    assert result["counts_confirmed"] and result["receipt_saved"]
    assert result["would_delete_ids"] == (ids if dry_run else [])
    assert result["would_delete"] == (len(ids) if dry_run else 0)
    assert calls == ([] if dry_run else ids[:2] if scenario == "unknown" else ids)
    if scenario == "unknown":
        assert status == 502 and result["outcome"] == "unknown" and result["unconfirmed_delete_ids"] == ids[1:2]
        assert result["deleted_ids"] == ids[:1] and result["errors"] == ["delete_unconfirmed"]
        with pytest.raises(SlotCleanupConflictError):
            run_slot(home, spec, unexpected_runner)
    elif scenario == "partial":
        assert status == 200 and result["outcome"] == "partial" and result["rejected_delete_ids"] == ids[1:2]
        assert result["deleted_ids"] == [ids[0], ids[2]] and result["errors"] == ["delete_rejected"]
    elif scenario == "failed":
        assert status == 502 and result["outcome"] == "failed" and result["rejected_delete_ids"] == ids
        assert result["deleted_ids"] == [] and result["errors"] == ["delete_rejected"]
    else:
        assert status == 200 and result["outcome"] == "completed" and result["deleted_ids"] == ([] if dry_run else ids)
    assert result["deleted"] == len(result["deleted_ids"])
    assert _json_req(server, "GET", "/api/agy/slots")[1]["last_cleanup"] == result


@pytest.mark.parametrize(
    "field,value",
    [
        ("operation_id", "different"),
        ("slot", "other"),
        ("project_id", SLOT_C.project_id),
        ("dry_run", 1),
        ("ok", "true"),
        ("checked", True),
        ("checked", -1),
        ("skipped_recent", 1),
        ("eligible_ids", ["same", "same"]),
        ("errors", ["unstructured-fixture-marker"]),
        ("would_delete", 0),
        ("deleted_ids", ["unexpected"]),
        ("batch_number", 2),
        ("cutoff_utc", "1999-01-01T00:00:00+00:00"),
        ("http_200_ids", ["unexpected"]),
        ("self_conversation_id", "fixture-id"),
        ("has_more", True),
        ("worker_elapsed_ms", -1),
    ],
)
def test_worker_receipt_must_match_operation_and_account_for_counts(field, value):
    request = CleanerRequest(SLOT_A.name, SLOT_A.project_id, (SLOT_A.project_id,), FIXED_NOW, True)
    raw = {
        **_batch_fields(request.identity),
        "operation_id": request.operation_id,
        "slot": SLOT_A.name,
        "project_id": SLOT_A.project_id,
        "dry_run": True,
        "ok": True,
        "checked": 1,
        "deleted": 0,
        "deleted_ids": [],
        "would_delete": 1,
        "would_delete_ids": ["fixture-id"],
        "rejected_delete_ids": [],
        "unconfirmed_delete_ids": [],
        "skipped_running": 0,
        "skipped_recent": 0,
        "skipped_unverified": 0,
        "eligible_ids": ["fixture-id"],
        "errors": [],
    }
    assert agy_slots.parse_worker_receipt(raw, request.identity).eligible_ids == ("fixture-id",)
    bad = agy_slots.parse_worker_receipt({**raw, field: value}, request.identity)
    assert not bad.ok and bad.outcome_unknown and "unstructured-fixture-marker" not in str(bad)


def test_first_batch_success_must_account_for_all_preview_targets():
    request = CleanerRequest(SLOT_A.name, SLOT_A.project_id, (SLOT_A.project_id,), FIXED_NOW, False)
    expected = {**request.identity, "target_ids": ["old", "missing"]}
    row = {
        **request.identity,
        **_batch_fields(request.identity),
        "ok": True,
        "checked": 1,
        "would_delete": 0,
        "deleted": 1,
        "eligible_ids": ["old"],
        "deleted_ids": ["old"],
        "http_200_ids": ["old"],
        "rejected_delete_ids": [],
        "unconfirmed_delete_ids": [],
        "would_delete_ids": [],
        "skipped_running": 0,
        "skipped_recent": 0,
        "skipped_unverified": 0,
        "errors": [],
    }
    assert agy_slots.parse_worker_receipt(row, expected).outcome_unknown
    assert agy_slots.parse_worker_receipt(row, {**expected, "target_ids": ["old"]}).ok


def test_two_slots_finishing_concurrently_preserve_both_receipts(enabled_home):
    from concurrent.futures import ThreadPoolExecutor

    home = enabled_home
    gate = threading.Barrier(2)
    finish_first = threading.Event()

    def runner(req, **kw):
        gate.wait(4)
        if req.slot == SLOT_B.name:
            assert finish_first.wait(4)
        return CleanerExecutionResult(True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(run_slot, home, SLOT_A, runner)
        b = pool.submit(run_slot, home, SLOT_B, runner)
        a_result = a.result(6)
        finish_first.set()
        b_result = b.result(6)
    desc = overview(home)
    by_slot = {r["name"]: r["last_cleanup"] for r in desc["slots"]}
    assert by_slot[SLOT_A.name] == a_result and by_slot[SLOT_B.name] == b_result
    assert desc["last_cleanup"] == b_result


def test_unknown_execution_is_durable_and_not_retried_at_reconnect(enabled_home):
    home = enabled_home
    spec = releasable_slot(home)
    starts = []

    def unknown(req, **kw):
        starts.append(req.operation_id)
        return CleanerExecutionResult(False, errors=("cleaner timed out; execution unconfirmed",), outcome_unknown=True)

    server = SimpleNamespace(
        home=home,
        bound_port=5001,
        csrf_token="http-marker",
        agy_now_fn=lambda: FIXED_NOW,
        agy_projects_dir_override=agy_projects_dir(),
        agy_cleaner_runner=unknown,
    )
    path = "/api/agy/slots/cleanup"
    code, response = _json_req(server, "POST", path, csrf=server.csrf_token, payload={"slot": spec.name})
    assert (
        code == 502 and response["outcome"] == "unknown" and response["deleted"] is None and response["receipt_saved"]
    )
    code, desc = _json_req(server, "GET", "/api/agy/slots")
    row = next(r for r in desc["slots"] if r["name"] == spec.name)
    assert row["unconfirmed_operation_id"] == starts[0] and row["last_cleanup"] == response
    assert _json_req(server, "POST", path, csrf=server.csrf_token, payload={"slot": spec.name})[0] == 409
    assert len(starts) == 1


def test_corrupt_history_and_terminal_write_failure_are_visible(enabled_home, monkeypatch):
    home = enabled_home
    spec = releasable_slot(home)
    path = agy_slots.agy_slot_receipts_path(home)
    path.write_text("{")
    assert overview(home)["receipt_error"] and path.read_text() == "{"
    with pytest.raises(SlotCleanupConflictError):
        run_slot(home, spec, unexpected_runner)
    path.unlink()
    save = agy_slots._save_cleanup_receipt

    def persist(home, slot, receipt):
        if receipt["outcome"] != "unconfirmed":
            raise OSError("fixture storage error")
        save(home, slot, receipt)

    monkeypatch.setattr(agy_slots, "_save_cleanup_receipt", persist)
    result = run_slot(home, spec, lambda *a, **kw: CleanerExecutionResult(True, checked=1, skipped_running=1))
    assert result["outcome"] == "completed" and result["checked"] == 1 and not result["receipt_saved"]
    assert result["receipt_error"] and overview(home)["last_cleanup"]["outcome"] == "unconfirmed"
    with pytest.raises(SlotCleanupConflictError):
        run_slot(home, spec, unexpected_runner)


def test_other_home_and_lost_state_generation_cannot_reuse_slot(enabled_home):
    home = enabled_home
    spec = releasable_slot(home)
    result = run_slot(home, spec, lambda *a, **kw: CleanerExecutionResult(True))
    assert result["ok"]
    other = home / "other-home"
    _write_slot_overlay(other)
    atomic_write_json(state_path(other), {"sessions": [], "tasks": []})
    with pytest.raises(SlotCleanupConflictError, match="another Bridge home"):
        run_slot(other, spec, unexpected_runner)
    atomic_write_json(state_path(home), {"sessions": [], "tasks": []})
    with pytest.raises(SlotCleanupConflictError, match="generation"):
        run_slot(home, spec, unexpected_runner)


def test_exact_origin_only_for_slot_endpoint(enabled_home):
    home = enabled_home
    server = SimpleNamespace(
        home=home,
        bound_port=5001,
        csrf_token="marker",
        agy_now_fn=lambda: FIXED_NOW,
        agy_projects_dir_override=agy_projects_dir(),
        agy_cleaner_runner=unexpected_runner,
    )
    for origin in ("", "http://localhost:5001", "http://127.0.0.1:5002", "https://127.0.0.1:5001"):
        code, _ = _json_req(
            server,
            "POST",
            "/api/agy/slots/cleanup",
            csrf="marker",
            extra_headers={"Origin": origin},
            payload={"slot": SLOT_A.name},
        )
        assert code == 403
    # Generic mutation security still accepts clients without a browser Origin.
    code, _ = _json_req(server, "POST", "/not-an-endpoint", csrf="marker", extra_headers={"Origin": ""}, payload={})
    assert code == 404


async def test_queue_and_resume_admission_exclude_cleanup_in_both_orders(enabled_home, monkeypatch):
    from agent_bridge.models import TurnResult
    from agent_bridge.registry import Registry

    home = enabled_home
    spec = releasable_slot(home)
    monkeypatch.setattr("agent_bridge.adapters.antigravity.select_active_slot", lambda cfg: spec)
    # Separate Registry owners, with process liveness supplied entirely by the fixture.
    monkeypatch.setattr("agent_bridge.registry.owner_alive", lambda pid, stamp: pid in (11, 22))
    registries = [
        Registry(home, load_config(home), owner_pid=pid, owner_create_time=1, runtime_context="coordinator")
        for pid in (11, 22)
    ]
    a, b = registries
    for reg in registries:
        await reg.start()
    entered_queue, release_queue = threading.Event(), threading.Event()
    entered_turn, release_turn = asyncio.Event(), asyncio.Event()
    entered_clean, release_clean = threading.Event(), threading.Event()

    def synthetic_clean(req, **kw):
        entered_clean.set()
        assert release_clean.wait(5)
        return CleanerExecutionResult(True)

    write = a._write_state

    def pause_queue(own):
        if any(t["status"] == "queued" for t in own["tasks"]):
            entered_queue.set()
            assert release_queue.wait(5)
        write(own)

    monkeypatch.setattr(a, "_write_state", pause_queue)

    async def turn(self, session, task):
        entered_turn.set()
        await release_turn.wait()
        return TurnResult(text="fixture", native_session_id="fixture-native")

    monkeypatch.setattr(AgyAdapter, "run_turn", turn)

    async def dispatch(reg, session_id=None):
        return await reg.dispatch_task("antigravity", "fixture", str(home), session_id=session_id, user_requested=True)

    try:
        dispatching = asyncio.create_task(dispatch(a))
        assert await asyncio.to_thread(entered_queue.wait, 4)
        # The queued binding is not yet on disk. Its project lock still excludes cleanup.
        with pytest.raises(SlotCleanupConflictError):
            await asyncio.to_thread(run_slot, home, spec, synthetic_clean, dry_run=False)
        assert not entered_clean.is_set()
        release_queue.set()
        accepted = await dispatching
        await asyncio.wait_for(entered_turn.wait(), timeout=4)
        with pytest.raises(SlotCleanupConflictError) as busy:
            await asyncio.to_thread(run_slot, home, spec, synthetic_clean, dry_run=False)
        assert busy.value.payload["blocked_sessions"][0]["reason"] == "active_task"
        assert not entered_clean.is_set()
        release_turn.set()
        await a.wait_task(accepted["task_id"], timeout_sec=5)
        await a.end_session(accepted["session_id"])
        assert await a.flush_state()
        # Now the cleaner wins. A continuation in the first owner and a new
        # admission in a different Registry cannot start until it releases.
        cleaning = asyncio.create_task(asyncio.to_thread(run_slot, home, spec, synthetic_clean))
        assert await asyncio.to_thread(entered_clean.wait, 4)
        for reg, sid in ((a, accepted["session_id"]), (b, None)):
            with pytest.raises(RuntimeError, match="slot guard"):
                await dispatch(reg, sid)
        assert not b.sessions and len(a.tasks) == 1
        release_clean.set()
        assert (await cleaning)["outcome"] == "completed"
        resumed = await dispatch(a, accepted["session_id"])
        await a.wait_task(resumed["task_id"], timeout_sec=5)
        assert a.sessions[accepted["session_id"]].native_session_id == "fixture-native"
    finally:
        release_queue.set()
        release_turn.set()
        release_clean.set()
        for reg in registries:
            await reg.stop()


async def test_registry_never_runs_unpersisted_slot_turn(enabled_home, monkeypatch):
    from agent_bridge.registry import Registry

    home = enabled_home
    reg = Registry(home, load_config(home), runtime_context="coordinator")
    await reg.start()
    run = []

    async def never(self, session, task):
        run.append(task.task_id)
        pytest.fail("turn started with an uncommitted slot binding")

    monkeypatch.setattr(AgyAdapter, "run_turn", never)
    write = reg._write_state

    def reject_queued(own):
        if any(t["status"] == "queued" for t in own["tasks"]):
            raise OSError("fixture storage unavailable")
        write(own)

    monkeypatch.setattr(reg, "_write_state", reject_queued)
    try:
        ticket = await reg.dispatch_task("antigravity", "fixture", str(home), user_requested=True)
        assert ticket["persisted"] is False
        task = reg.tasks[ticket["task_id"]]
        assert task.status == TaskStatus.failed and "not persisted" in task.error
        assert not run
    finally:
        await reg.stop()


@pytest.mark.parametrize("restart,registration_lost", [(False, False), (True, False), (True, True)])
async def test_pre_spawn_failure_retries_next_day_with_original_slot(
    enabled_home, monkeypatch, restart, registration_lost
):
    from agent_bridge.models import TurnResult
    from agent_bridge.registry import Registry

    home = enabled_home
    _write_slot_overlay(home, rotation_policy="calendar_day")
    chosen = [SLOT_A]
    monkeypatch.setattr("agent_bridge.adapters.antigravity.select_active_slot", lambda cfg: chosen[0])

    def command_missing(*a):
        raise FileNotFoundError("fixture CLI missing")

    monkeypatch.setattr("agent_bridge.adapters.antigravity.resolve_command", command_missing)
    reg = Registry(home, load_config(home), runtime_context="coordinator")
    await reg.start()
    try:
        first = await reg.dispatch_task("antigravity", "fixture", str(home), user_requested=True)
        await reg.wait_task(first["task_id"], timeout_sec=5)
        session = reg.sessions[first["session_id"]]
        assert reg.tasks[first["task_id"]].status == TaskStatus.failed
        assert session.native_session_id is None and session.agy_project_id == SLOT_A.project_id
        if restart:
            await reg.stop()
            reg = Registry(home, load_config(home), runtime_context="coordinator")
            await reg.start()
            session = reg.sessions[first["session_id"]]
        chosen[0] = SLOT_B
        monkeypatch.setattr("agent_bridge.adapters.antigravity.resolve_command", lambda *a: ["fixture"])
        commands = []

        async def command_only(self, session, task):
            commands.append(self._build_cmd(session, task))
            return TurnResult(text="fixture", native_session_id="fixture-native")

        monkeypatch.setattr(AgyAdapter, "run_turn", command_only)
        if registration_lost:
            (agy_projects_dir() / f"{SLOT_A.project_id}.json").unlink()
            with pytest.raises(agy_slots.SlotGuardError, match="registration is missing"):
                await reg.dispatch_task(
                    "antigravity", "fixture", str(home), session_id=session.session_id, user_requested=True
                )
            assert not commands and session.agy_project_id == SLOT_A.project_id
            return
        second = await reg.dispatch_task(
            "antigravity", "fixture", str(home), session_id=session.session_id, user_requested=True
        )
        await reg.wait_task(second["task_id"], timeout_sec=5)
        (cmd,) = commands
        assert cmd[cmd.index("--project") + 1] == SLOT_A.project_id == session.agy_project_id
    finally:
        await reg.stop()


async def test_old_idle_slot_binding_survives_restart_until_end(enabled_home):
    from agent_bridge.registry import Registry

    home = enabled_home
    spec = releasable_slot(home)
    row = Session(
        session_id="old-slot",
        agent="antigravity",
        cwd=str(home),
        agy_slot=spec.name,
        agy_project_id=spec.project_id,
        proc_state=ProcState.idle_unloaded,
        last_active_at="2000-01-01T00:00:00+00:00",
    ).model_dump(mode="json")
    atomic_write_json(state_path(home), {"sessions": [row], "tasks": []})
    for _ in range(2):
        reg = Registry(home, load_config(home), runtime_context="coordinator")
        await reg.start()
        assert row["session_id"] in reg.sessions
        assert next(r for r in overview(home)["slots"] if r["name"] == spec.name)["status"] == "blocked"
        await reg.stop()
    await reg.end_session(row["session_id"])
    assert await reg.flush_state()
    assert next(r for r in overview(home)["slots"] if r["name"] == spec.name)["status"] == "releasable"


@pytest.fixture
async def bound_native_turn(enabled_home, monkeypatch):
    from agent_bridge.models import TurnResult
    from agent_bridge.registry import Registry

    home = enabled_home
    commands = []
    monkeypatch.setattr("agent_bridge.adapters.antigravity.select_active_slot", lambda cfg: SLOT_A)
    monkeypatch.setattr("agent_bridge.adapters.antigravity.resolve_command", lambda *args: ["fixture-agy"])

    async def run_turn(self, session, task):
        commands.append(self._build_cmd(session, task))
        return TurnResult(text="fixture", native_session_id="fixture-original-conversation")

    monkeypatch.setattr(AgyAdapter, "run_turn", run_turn)
    reg = Registry(home, load_config(home), runtime_context="coordinator")
    await reg.start()
    try:
        first = await reg.dispatch_task(
            "antigravity", "first", str(home), user_requested=True, request_id=str(uuid.uuid4())
        )
        await reg.wait_task(first["task_id"], timeout_sec=5)
        assert reg.tasks[first["task_id"]].status == TaskStatus.completed
        (argv,) = commands
        assert argv[argv.index("--project") + 1] == SLOT_A.project_id
    finally:
        await reg.stop()
    return home, first, commands


async def test_opted_in_shell_resume_preserves_r2_binding_and_completed_request_after_restart(bound_native_turn):
    from agent_bridge.registry import Registry

    home, first, commands = bound_native_turn
    config = home / "agents.toml"
    config.write_text(
        '[agents.antigravity]\nagy_shell_sandbox = true\nagy_mode = "accept-edits"\n'
        + config.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    registration = agy_projects_dir() / f"{SLOT_A.project_id}.json"
    registration_before = registration.read_bytes()
    reg = Registry(home, load_config(home), runtime_context="coordinator")
    await reg.start()
    try:
        session = reg.sessions[first["session_id"]]
        owner = agy_slots._owner_path(SLOT_A)
        owner_before = owner.read_bytes()
        first_receipt = home / "receipts" / f"{first['task_id']}.json"
        receipt_before = first_receipt.read_bytes()
        replay = await reg.dispatch_task(
            "antigravity", "first", str(home), user_requested=True, request_id=first["request_id"]
        )
        assert replay["reused"] and replay["task_id"] == first["task_id"]
        assert len(commands) == 1
        assert list(reg.tasks) == [first["task_id"]]
        resumed = await reg.dispatch_task(
            "antigravity", "Shell continuation", str(home), session_id=session.session_id, user_requested=True
        )
        await reg.wait_task(resumed["task_id"], timeout_sec=5)
        assert reg.tasks[resumed["task_id"]].status == TaskStatus.completed
        _, argv = commands
        assert argv[argv.index("--conversation") + 1] == "fixture-original-conversation"
        assert "--project" not in argv and "--new-project" not in argv
        assert "--sandbox" in argv
        assert json.loads(argv[argv.index("--settings") + 1]) == {"toolPermission": "proceed-in-sandbox"}
        assert (session.agy_slot, session.agy_project_id) == (SLOT_A.name, SLOT_A.project_id)
        assert session.native_session_id == "fixture-original-conversation"
        assert owner.read_bytes() == owner_before and first_receipt.read_bytes() == receipt_before
        assert registration.read_bytes() == registration_before
    finally:
        await reg.stop()


@pytest.mark.parametrize("remove_section", [False, True])
async def test_bound_native_turn_resumes_after_opt_out_and_registration_loss(bound_native_turn, remove_section):
    from agent_bridge.registry import Registry

    home, first, commands = bound_native_turn
    assert run_slot(home, SLOT_A, lambda *a, **kw: CleanerExecutionResult(True))["ok"]
    receipt_path, owner_path = agy_slots.agy_slot_receipts_path(home), agy_slots._owner_path(SLOT_A)
    history, owner = receipt_path.read_bytes(), owner_path.read_bytes()
    if remove_section:
        (home / "agents.toml").write_text("", encoding="utf-8")
    else:
        _write_slot_overlay(home, enabled=False)
    registration = agy_projects_dir() / f"{SLOT_A.project_id}.json"
    registration.unlink()
    reg = Registry(home, load_config(home), runtime_context="coordinator")
    await reg.start()
    try:
        resumed = await reg.dispatch_task(
            "antigravity", "follow-up", str(home), session_id=first["session_id"], user_requested=True
        )
        await reg.wait_task(resumed["task_id"], timeout_sec=5)
        assert resumed["persisted"] and reg.tasks[resumed["task_id"]].status == TaskStatus.completed
        assert reg.tasks[first["task_id"]].status == TaskStatus.completed
        _, argv = commands
        assert argv[argv.index("--conversation") + 1] == "fixture-original-conversation"
        assert "--project" not in argv and "--new-project" not in argv
        assert await reg.flush_state()
        (saved,) = json.loads(state_path(home).read_text(encoding="utf-8"))["sessions"]
        assert saved["session_id"] == first["session_id"]
        assert saved["native_session_id"] == "fixture-original-conversation"
        assert (saved["agy_slot"], saved["agy_project_id"]) == (SLOT_A.name, SLOT_A.project_id)
        assert receipt_path.read_bytes() == history and owner_path.read_bytes() == owner
        assert not registration.exists()
    finally:
        await reg.stop()


@pytest.mark.parametrize("conflict", ["in_progress", "unknown", "identity_mismatch"])
async def test_opted_out_native_turn_preserves_conflict_guards(bound_native_turn, conflict):
    from agent_bridge.registry import Registry

    home, first, commands = bound_native_turn
    entered, release = threading.Event(), threading.Event()

    def runner(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return CleanerExecutionResult(False, outcome_unknown=True)

    cleaning = None
    if conflict != "identity_mismatch":
        cleaning = asyncio.create_task(asyncio.to_thread(run_slot, home, SLOT_A, runner))
        assert await asyncio.to_thread(entered.wait, 4)
        if conflict == "unknown":
            release.set()
            assert (await cleaning)["outcome"] == "unknown"
    _write_slot_overlay(home, enabled=False)
    registration = agy_projects_dir() / f"{SLOT_A.project_id}.json"
    if conflict == "identity_mismatch":
        atomic_write_json(registration, {"id": SLOT_B.project_id, "projectResources": {}})
        error = "identity differs"
    else:
        registration.unlink()
        error = "slot guard is held" if conflict == "in_progress" else "no confirmed end"
    owner = agy_slots._owner_path(SLOT_A)
    before = owner.read_bytes()
    reg = Registry(home, load_config(home), runtime_context="coordinator")
    await reg.start()
    try:
        with pytest.raises(agy_slots.SlotGuardError, match=error):
            await reg.dispatch_task(
                "antigravity", "follow-up", str(home), session_id=first["session_id"], user_requested=True
            )
        assert list(reg.tasks) == [first["task_id"]] and len(commands) == 1
        assert owner.read_bytes() == before
    finally:
        release.set()
        if cleaning is not None:
            await cleaning
        await reg.stop()


@pytest.mark.parametrize("old_unconfirmed", [False, True])
def test_reassigned_slot_only_shows_its_own_latest_receipt(enabled_home, old_unconfirmed):
    home = enabled_home
    original = SLOT_A
    replacement = AgySlotSpec(name=original.name, project_id=EXTERNAL_PROJECT_ID)
    atomic_write_json(
        agy_projects_dir() / f"{replacement.project_id}.json", {"id": replacement.project_id, "projectResources": {}}
    )
    server = SimpleNamespace(
        home=home,
        bound_port=5001,
        agy_now_fn=lambda: FIXED_NOW,
        agy_projects_dir_override=agy_projects_dir(),
        agy_cleaner_runner=lambda *a, **kw: CleanerExecutionResult(True),
    )

    def get_receipts():
        status, body = _json_req(server, "GET", "/api/agy/slots")
        assert status == 200 and body["receipt_error"] is None
        row = next(row for row in body["slots"] if row["name"] == original.name)
        return row["project_id"], row["last_cleanup"], body["last_cleanup"]

    def inventory(request, **kwargs):
        candidate = "old-candidate" if request.project_id == original.project_id else "new-candidate"
        return CleanerExecutionResult(
            True, checked=1, would_delete=1, would_delete_ids=(candidate,), eligible_ids=(candidate,)
        )

    def unconfirmed(*args, **kwargs):
        return CleanerExecutionResult(False, outcome_unknown=True)

    old = run_slot(home, original, unconfirmed if old_unconfirmed else inventory)
    path = agy_slots.agy_slot_receipts_path(home)
    history = path.read_bytes()
    assert get_receipts() == (original.project_id, old, old)
    config = home / "agents.toml"
    original_config = config.read_text(encoding="utf-8")
    config.write_text(original_config.replace(original.project_id, replacement.project_id), encoding="utf-8")
    assert get_receipts() == (replacement.project_id, None, old)
    assert path.read_bytes() == history
    new = run_slot(home, replacement, inventory)
    assert get_receipts() == (replacement.project_id, new, new)
    config.write_text(original_config, encoding="utf-8")
    assert get_receipts() == (original.project_id, old, new)
    if old_unconfirmed:
        stored = agy_slots._load_cleanup_receipts(home)
        assert agy_slots._unconfirmed_operation(stored, original.project_id) == old["operation_id"]
        with pytest.raises(SlotCleanupConflictError, match="no confirmed end"):
            run_slot(home, original, unexpected_runner)
        assert get_receipts() == (original.project_id, old, new)
        return
    latest = run_slot(home, original, inventory)
    assert latest["operation_id"] != old["operation_id"]
    assert get_receipts() == (original.project_id, latest, latest)
    config.write_text(original_config.replace(original.project_id, replacement.project_id), encoding="utf-8")
    assert get_receipts() == (replacement.project_id, new, latest)


def test_interrupted_dashboard_keeps_unconfirmed_operation_across_restart(enabled_home):
    home = enabled_home
    spec = releasable_slot(home)

    class SimulatedStop(BaseException):
        pass

    def interrupted(*a, **kw):
        raise SimulatedStop()

    with pytest.raises(SimulatedStop):
        run_slot(home, spec, interrupted)
    row = next(r for r in overview(home)["slots"] if r["name"] == spec.name)
    assert row["unconfirmed_operation_id"] == row["last_cleanup"]["operation_id"]
    assert row["last_cleanup"]["outcome"] == "unconfirmed" and row["last_cleanup"]["deleted"] is None
    with pytest.raises(SlotCleanupConflictError):
        run_slot(home, spec, unexpected_runner)


def test_no_raw_cli_output_in_http_history_or_logs(enabled_home, monkeypatch, caplog):
    home = enabled_home
    spec = releasable_slot(home)
    marker = "synthetic-unlabelled-value"
    stderr = ("token=" + "a" * 510 + marker + "\n" + marker).encode()
    monkeypatch.setattr(agy_slots, "resolve_command", lambda *a: ["fixture"])
    monkeypatch.setattr(
        agy_slots.subprocess,
        "Popen",
        lambda *a, **kw: SimpleNamespace(communicate=lambda **kw: (None, stderr), returncode=7),
    )
    server = SimpleNamespace(
        home=home,
        bound_port=5001,
        csrf_token="unit",
        agy_now_fn=lambda: FIXED_NOW,
        agy_projects_dir_override=agy_projects_dir(),
        agy_cleaner_runner=None,
    )
    code, response = _json_req(server, "POST", "/api/agy/slots/cleanup", csrf="unit", payload={"slot": spec.name})
    assert code == 502 and response["outcome"] == "unknown"
    assert "agy exit 7" in response["errors"][0] and "stderr present=True" in response["errors"][0]
    assert marker not in json.dumps(response)
    assert marker not in agy_slots.agy_slot_receipts_path(home).read_text() and marker not in caplog.text


def test_verified_partial_inventory_preserves_ids_and_safe_error(monkeypatch):
    replies = iter(
        [
            {
                "ok": True,
                "body": {
                    "conversations": [
                        {
                            "id": "fixture-eligible",
                            "metadata": {"projectId": SLOT_A.project_id},
                            "state": {"runState": "RUN_STATE_IDLE", "updateTime": "2000-01-01T00:00:00Z"},
                        }
                    ],
                    "nextPageToken": "second",
                },
            },
            {"ok": False},
        ]
    )
    monkeypatch.setattr(agy_slot_worker, "_call_rpc", lambda *a, **kw: next(replies))
    request = CleanerRequest(SLOT_A.name, SLOT_A.project_id, (SLOT_A.project_id,), FIXED_NOW, True)
    raw = run_cleanup_request(
        {
            "operation_id": request.operation_id,
            "slot": SLOT_A.name,
            "project_id": SLOT_A.project_id,
            "dry_run": True,
            "allowed_project_ids": [SLOT_A.project_id],
            "cutoff_utc": FIXED_NOW.isoformat(),
        },
        env={
            "ANTIGRAVITY_CSRF_TOKEN": "unit-marker",
            "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:10000",
            "ANTIGRAVITY_CONVERSATION_ID": "unit-own",
        },
    )
    partial = agy_slots.parse_worker_receipt(raw, request.identity)
    assert not partial.ok and not partial.outcome_unknown and partial.checked == 1
    assert partial.eligible_ids == ("fixture-eligible",) and partial.errors == ("list_failed",)


def test_valid_worker_counts_survive_unconfirmed_process_timeout(enabled_home, monkeypatch):
    home = enabled_home
    spec = releasable_slot(home)
    monkeypatch.setattr(agy_slots, "resolve_command", lambda *a: ["fixture"])

    def fake_process(argv, *, cwd, **kwargs):
        request = json.loads((Path(cwd) / "request.json").read_text())

        def timeout(**kwargs):
            assert request["allowed_project_ids"] == [spec.project_id]
            raw = {k: request[k] for k in ("operation_id", "slot", "project_id", "dry_run")}
            atomic_write_json(
                Path(cwd) / "result.json",
                {
                    **raw,
                    **_batch_fields(request),
                    "ok": True,
                    "checked": 1,
                    "deleted": 0,
                    "deleted_ids": [],
                    "would_delete": 1,
                    "would_delete_ids": ["verified-id"],
                    "rejected_delete_ids": [],
                    "unconfirmed_delete_ids": [],
                    "skipped_recent": 0,
                    "skipped_running": 0,
                    "skipped_unverified": 0,
                    "eligible_ids": ["verified-id"],
                    "errors": [],
                },
            )
            raise subprocess.TimeoutExpired("fixture", timeout=1)

        return SimpleNamespace(communicate=timeout, poll=lambda: 0)

    monkeypatch.setattr(agy_slots.subprocess, "Popen", fake_process)
    result = run_slot(home, spec, None)
    assert result["outcome"] == "unknown" and result["counts_confirmed"] is True
    assert result["checked"] == 1 and result["eligible_ids"] == ["verified-id"]
    with pytest.raises(SlotCleanupConflictError):
        run_slot(home, spec, unexpected_runner)


@pytest.mark.parametrize("prior", ["null", "artifacts", "quarantine"])
async def test_registry_cannot_reinitialize_lost_state_as_empty(tmp_path, prior):
    from agent_bridge.registry import Registry

    home = tmp_path
    _write_slot_overlay(home)
    path = state_path(home)
    if prior == "null":
        path.write_text("null")
    elif prior == "artifacts":
        (home / "receipts" / "previous.json").write_text("{}")
    else:
        (home / "state.json.corrupt-fixture").write_text("{")
    reg = Registry(home, load_config(home), runtime_context="coordinator")
    with pytest.raises(agy_slots.SlotGuardError):
        await reg.start()
    assert not path.exists() or path.read_text() == "null"


def test_legacy_receipt_safe_projection_preserves_original(enabled_home):
    home = enabled_home
    marker = "legacy-fixture-output"
    row = {
        "slot": SLOT_A.name,
        "project_id": SLOT_A.project_id,
        "ok": False,
        "dry_run": True,
        "errors": [marker],
        "checked": 0,
        "deleted": 0,
    }
    path = agy_slots.agy_slot_receipts_path(home)
    atomic_write_json(path, {"last_cleanup": row, "by_slot": {SLOT_A.name: row}})
    before = path.read_bytes()
    desc = overview(home)
    assert desc["last_cleanup"]["outcome"] == "historical_unverified" and marker not in json.dumps(desc)
    assert path.read_bytes() == before


def test_worker_repeated_command_does_not_replace_first_receipt(tmp_path, monkeypatch):
    request = tmp_path / "request.json"
    result = tmp_path / "result.json"
    atomic_write_json(request, {"dry_run": False})
    calls = []

    def fake_worker(obj):
        calls.append(obj)
        return {"ok": True}

    monkeypatch.setattr(agy_slot_worker, "run_cleanup_request", fake_worker)
    args = [str(request), str(result)]
    assert agy_slot_worker.main(args) == 0
    before = result.read_bytes()
    request.write_text("{")
    assert agy_slot_worker.main(args) == 1
    assert result.read_bytes() == before and len(calls) == 1


def test_missing_origin_and_default_port_origin_semantics(enabled_home):
    home = enabled_home
    server = SimpleNamespace(
        home=home,
        bound_port=80,
        csrf_token="unit",
        agy_now_fn=lambda: FIXED_NOW,
        agy_projects_dir_override=agy_projects_dir(),
        agy_cleaner_runner=unexpected_runner,
    )
    code, _ = _json_req(
        server,
        "POST",
        "/api/agy/slots/cleanup",
        csrf="unit",
        payload={"slot": "unknown"},
        extra_headers={"Host": "localhost:80", "Origin": "http://localhost"},
    )
    assert code == 400  # Reached slot-name validation after accepting the effective origin.


async def test_independent_registries_can_queue_concurrent_new_turns_into_active_slot(enabled_home, monkeypatch):
    from agent_bridge.models import TurnResult
    from agent_bridge.registry import Registry

    home = enabled_home
    monkeypatch.setattr("agent_bridge.adapters.antigravity.select_active_slot", lambda cfg: SLOT_A)
    monkeypatch.setattr("agent_bridge.registry.owner_alive", lambda pid, stamp: pid in (11, 22))
    a, b = (
        Registry(home, load_config(home), owner_pid=pid, owner_create_time=1, runtime_context="coordinator")
        for pid in (11, 22)
    )

    async def turn(self, session, task):
        return TurnResult(text="fixture", native_session_id=f"native-{task.task_id}")

    monkeypatch.setattr(AgyAdapter, "run_turn", turn)
    await a.start()
    await b.start()
    try:
        work = [reg.dispatch_task("antigravity", "fixture", str(home), user_requested=True) for reg in (a, b)]
        tickets = await asyncio.gather(*work)
        for reg, ticket in zip((a, b), tickets, strict=True):
            assert ticket["persisted"]
            assert (await reg.wait_task(ticket["task_id"], timeout_sec=5))["status"] == "completed"
        state = json.loads(state_path(home).read_text())
        assert len(state["sessions"]) == 2 and {s["agy_project_id"] for s in state["sessions"]} == {SLOT_A.project_id}
    finally:
        await a.stop()
        await b.stop()


@pytest.mark.parametrize("old_preview", [False, True])
def test_late_matching_receipt_updates_visible_counts_without_releasing_slot(enabled_home, old_preview):
    home = enabled_home
    spec = releasable_slot(home)
    result = run_slot(
        home,
        spec,
        lambda *a, **kw: CleanerExecutionResult(
            False, outcome_unknown=True, errors=("cleaner completion unconfirmed",)
        ),
    )
    assert not result["counts_confirmed"]
    path = agy_slots.agy_slots_dir(home) / "runs" / result["operation_id"] / "result.json"
    identity = {k: result[k] for k in ("operation_id", "slot", "project_id", "dry_run")}
    raw = {
        **identity,
        "ok": True,
        "checked": 1,
        "deleted": 0,
        "would_delete": 1,
        "deleted_ids": [],
        "would_delete_ids": ["late-id"],
        "rejected_delete_ids": [],
        "unconfirmed_delete_ids": [],
        "eligible_ids": ["late-id"],
        "skipped_running": 0,
        "skipped_recent": 0,
        "skipped_unverified": 0,
        "errors": [],
    }
    if old_preview:
        # R2 pending inventory and its still-running worker predate live receipts.
        path_store = agy_slots.agy_slot_receipts_path(home)
        store = json.loads(path_store.read_text(encoding="utf-8"))
        for row in (raw, store["last_cleanup"], store["by_slot"][spec.name]):
            row.pop("rejected_delete_ids")
            row.pop("unconfirmed_delete_ids")
        raw.update(would_delete=0, would_delete_ids=[], skipped_unverified=1)
        atomic_write_json(path_store, store)
    atomic_write_json(path, {**raw, "operation_id": str(uuid.uuid4())})
    assert not overview(home)["last_cleanup"]["counts_confirmed"]
    atomic_write_json(path, raw)
    desc = overview(home)
    row = next(r for r in desc["slots"] if r["name"] == spec.name)
    assert desc["last_cleanup"]["late_worker_receipt"] and desc["last_cleanup"]["checked"] == 1
    assert row["status"] == "unknown" and row["unconfirmed_operation_id"] == identity["operation_id"]
    with pytest.raises(SlotCleanupConflictError):
        run_slot(home, spec, unexpected_runner)


@pytest.mark.parametrize(
    "field,value", [("outcome", ["invalid-fixture-value"]), ("deleted_ids", ["invalid-fixture-value"])]
)
def test_malformed_persisted_operation_is_visible_without_echoing_details(enabled_home, field, value):
    home = enabled_home
    spec = releasable_slot(home)
    row = run_slot(home, spec, lambda *a, **kw: CleanerExecutionResult(True))
    row[field] = value
    atomic_write_json(agy_slots.agy_slot_receipts_path(home), {"by_slot": {spec.name: row}, "last_cleanup": row})
    desc = overview(home)
    assert desc["receipt_error"] and "invalid-fixture-value" not in json.dumps(desc)
    with pytest.raises(SlotCleanupConflictError):
        run_slot(home, spec, unexpected_runner)


@pytest.mark.parametrize(
    "scenario,count,expected_calls,expected_batches,stop",
    [
        ("windows", 53, 53, 2, "completed"),
        ("windows_manual", 53, 53, 2, "completed"),
        ("later_cli", 53, 50, 1, "residual_locked"),
        ("later_incomplete", 53, 50, 1, "residual_locked"),
        ("later_scan_error", 53, 50, 1, "residual_locked"),
        ("cap", 501, 500, 10, "batch_limit"),
        ("reject", 87, 50, 1, "no_progress"),
        ("mixed", 53, 53, 2, "worker_failed"),
        ("changed", 53, 50, 2, "no_progress"),
        ("busy", 53, 50, 1, "admission_changed"),
        ("midnight", 53, 50, 1, "admission_changed"),
        ("unknown", 53, 51, 2, "unknown"),
        ("late", 53, 50, 2, "unknown"),
        ("preview", 84, 0, 1, "preview"),
    ],
)
def test_bounded_cleanup_through_production_runner(
    enabled_home, monkeypatch, scenario, count, expected_calls, expected_batches, stop
):
    home = enabled_home
    spec = releasable_slot(home)
    manual = scenario == "windows_manual"
    if manual:
        scenario = "windows"
    interrupted_scan = scenario in {"later_cli", "later_incomplete", "later_scan_error"}
    windows = scenario in {"windows", "preview"} or interrupted_scan
    monkeypatch.setattr(agy_slots, "_WINDOWS_RESIDUALS", windows)
    profile = _synthetic_cli_profile()
    ids = [str(uuid.UUID(int=i + 1)) for i in range(count)]
    # ids[0] represents an old, independently eligible control conversation.
    artifact = profile / "conversations" / f"{ids[0]}.db"
    artifact.write_bytes(b"fixture old conversation")
    if scenario == "windows":
        nested = agy_slots._extended_path(profile / "brain" / ids[0] / ("long" * 25) / ("path" * 25))
        nested.mkdir(parents=True)
        (nested / "cache").write_bytes(b"fixture cache")
    untouched = [profile / "conversations" / f"{cid}.db" for cid in ids[1:3]]
    if interrupted_scan:
        for file in untouched:
            file.write_bytes(b"untouched fixture")
    residual_scans = []
    new_controls, calls, requests, workspaces = [], [], [], []
    monkeypatch.setattr(agy_slots, "resolve_command", lambda *args: ["fixture-agy"])

    def processes():
        if interrupted_scan and calls:
            residual_scans.append(artifact.exists())
            if len(residual_scans) == 2:
                if scenario == "later_cli":
                    return [{"pid": 72, "name": "AGY.EXE"}], True
                if scenario == "later_scan_error":
                    raise agy_slots.SlotGuardError("agy_cli_process_list_failed")
                return [], False
        if scenario == "busy" and calls:
            return [{"pid": 17, "name": "agy.exe"}], True
        return [], True

    monkeypatch.setattr(agy_slots, "_running_agy_cli_processes", processes)
    if scenario == "midnight":
        _write_slot_overlay(home, rotation_policy="calendar_day")
        spec = SLOT_C
        midnight = CALENDAR_MONDAY + timedelta(days=2)

        class MidnightClock(datetime):
            @classmethod
            def now(cls, tz=None):
                current = midnight if calls else midnight - timedelta(seconds=1)
                return current.astimezone(tz)

        monkeypatch.setattr(agy_slots, "datetime", MidnightClock)

    def rpc(address, token, method, payload, **kwargs):
        if method == "ListConversations":
            # The service can repeat previously acknowledged items and all controls on every listing.
            # The first inventory freezes membership; each batch still rechecks age and activity.
            return {
                "ok": True,
                "body": {
                    "conversations": [
                        {
                            "id": cid,
                            "metadata": {"projectId": spec.project_id},
                            "state": {
                                "runState": "RUN_STATE_RUNNING"
                                if scenario == "changed" and len(requests) == 2
                                else "RUN_STATE_IDLE",
                                "updateTime": "2000-01-01T00:00:00Z",
                            },
                        }
                        for cid in [*ids, *new_controls]
                    ]
                },
            }
        assert method == "DeleteConversation"
        cid = payload["conversationId"]
        assert cid in ids and cid not in calls and cid not in new_controls
        calls.append(cid)
        if scenario == "reject" or (scenario == "mixed" and len(calls) == 2):
            return {"ok": False, "rejected": True}
        if scenario == "unknown" and len(requests) == 2:
            return {"ok": False}
        return {"ok": True, "http_status": 200}

    monkeypatch.setattr(agy_slot_worker, "_call_rpc", rpc)

    def launch(argv, *, cwd, **kwargs):
        directory = Path(cwd)
        req = json.loads((directory / "request.json").read_text())
        requests.append(req)
        workspaces.append(directory)
        number = len(requests)
        assert req["batch_number"] == number and req["project_id"] == spec.project_id
        assert req["operation_id"] == requests[0]["operation_id"] and req["cutoff_utc"] == requests[0]["cutoff_utc"]
        assert req["target_ids"] == (None if number == 1 else ids[(number - 1) * 50 :])
        if scenario == "windows" and number > 1:
            assert not artifact.exists()
        new_controls.append(str(uuid.uuid4()))
        if scenario != "late" or number == 1:
            result = run_cleanup_request(
                req,
                env={
                    "ANTIGRAVITY_CSRF_TOKEN": "synth-marker",
                    "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:41001",
                    "ANTIGRAVITY_CONVERSATION_ID": new_controls[-1],
                },
            )
            atomic_write_json(directory / "result.json", result)
        return SimpleNamespace(communicate=lambda **kw: (None, b""), returncode=0)

    monkeypatch.setattr(agy_slots.subprocess, "Popen", launch)
    if scenario == "midnight":
        result = cleanup_agy_slot(home, spec.name, dry_run=False, confirm=spec.name, projects_dir=agy_projects_dir())
        assert result["outcome"] == "partial" and result["remaining_ids"] == ids[50:]
        assert overview(home, midnight)["last_cleanup"] == result
    else:
        result = run_slot(home, spec, None, dry_run=scenario == "preview")
        assert overview(home)["last_cleanup"] == result
    assert result["receipt_saved"] and result["counts_confirmed"]
    assert result["stop_reason"] == stop and len(result["batches"]) == len(set(workspaces)) == expected_batches
    assert len(calls) == expected_calls and all(
        len(b["http_200_ids"] + b["unconfirmed_delete_ids"] + b["rejected_delete_ids"]) <= 50 for b in result["batches"]
    )
    assert result["http_200_ids"] == result["deleted_ids"]
    assert result["worker_elapsed_ms"] == sum(b["worker_elapsed_ms"] or 0 for b in result["batches"])
    assert not set(new_controls).intersection(result["eligible_ids"])
    assert result["eligible_ids"] == ids and result["checked"] == count + 1
    if scenario == "preview":
        assert result["would_delete_ids"] == ids and result["deleted"] == result["windows_residual_reclaimed"] == 0
        assert artifact.read_bytes() == b"fixture old conversation"
        assert not (Path.home() / ".agent-bridge" / "agy_slot_quarantine").exists()
    elif interrupted_scan:
        assert residual_scans == [True, False] and result["outcome"] == "partial"
        assert result["windows_residual_reclaimed"] == 1 and result["residual_locked"] == 49
        assert (
            result["native_removed"] == 0 and result["http_200_ids"] == ids[:50] and result["remaining_ids"] == ids[50:]
        )
        first, *rest = result["batches"][0]["residuals"]
        assert first["id"] == ids[0] and first["moved"] == ["db"] and first["remaining"] == []
        assert [row["id"] for row in rest] == ids[1:50]
        reason = "agy_cli_running" if scenario == "later_cli" else "agy_cli_scan_unavailable"
        assert all(row["reason"] == reason and row["moved"] == [] and row["remaining"] is None for row in rest)
        assert all(file.read_bytes() == b"untouched fixture" for file in untouched)
    elif scenario == "windows":
        assert result["ok"] and result["has_more"] is False and result["remaining_ids"] == []
        assert (
            result["native_removed"] == 52
            and result["windows_residual_reclaimed"] == 1
            and result["residual_locked"] == 0
        )
        assert result["batches"][0]["has_more"] and not result["batches"][1]["has_more"]
        root = Path.home() / ".agent-bridge" / "agy_slot_quarantine"
        operation = root / result["operation_id"]
        assert quarantine_stats() == {
            "quarantine_bytes": len(b"fixture old conversationfixture cache"),
            "quarantine_entries": 2,
            "quarantine_complete": True,
        }
        # Make the exact TTL boundary independent of filesystem timestamp precision.
        birth = int(max(operation.stat().st_mtime, datetime.fromisoformat(result["executed_at"]).timestamp())) + 1
        os.utime(operation, (birth, birth))
        expires = datetime.fromtimestamp(birth, UTC) + timedelta(days=7)
        config = home / "agents.toml"
        original = config.read_bytes()
        config.write_bytes(original.replace(b"grace_hours =", b"quarantine_retention_days = 0\ngrace_hours ="))
        assert not prune_quarantine(home, now=expires)["removed_operations"] and operation.is_dir()
        config.write_bytes(original)
        assert not prune_quarantine(home, now=expires - timedelta(seconds=1))["removed_operations"]
        other = root / str(uuid.uuid4())
        other.mkdir()
        server = SimpleNamespace(home=home, bound_port=5001, csrf_token="fixture-token")
        route = "/api/agy/slots/quarantine/clear"
        assert _json_req(server, "POST", route, payload={"confirm": "CLEAR"})[0] == 403
        assert (
            _json_req(
                server,
                "POST",
                route,
                csrf=server.csrf_token,
                payload={"confirm": "CLEAR"},
                extra_headers={"Origin": "http://localhost:10001"},
            )[0]
            == 403
        )
        assert _json_req(server, "POST", route, csrf=server.csrf_token, payload={})[0] == 400
        assert operation.is_dir()
        # Manual clear is allowed before expiry; automatic expiry uses the same guarded path.
        from agent_bridge.persist import file_lock

        with file_lock(agy_slots._owner_path(spec).with_suffix(".lock"), timeout_sec=0):
            assert not prune_quarantine(home, now=expires)["removed_operations"]
        extra = operation / "unexpected.txt"
        extra.write_text("keep", encoding="utf-8")
        assert prune_quarantine(home, manual=True)["kept"][operation.name] == "unverified_contents"
        extra.unlink()
        os.utime(operation, (birth, birth))
        if manual:
            code, data = _json_req(server, "POST", route, csrf=server.csrf_token, payload={"confirm": "CLEAR"})
            assert code == 200 and data["quarantine_bytes"] == 0
            cleared = data["result"]
        else:
            cleared = prune_quarantine(home, now=expires)
        assert cleared["removed_operations"] == [result["operation_id"]] and cleared["removed_files"] == 2
        assert cleared["kept"] == {other.name: "unattributed_or_unfinished"}
        code, data = _json_req(server, "POST", route, csrf=server.csrf_token, payload={"confirm": "CLEAR"})
        assert code == 200 and data["result"]["removed_files"] == 0 and other.is_dir()
    else:
        assert artifact.read_bytes() == b"fixture old conversation"  # The non-Windows path never opens the profile.
        assert all(not b["residuals"] for b in result["batches"]) and not result["ok"]
        if scenario == "cap":
            assert result["outcome"] == "partial" and result["remaining_ids"] == ids[500:]
        if scenario == "late":
            assert result["outcome"] == "unknown" and result["deleted_ids"] == ids[:50]
            assert result["has_more"] is None and result["pending_batch_number"] == 2
            raw = run_cleanup_request(
                requests[1],
                env={
                    "ANTIGRAVITY_CSRF_TOKEN": "synth-marker",
                    "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:41001",
                    "ANTIGRAVITY_CONVERSATION_ID": new_controls[-1],
                },
            )
            path = workspaces[1] / "result.json"
            atomic_write_json(path, {**raw, "batch_number": 1})
            assert overview(home)["last_cleanup"]["deleted_ids"] == ids[:50]
            atomic_write_json(path, raw)
            late = overview(home)["last_cleanup"]
            assert late["late_worker_receipt"] and late["outcome"] == "unknown" and late["deleted_ids"] == ids
            assert not late["batches"][1]["process_exited"] and len(requests) == 2
            with pytest.raises(SlotCleanupConflictError):
                run_slot(home, spec, unexpected_runner)


def _verified_http_batch():
    cid = str(uuid.uuid4())
    req = CleanerRequest(SLOT_A.name, SLOT_A.project_id, (SLOT_A.project_id,), FIXED_NOW, False)
    raw = {
        **req.identity,
        **_batch_fields(req.identity),
        "ok": True,
        "checked": 1,
        "eligible_ids": [cid],
        "deleted_ids": [cid],
        "deleted": 1,
        "http_200_ids": [cid],
        "would_delete": 0,
        "would_delete_ids": [],
        "rejected_delete_ids": [],
        "unconfirmed_delete_ids": [],
        "skipped_recent": 0,
        "skipped_running": 0,
        "skipped_unverified": 0,
        "errors": [],
    }
    res = agy_slots.parse_worker_receipt(raw, req.identity)
    assert res.worker_receipt_valid
    return req, replace(res, process_exited=True, profile_matches=True), cid


@pytest.mark.parametrize(
    "gate, reason",
    [
        ("preview", None),
        ("other_os", None),
        ("no_http", None),
        ("no_receipt", "receipt_unverified"),
        ("wrong_project", "receipt_unverified"),
        ("wrong_batch", "receipt_unverified"),
        ("no_self", "receipt_unverified"),
        ("self", "receipt_unverified"),
        ("not_eligible", "receipt_unverified"),
        ("opaque_id", "receipt_unverified"),
        ("process_still_running", "process_exit_unconfirmed"),
        ("profile_mismatch", "cli_profile_unverified"),
        ("cli", "agy_cli_running"),
        ("scan", "agy_cli_scan_unavailable"),
        ("summary_present", "summary_present"),
        ("summary_missing", "summary_unavailable"),
        ("summary_locked", "summary_check_failed"),
        ("existing_quarantine", "quarantine_unavailable"),
    ],
)
def test_windows_residual_requires_each_gate(monkeypatch, gate, reason):
    profile = _synthetic_cli_profile()
    req, res, cid = _verified_http_batch()
    monkeypatch.setattr(agy_slots, "_WINDOWS_RESIDUALS", gate != "other_os")
    db = sqlite3.connect(profile / "conversation_summaries.db")
    source = profile / "conversations" / f"{cid}.db"
    source.write_bytes(b"fixture payload")
    root = Path.home() / ".agent-bridge" / "agy_slot_quarantine" / req.operation_id
    try:
        if gate == "preview":
            req = replace(req, dry_run=True)
        elif gate == "no_http":
            res = replace(res, http_200_ids=())
        elif gate == "no_receipt":
            res = replace(res, worker_receipt_valid=False)
        elif gate == "wrong_project":
            req = replace(req, project_id=SLOT_B.project_id)
        elif gate == "wrong_batch":
            req = replace(req, batch_number=2)
        elif gate == "no_self":
            res = replace(res, self_conversation_id=None)
        elif gate == "self":
            res = replace(res, self_conversation_id=cid.upper())
        elif gate == "not_eligible":
            res = replace(res, eligible_ids=())
        elif gate == "opaque_id":
            res = replace(res, eligible_ids=("not-a-uuid",), http_200_ids=("not-a-uuid",))
        elif gate == "process_still_running":
            res = replace(res, process_exited=False)
        elif gate == "profile_mismatch":
            res = replace(res, profile_matches=False)
        elif gate in ("cli", "scan"):
            monkeypatch.setattr(
                agy_slots,
                "_running_agy_cli_processes",
                lambda: ([{"pid": 123, "name": "AGY.EXE"}], True) if gate == "cli" else ([], False),
            )
        elif gate == "summary_present":
            db.execute("INSERT INTO conversation_summaries VALUES (?)", (cid,))
            db.commit()
        elif gate == "summary_missing":
            db.close()
            (profile / "conversation_summaries.db").unlink()
        elif gate == "summary_locked":
            db.execute("BEGIN EXCLUSIVE")
        elif gate == "existing_quarantine":
            occupied = root / "batch-01" / cid
            agy_slots._extended_path(occupied).mkdir(parents=True)
            agy_slots._extended_path(occupied / source.name).write_bytes(b"prior fixture")
        rows = agy_slots._windows_residuals(req, res)
        if reason:
            (item,) = rows
            assert item["status"] == "residual_locked" and item["reason"] == reason and not item["moved"]
        else:
            assert rows == []
        assert source.read_bytes() == b"fixture payload"
        if gate == "existing_quarantine":
            assert agy_slots._extended_path(occupied / source.name).read_bytes() == b"prior fixture"
        else:
            assert not root.exists()
    finally:
        db.close()


@pytest.mark.parametrize("interrupt_move", [False, True])
def test_windows_quarantine_moves_only_owned_items_and_reports_partial(monkeypatch, interrupt_move):
    monkeypatch.setattr(agy_slots, "_WINDOWS_RESIDUALS", True)
    profile = _synthetic_cli_profile()
    req, res, cid = _verified_http_batch()
    data = profile / "conversations"
    for suffix in (".db", ".db-wal", ".db-shm"):
        (data / (cid + suffix)).write_bytes(suffix.encode())
    unrelated = data / f"{uuid.uuid4()}.db"
    unrelated.write_bytes(b"keep")
    deep = Path(*(["nested-synthetic-data-12345"] * 10), "fixture.txt")
    original = profile / "brain" / cid / deep
    agy_slots._extended_path(original.parent).mkdir(parents=True)
    agy_slots._extended_path(original).write_text("deep fixture", encoding="utf-8")
    destination = Path.home() / ".agent-bridge" / "agy_slot_quarantine" / req.operation_id / "batch-01" / cid
    renames = []
    rename = agy_slots._move_residual

    def rename_fixture(src, dst, before, *, directory):
        renames.append(Path(src).name)
        if interrupt_move and Path(src).name.endswith("-wal"):
            raise PermissionError("fixture sharing violation")
        return rename(src, dst, before, directory=directory)

    monkeypatch.setattr(agy_slots, "_move_residual", rename_fixture)
    (item,) = agy_slots._windows_residuals(req, res)
    assert item["id"] == cid and unrelated.read_bytes() == b"keep"
    assert agy_slots._extended_path(destination / (cid + ".db")).read_bytes() == b".db"
    assert not (data / (cid + ".db")).exists()
    if interrupt_move:
        assert item["status"] == "residual_locked" and item["moved"] == ["db"]
        assert item["reason"] == "move_failed" and item["remaining"] == ["wal", "shm", "brain"]
        assert renames == [cid + ".db", cid + ".db-wal"]
        assert agy_slots._extended_path(original).read_text(encoding="utf-8") == "deep fixture"
    else:
        assert item["status"] == "windows_residual_reclaimed" and item["remaining"] == []
        assert renames == [cid + ".db", cid + ".db-wal", cid + ".db-shm", cid]
        assert agy_slots._extended_path(destination / cid / deep).read_text(encoding="utf-8") == "deep fixture"
    # Reusing an occupied CID quarantine cannot overwrite it or claim a native removal.
    (again,) = agy_slots._windows_residuals(req, res)
    assert again["status"] == "residual_locked" and not again["moved"]


@pytest.mark.parametrize("where", ["source_parent", "brain", "quarantine"])
def test_quarantine_rejects_indirect_roots_and_entries(monkeypatch, tmp_path, where):
    monkeypatch.setattr(agy_slots, "_WINDOWS_RESIDUALS", True)
    profile = _synthetic_cli_profile()
    req, res, cid = _verified_http_batch()
    target = tmp_path / "separate-fixture"
    target.mkdir()
    (target / (cid + ".db")).write_bytes(b"other fixture")
    source_db = profile / "conversations" / (cid + ".db")
    if where == "source_parent":
        link = source_db.parent
        link.rmdir()
    else:
        source_db.write_bytes(b"local fixture")
        link = profile / "brain" / cid if where == "brain" else Path.home() / ".agent-bridge" / "agy_slot_quarantine"
        link.parent.mkdir(exist_ok=True)
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)
    try:
        (item,) = agy_slots._windows_residuals(req, res)
        assert item["status"] == "residual_locked" and item["moved"] == []
        assert (target / (cid + ".db")).read_bytes() == b"other fixture"
        assert list(target.iterdir()) == [target / (cid + ".db")]
    finally:
        if os.name == "nt":
            link.rmdir()
        else:
            link.unlink()


def test_native_removal_uses_readonly_summary_even_if_artifact_roots_are_absent(monkeypatch):
    monkeypatch.setattr(agy_slots, "_WINDOWS_RESIDUALS", True)
    profile = _synthetic_cli_profile()
    req, res, cid = _verified_http_batch()
    (profile / "conversations").rmdir()
    (profile / "brain").rmdir()
    connect = sqlite3.connect
    queries = []

    def connect_readonly(database, **kwargs):
        assert kwargs["uri"] is True and database == (profile / "conversation_summaries.db").as_uri() + "?mode=ro"
        db = connect(database, **kwargs)

        def execute(sql, params):
            queries.append((sql, params))
            return db.execute(sql, params)

        return SimpleNamespace(execute=execute, close=db.close)

    monkeypatch.setattr(agy_slots.sqlite3, "connect", connect_readonly)
    (row,) = agy_slots._windows_residuals(req, res)
    assert queries == [("SELECT COUNT(*) FROM conversation_summaries WHERE conversation_id = ?", (cid,))]
    assert row == {"id": cid, "status": "native_removed", "moved": [], "remaining": [], "reason": None}
    assert not (profile / "brain").exists() and not (profile / "conversations").exists()
    assert not (Path.home() / ".agent-bridge" / "agy_slot_quarantine").exists()


def test_residual_stays_in_place_when_destination_volume_differs(monkeypatch):
    monkeypatch.setattr(agy_slots, "_WINDOWS_RESIDUALS", True)
    profile = _synthetic_cli_profile()
    req, res, cid = _verified_http_batch()
    source = profile / "conversations" / (cid + ".db")
    source.write_bytes(b"original fixture")
    destination = Path.home() / ".agent-bridge" / "agy_slot_quarantine" / req.operation_id / "batch-01" / cid
    inspect = agy_slots._checked_entry

    def fake_volume(path, **kwargs):
        info = inspect(path, **kwargs)
        if info is not None and path == destination:
            return SimpleNamespace(st_dev=info.st_dev + 1, st_ino=info.st_ino)
        return info

    monkeypatch.setattr(agy_slots, "_checked_entry", fake_volume)
    monkeypatch.setattr(agy_slots, "_move_residual", unexpected_runner)
    (row,) = agy_slots._windows_residuals(req, res)
    assert row["status"] == "residual_locked" and row["moved"] == [] and row["remaining"] == ["db"]
    assert (
        source.read_bytes() == b"original fixture" and not agy_slots._extended_path(destination / source.name).exists()
    )


def test_repeated_get_after_interrupted_move_keeps_physical_progress_unknown(enabled_home, monkeypatch):
    home = enabled_home
    spec = releasable_slot(home)
    profile = _synthetic_cli_profile()
    cid = str(uuid.uuid4())
    db = profile / "conversations" / f"{cid}.db"
    wal = db.with_suffix(".db-wal")
    db.write_bytes(b"test db")
    wal.write_bytes(b"test wal")
    monkeypatch.setattr(agy_slots, "_WINDOWS_RESIDUALS", True)
    operation_ids = []

    def confirmed_worker(req, **kwargs):
        operation_ids.append(req.operation_id)
        raw = {
            **req.identity,
            **_batch_fields(req.identity),
            "ok": True,
            "checked": 1,
            "eligible_ids": [cid],
            "http_200_ids": [cid],
            "deleted_ids": [cid],
            "deleted": 1,
            "rejected_delete_ids": [],
            "unconfirmed_delete_ids": [],
            "would_delete": 0,
            "would_delete_ids": [],
            "skipped_running": 0,
            "skipped_recent": 0,
            "skipped_unverified": 0,
            "errors": [],
        }
        directory = agy_slots._batch_workspace(home, req.operation_id, req.batch_number)
        directory.mkdir(parents=True)
        atomic_write_json(directory / "result.json", raw)
        result = agy_slots.parse_worker_receipt(raw, req.identity)
        assert result.worker_receipt_valid
        return replace(result, process_exited=True, profile_matches=True)

    class ParentStopped(BaseException):
        pass

    move = agy_slots._move_residual

    def stop_before_wal(source, destination, before, **kwargs):
        if source == wal:
            raise ParentStopped()
        move(source, destination, before, **kwargs)

    monkeypatch.setattr(agy_slots, "_move_residual", stop_before_wal)
    with pytest.raises(ParentStopped):
        run_slot(home, spec, confirmed_worker, dry_run=False)
    (operation_id,) = operation_ids
    quarantine = Path.home() / ".agent-bridge" / "agy_slot_quarantine" / operation_id / "batch-01" / cid
    moved_db = agy_slots._extended_path(quarantine / db.name)
    owner = agy_slots._owner_path(spec)
    receipts = agy_slots.agy_slot_receipts_path(home)
    before_get = (owner.read_bytes(), receipts.read_bytes(), moved_db.read_bytes(), wal.read_bytes())
    assert not db.exists() and before_get[2:] == (b"test db", b"test wal")

    monkeypatch.setattr(agy_slots, "_windows_residuals", unexpected_runner)
    monkeypatch.setattr(agy_slots, "_move_residual", unexpected_runner)
    for _ in range(2):
        server = SimpleNamespace(
            home=home,
            bound_port=5001,
            agy_now_fn=lambda: FIXED_NOW,
            agy_projects_dir_override=agy_projects_dir(),
            agy_cleaner_runner=unexpected_runner,
        )
        code, body = _json_req(server, "GET", "/api/agy/slots")
        assert code == 200
        slot = next(row for row in body["slots"] if row["name"] == spec.name)
        assert slot["status"] == "unknown" and slot["unconfirmed_operation_id"] == operation_id
        view = body["last_cleanup"]
        assert slot["last_cleanup"] == view and view["late_worker_receipt"] and view["counts_confirmed"]
        assert view["http_200_ids"] == [cid] and view["deleted"] == 1 and view["residual_locked"] == 1
        assert view["native_removed"] == view["windows_residual_reclaimed"] == 0
        (row,) = view["batches"][0]["residuals"]
        assert row["id"] == cid and row["status"] == "residual_locked"
        assert row["moved"] is None and row["remaining"] is None
        assert (owner.read_bytes(), receipts.read_bytes(), moved_db.read_bytes(), wal.read_bytes()) == before_get
        assert not db.exists() and not agy_slots._extended_path(quarantine / wal.name).exists()
    with pytest.raises(SlotCleanupConflictError):
        run_slot(home, spec, unexpected_runner, dry_run=False)
    assert operation_ids == [operation_id]


def _release_rows(home, spec, now=FIXED_NOW):
    return agy_slots.list_agy_binding_releases(home, spec.name, now=now)["candidates"]


def _selected(rows):
    return [{"session_id": row["session_id"], "snapshot": row["snapshot"]} for row in rows]


def _release(home, spec, rows, now=FIXED_NOW):
    return agy_slots.release_agy_bindings(
        home, spec.name, project_id=spec.project_id, confirm=spec.name, bindings=_selected(rows), now=now
    )


def _release_binding(home, spec, *, cid=None, **extra):
    return {
        **idle_binding(home, spec, cid),
        "session_id": "sess_" + uuid.uuid4().hex,
        "owner_pid": os.getpid(),
        "native_session_id": cid,
        **extra,
    }


def _release_task(row, *, status="failed", **extra):
    return Task(
        task_id="task_" + uuid.uuid4().hex,
        session_id=row["session_id"],
        agent=row["agent"],
        cwd=row["cwd"],
        message="synthetic",
        status=status,
        **extra,
    ).model_dump(mode="json")


@contextlib.contextmanager
def _release_dashboard(home, now, *, runner=unexpected_runner):
    from agent_bridge.dashboard_server import create_dashboard_server

    with create_dashboard_server(
        home=home,
        port=0,
        backfill=False,
        agy_cleaner_runner=runner,
        agy_projects_dir_override=agy_projects_dir(),
        agy_now_fn=lambda: now,
    ) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


def _release_http(server, method, path="/api/agy/slots", payload=None, *, origin=None, csrf=None):
    with contextlib.closing(http.client.HTTPConnection(server.bound_host, server.bound_port, timeout=5)) as conn:
        conn.request(
            method,
            path,
            body=json.dumps(payload) if payload is not None else None,
            headers={
                "Origin": origin or server.url,
                "Content-Type": "application/json",
                "X-Bridge-CSRF": server.csrf_token if csrf is None else csrf,
            },
        )
        result = conn.getresponse()
        return result.status, json.load(result)


@pytest.mark.parametrize("workers", ["malformed_file", "unverifiable_worker"])
def test_worker_registry_protection_blocks_preview_and_live_cleaner(enabled_home, workers):
    from agent_bridge.paths import pids_path

    home = enabled_home
    spec = releasable_slot(home)
    sessions = []
    if workers == "malformed_file":
        pids_path(home).write_bytes(b"{")
    else:
        item = _release_binding(home, spec, cid=str(uuid.uuid4()))
        sessions.append(item)
        atomic_write_json(pids_path(home), {item["session_id"]: {"pid": "unknown"}})
    atomic_write_json(state_path(home), {"sessions": sessions, "tasks": [], "agy_slot_epoch": str(uuid.uuid4())})
    state_before = state_path(home).read_bytes()
    workers_before = pids_path(home).read_bytes()
    with _release_dashboard(home, FIXED_NOW) as server:
        status, data = _release_http(server, "GET")
        assert status == 200
        [slot] = [row for row in data["slots"] if row["name"] == spec.name]
        assert "worker_unverified" in slot["cleanup_block_reasons"]
        binding = slot["binding_release"]
        assert not binding["candidates"]
        if workers == "malformed_file":
            assert slot["cleanup_readiness"] == "unknown" and binding["error"]
        else:
            assert slot["cleanup_readiness"] == "blocked" and binding["unverified"]
        for dry_run in (True, False):
            code, result = _release_http(
                server,
                "POST",
                "/api/agy/slots/cleanup",
                {"slot": spec.name, "dry_run": dry_run, "confirm": spec.name},
            )
            assert (code, result["outcome"]) == (409, "not_started")
    assert state_path(home).read_bytes() == state_before
    assert pids_path(home).read_bytes() == workers_before


@pytest.mark.parametrize("policy", ["grace_hours", "calendar_day"])
def test_binding_release_mixed_existing_shapes_through_real_http(enabled_home, monkeypatch, policy):
    home = enabled_home
    _write_slot_overlay(home, rotation_policy=policy, cleaner_mode="disabled")
    cfg = load_config(home).get("antigravity").agy_slots
    now = next(
        instant
        for n in range(3)
        if _find_roles_for_now(cfg, instant := FIXED_NOW + timedelta(days=n))["releasable"] == SLOT_C
    )
    old_time = (now - timedelta(days=4)).isoformat()
    recent_time = (now - timedelta(minutes=1)).isoformat()
    legacy = _release_binding(home, SLOT_C, last_active_at=old_time)
    for field in ("agy_first_task_id", "agy_reused", "agy_native_identity_conflict"):
        legacy.pop(field)
    old_task = _release_task(legacy, error="bridge_restarted", finished_at=old_time)
    old_task.pop("agy_launch_attempted")
    old_task.pop("agy_launch_persistence_required")
    conflicted = _release_binding(
        home, SLOT_C, cid=str(uuid.uuid4()), agy_native_identity_conflict=True, agy_reused=True
    )
    orphan = _release_binding(home, SLOT_C, cid=str(uuid.uuid4()))
    cancelled, timed_out, ordinary, no_history = (_release_binding(home, SLOT_C) for _ in range(4))
    recent_legacy = {**legacy, "session_id": "sess_" + uuid.uuid4().hex, "last_active_at": recent_time}
    earlier_task = _release_binding(home, SLOT_C)
    missing_task = _release_binding(home, SLOT_C)
    timed_out.update(turns=12, agy_reused=True)
    no_history.pop("last_active_at")
    protected = [no_history, recent_legacy, earlier_task, missing_task]
    eligible = [legacy, conflicted, orphan, cancelled, timed_out, ordinary]
    pending = _release_binding(home, SLOT_C)
    untouched = [
        _release_binding(home, SLOT_A),
        _release_binding(home, SLOT_B),
        pending,
        _release_binding(home, SLOT_C, proc_state="busy"),
        _release_binding(home, SLOT_C, agy_project_id=str(uuid.uuid4())),
        _release_binding(home, SLOT_C, proc_state="dead", agy_cleanup_id=str(uuid.uuid4())),
    ]
    tasks = [
        old_task,
        _release_task(cancelled, status="cancelled", agy_launch_attempted=True, finished_at=old_time),
        _release_task(timed_out, error="turn_timeout", agy_launch_attempted=True, finished_at=old_time),
        _release_task(ordinary, error="transport failure", agy_launch_attempted=False, finished_at=old_time),
        _release_task(recent_legacy, error="bridge_restarted", finished_at=now.isoformat()),
        _release_task(earlier_task, created_at=old_time, finished_at=recent_time),
        _release_task(earlier_task, created_at=(now - timedelta(days=3)).isoformat(), finished_at=old_time),
        _release_task(missing_task),
        _release_task(pending, status="queued"),
    ]
    payload = {"sessions": [*eligible, *protected, *untouched], "tasks": tasks, "requests": []}
    atomic_write_json(state_path(home), payload)
    trace_dir = home / "transcripts"
    cid = str(uuid.uuid4())
    transcript = trace_dir / f"{legacy['session_id']}.jsonl"
    events = [{"type": "prompt_sent", "data": {}}]
    events.append({"type": "raw", "data": {"payload": {"event": "init", "init": {"conversationId": cid}}}})
    events.extend(
        {"type": "message_chunk", "data": {"payload": {"event": "step_update", "conversationId": cid}}}
        for _ in range(67)
    )
    events.extend({"type": "tool_call", "data": {"truncated": True}} for _ in range(5))
    trace_bytes = "".join(json.dumps(event) + "\n" for event in events).encode()
    transcript.write_bytes(trace_bytes)
    bad_trace = trace_dir / f"{timed_out['session_id']}.jsonl"
    bad_trace.write_bytes(b'{"type":' + b"?" * 300_000)

    (agy_projects_dir() / f"{SLOT_C.project_id}.json").unlink()
    monkeypatch.setattr(agy_slots, "_running_agy_cli_processes", unexpected_runner)
    monkeypatch.setattr(agy_slots, "_windows_residuals", unexpected_runner)
    monkeypatch.setattr(psutil.Process, "kill", unexpected_runner)
    original_open = Path.open

    def reject_transcript_reads(path, *args, **kwargs):
        if path.parent == trace_dir:
            pytest.fail("release opened a historical transcript")
        return original_open(path, *args, **kwargs)

    route = "/api/agy/slots/bindings/release"
    with monkeypatch.context() as guard, _release_dashboard(home, now) as server:
        guard.setattr(Path, "open", reject_transcript_reads)
        code, status = _release_http(server, "GET")
        assert code == 200
        [slot] = [r for r in status["slots"] if r["name"] == SLOT_C.name]
        assert slot["status"] == "unknown" and not status["cleaner"]["available"]
        candidates = slot["binding_release"]["candidates"]
        assert {item["session_id"] for item in candidates} == {row["session_id"] for row in eligible}
        assert {item["last_task_status"] for item in candidates} == {None, "failed", "cancelled"}
        assert any(item["has_native_id"] for item in candidates)
        assert all(item["last_active_at"] is not None for item in candidates)
        assert slot["binding_release"]["unverified"] == {
            row["session_id"]: "binding activity is recent or unverified" for row in protected
        }
        selection = candidates[:-1]
        confirm = {
            "slot": SLOT_C.name,
            "project_id": SLOT_C.project_id,
            "confirm": SLOT_C.name,
            "bindings": _selected(selection),
        }
        before = state_path(home).read_bytes()
        assert _release_http(server, "POST", route, confirm, csrf="wrong")[0] == 403
        assert _release_http(server, "POST", route, confirm, origin="http://localhost:1")[0] == 403
        assert _release_http(server, "POST", route, {**confirm, "acknowledge_unknown_native_session": "old"})[0] == 400
        assert _release_http(server, "POST", route, {**confirm, "confirm": "SLOTC"})[0] == 400
        for row in protected:
            request = {
                **confirm,
                "bindings": [*confirm["bindings"], {"session_id": row["session_id"], "snapshot": "0" * 64}],
            }
            assert _release_http(server, "POST", route, request)[0] == 409
            assert state_path(home).read_bytes() == before
        code, result = _release_http(server, "POST", route, confirm)
        assert code == 200 and result["effect"] == "release_bridge_continuation_only"
        assert result["released_session_ids"] == [item["session_id"] for item in selection]
        now_closed = state_path(home).read_bytes()
        assert _release_http(server, "POST", route, confirm)[0] == 409
        assert state_path(home).read_bytes() == now_closed
    after = json.loads(state_path(home).read_bytes())
    assert after["tasks"] == tasks
    assert after["agy_binding_release_epochs"] == {SLOT_C.project_id: result["operation_id"]}
    chosen = set(result["released_session_ids"])
    assert after["sessions"] == [
        {**row, "proc_state": "dead", "agy_cleanup_id": agy_slots.BINDING_RELEASE_PREFIX + result["operation_id"]}
        if row["session_id"] in chosen
        else row
        for row in payload["sessions"]
    ]
    assert transcript.read_bytes() == trace_bytes and bad_trace.stat().st_size > 300_000


@pytest.mark.parametrize("grace_hours", [12, 24, 36])
def test_binding_release_slot_cooldown_is_exact_and_uses_24_hour_floor(enabled_home, grace_hours):
    home = enabled_home
    spec = releasable_slot(home)
    _write_slot_overlay(home, grace_hours=grace_hours)
    cfg = load_config(home).get("antigravity").agy_slots
    _, schedule = compute_slot_schedule(cfg, now=FIXED_NOW)
    [timing] = [timing for timing in schedule if timing.spec == spec]
    assert timing.last_active_end is not None
    cutoff = timing.last_active_end.astimezone(UTC) + timedelta(hours=max(24, grace_hours))
    row = _release_binding(home, spec)
    atomic_write_json(state_path(home), {"sessions": [row], "tasks": []})
    assert _release_rows(home, spec, cutoff - timedelta(microseconds=1)) == []
    candidates = _release_rows(home, spec, cutoff)
    assert len(candidates) == 1
    with pytest.raises(SlotCleanupConflictError, match="active or cooling"):
        _release(home, spec, candidates, cutoff + timedelta(days=1))
    with pytest.raises(SlotCleanupConflictError, match="refresh the selection"):
        _release(home, spec, candidates, cutoff + timedelta(days=3))
    assert _release(home, spec, candidates, cutoff)["released_session_ids"] == [row["session_id"]]


@pytest.mark.parametrize(
    "guard",
    [
        "running",
        "queued",
        "spawning",
        "ready",
        "busy",
        "registered_pid",
        "session_pid",
        "unverified_pid",
        "invalid_registry",
        "native_changed",
        "activity_changed",
    ],
)
def test_binding_release_rejects_stale_batch_atomically(enabled_home, monkeypatch, guard):
    from agent_bridge.paths import pids_path

    home = enabled_home
    spec = releasable_slot(home)
    left = _release_binding(home, spec, cid=str(uuid.uuid4()))
    right = _release_binding(home, spec)
    state = {"sessions": [left, right], "tasks": []}
    atomic_write_json(state_path(home), state)
    rows = _release_rows(home, spec)
    assert len(rows) == 2
    pid = 809212

    def process(candidate):
        assert candidate == pid
        if guard == "unverified_pid":
            raise psutil.AccessDenied(pid)
        return SimpleNamespace(is_running=lambda: True, create_time=lambda: 123.25, exe=lambda: "agy.exe")

    monkeypatch.setattr(agy_slots.psutil, "Process", process)
    if guard in {"running", "queued"}:
        state["tasks"] = [_release_task(right, status=guard)]
    elif guard in {"spawning", "ready", "busy"}:
        right["proc_state"] = guard
    elif guard in {"registered_pid", "unverified_pid"}:
        atomic_write_json(
            pids_path(home), {right["session_id"]: {"pid": pid, "create_time": 123.25, "image_name": "agy.exe"}}
        )
    elif guard == "invalid_registry":
        pids_path(home).write_text("{", encoding="utf-8")
    elif guard == "session_pid":
        right.update(pid=pid, pid_create_time=123.25, image_name="agy.exe")
    elif guard == "native_changed":
        left["native_session_id"] = str(uuid.uuid4())
    else:
        right["last_active_at"] = FIXED_NOW.isoformat()
    atomic_write_json(state_path(home), state)
    before = state_path(home).read_bytes()
    with pytest.raises(SlotCleanupConflictError) as failure:
        _release(home, spec, rows)
    if guard == "unverified_pid":
        assert "pids.json" in str(failure.value)
    if guard == "invalid_registry":
        assert "registry is unreadable" in str(failure.value)
    assert state_path(home).read_bytes() == before


def test_binding_release_ignores_recycled_pid_and_live_registry_owner(enabled_home, monkeypatch):
    from agent_bridge.paths import pids_path

    home = enabled_home
    spec = releasable_slot(home)
    session = _release_binding(home, spec, owner_pid=881, pid=881)
    other = _release_binding(home, spec, pid=882, pid_create_time=123.5, image_name="agy.exe")
    atomic_write_json(state_path(home), {"sessions": [session, other], "tasks": []})
    atomic_write_json(
        pids_path(home),
        {
            session["session_id"]: {"owner_pid": 881},
            other["session_id"]: {"pid": 882, "create_time": 123.5, "image_name": "agy.exe"},
        },
    )
    monkeypatch.setattr(
        agy_slots.psutil,
        "Process",
        lambda pid: SimpleNamespace(
            is_running=lambda: True, create_time=lambda: 124.5, exe=lambda: "bridge.exe" if pid == 881 else "agy.exe"
        ),
    )
    assert set(_release(home, spec, _release_rows(home, spec))["released_session_ids"]) == {
        session["session_id"],
        other["session_id"],
    }


def test_binding_release_cli_lists_and_never_defaults_to_all(enabled_home, capsys, monkeypatch):
    from agent_bridge.cli import main

    home = enabled_home
    config = load_config(home).get("antigravity").agy_slots
    spec = _find_roles_for_now(config, datetime.now(UTC))["releasable"]
    monkeypatch.setenv("AGENT_BRIDGE_HOME", str(home))
    monkeypatch.delenv("AGENT_BRIDGE_PARENT_CONTEXT", raising=False)
    rows = [_release_binding(home, spec), _release_binding(home, spec, cid=str(uuid.uuid4()))]
    atomic_write_json(state_path(home), {"sessions": rows, "tasks": []})
    main(["agy-slots", "list-bindings", spec.name])
    index = json.loads(capsys.readouterr().out)
    [first, second] = index["candidates"]
    args = ["agy-slots", "release-bindings", spec.name, "--confirm", spec.name, "--project-id", spec.project_id]
    before = state_path(home).read_bytes()
    with pytest.raises(SystemExit) as exc:
        main(args)
    assert exc.value.code == 2 and state_path(home).read_bytes() == before
    capsys.readouterr()
    main([*args, "--binding", f"{first['session_id']}={first['snapshot']}"])
    assert json.loads(capsys.readouterr().out)["released_session_ids"] == [first["session_id"]]
    main(["agy-slots", "list-bindings", spec.name])
    assert json.loads(capsys.readouterr().out)["candidates"] == [second]


def drive_agy_restart(
    profile, spec, boundary, events, native_id, request_id, other_sessions=(), *, queue_delay=0, stream_delay=0
):
    from agent_bridge.paths import transcript_path

    home = profile / "bridge"
    _write_slot_overlay(home)
    _write_projects(profile / ".gemini/config/projects")
    (profile / "work").mkdir()
    if other_sessions:
        atomic_write_json(state_path(home), {"sessions": list(other_sessions), "tasks": []})
    case = profile / "case.json"
    atomic_write_json(
        case,
        {
            "slot": spec.name,
            "boundary": boundary,
            "native_events": events,
            "native_id": native_id,
            "request_id": request_id,
            "queue_delay": queue_delay,
            "stream_delay": stream_delay,
        },
    )
    src = Path(__file__).resolve().parents[1] / "src"
    result = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).with_name("agy_restart_driver.py")), str(case)],
        env={**os.environ, "PYTHONPATH": str(src), "AGENT_BRIDGE_HOME": str(home)},
        cwd=profile,
        capture_output=True,
        text=True,
        timeout=25,
    )
    assert result.returncode in (0, 73), result.stderr
    observed = json.loads(result.stdout)
    saved = json.loads(state_path(home).read_bytes())
    [task] = saved["tasks"]
    target = next(row for row in saved["sessions"] if row["session_id"] == task["session_id"])
    return result.returncode, observed, home, saved, transcript_path(target["session_id"], home)


async def test_agy_native_identity_lands_before_hard_restart(tmp_path, monkeypatch):
    from agent_bridge.adapters import antigravity
    from agent_bridge.registry import Registry

    cid = str(uuid.uuid4())
    request_id = str(uuid.uuid4())
    events = [{"event": "init", "init": {"conversationId": cid, "projectId": SLOT_A.project_id}}]
    code, observed, home, saved, trace = drive_agy_restart(tmp_path, SLOT_A, "after_init", events, cid, request_id)
    assert code == 73 and observed == {"boundary": "after_init", "spawns": 1, "prompts": 1}
    before = saved["sessions"][0]["native_session_id"]
    assert saved["tasks"][0]["status"] in {"queued", "running"}
    monkeypatch.setattr("agent_bridge.registry.install_host_env", lambda *_: None)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    registry = Registry(home, load_config(home), runtime_context="coordinator")
    await registry.start()
    try:
        [session] = list(registry.sessions.values())
        [task] = list(registry.tasks.values())
        assert task.error == "bridge_restarted"
        assert before == session.native_session_id == cid
        assert trace.is_file()
        retry = await registry.dispatch_task(
            "antigravity",
            "synthetic prompt",
            str(tmp_path / "work"),
            user_requested=True,
            request_id=request_id,
        )
        assert retry["reused"] and retry["task_id"] == task.task_id
        commands = []
        events = iter(
            [
                {"event": "init", "conversationId": cid},
                {"event": "result", "result": {"status": "SUCCESS", "conversationId": cid, "response": "continued"}},
            ]
        )

        async def fake_spawn(*args, **kwargs):
            commands.append(args)
            return proc

        async def fake_readline():
            event = next(events, None)
            return json.dumps(event).encode() + b"\n" if event is not None else b""

        async def noop():
            return None

        async def fake_wait():
            return 0

        async def fake_stderr(*args):
            return ""

        proc = SimpleNamespace(
            pid=0,
            returncode=0,
            wait=fake_wait,
            stdin=SimpleNamespace(write=lambda _: None, drain=noop, close=lambda: None),
            stdout=SimpleNamespace(readline=fake_readline),
        )
        monkeypatch.setattr(antigravity, "resolve_command", lambda *_: ["synthetic-agy"])
        monkeypatch.setattr(antigravity, "build_worker_env", lambda *a, **kw: {})
        monkeypatch.setattr(antigravity.asyncio, "create_subprocess_exec", fake_spawn)
        monkeypatch.setattr(AgyAdapter, "_drain_stderr", fake_stderr)
        followup = await registry.dispatch_task(
            "antigravity",
            "synthetic continuation",
            str(tmp_path / "work"),
            session_id=session.session_id,
            user_requested=True,
        )
        result = await registry.wait_task(followup["task_id"], timeout_sec=5)
        assert result["status"] == "completed"
        [command] = commands
        assert command[command.index("--conversation") + 1] == cid and "--project" not in command
    finally:
        await registry.stop()


@pytest.mark.parametrize(
    "boundary", ["queued", "before_spawn", "legacy_buffered", "before_native_write", "write_failed"]
)
async def test_hard_restart_recovers_binding_with_or_without_native_identity(tmp_path, monkeypatch, boundary):
    from agent_bridge.registry import Registry

    cid = str(uuid.uuid4())
    event = {"event": "init", "init": {"conversationId": cid}}
    events = [] if boundary == "legacy_buffered" else [event]
    code, observation, home, raw, _trace = drive_agy_restart(tmp_path, SLOT_B, boundary, events, cid, str(uuid.uuid4()))
    assert code == (0 if boundary == "write_failed" else 73)
    assert (
        observation["spawns"]
        == observation["prompts"]
        == int(boundary in {"legacy_buffered", "before_native_write", "write_failed"})
    )
    [original] = raw["sessions"]
    assert original["native_session_id"] is None
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr("agent_bridge.registry.install_host_env", lambda *_: None)
    config = load_config(home)
    registry = Registry(home, config, runtime_context="coordinator")
    await registry.start()
    try:
        assert await registry.flush_state()
        now = datetime.now(UTC)
        slot_cfg = config.get("antigravity").agy_slots
        recent_slot_time = next(
            now - timedelta(days=n)
            for n in range(3)
            if _find_roles_for_now(slot_cfg, now - timedelta(days=n))["releasable"] == SLOT_B
        )
        assert not _release_rows(home, SLOT_B, recent_slot_time)
        later = next(
            now + timedelta(days=n)
            for n in range(2, 5)
            if _find_roles_for_now(slot_cfg, now + timedelta(days=n))["releasable"] == SLOT_B
        )
        [row] = _release_rows(home, SLOT_B, later)
        assert row["session_id"] == original["session_id"] and row["last_task_status"] == "failed"
        assert _release(home, SLOT_B, [row], later)["released_session_ids"] == [row["session_id"]]
        registry.save()
        assert await registry.flush_state()
        assert json.loads(state_path(home).read_bytes())["sessions"][0]["proc_state"] == "dead"
    finally:
        await registry.stop()


async def test_binding_release_rechecks_running_registry_and_survives_stale_writes(enabled_home, monkeypatch):
    from agent_bridge.registry import Registry

    home = enabled_home
    spec = releasable_slot(home)
    cid = str(uuid.uuid4())
    old = _release_binding(home, spec, cid=cid, owner_pid=None)
    atomic_write_json(state_path(home), {"sessions": [old], "tasks": []})
    cfg = load_config(home)
    registry = Registry(home, cfg, runtime_context="coordinator")
    admitted = asyncio.Event()
    finish = asyncio.Event()

    class Gate(AgyAdapter):
        async def run_turn(self, session, task):
            from agent_bridge.models import TurnResult

            admitted.set()
            await finish.wait()
            return TurnResult(text="synthetic", native_session_id=cid)

    monkeypatch.setattr("agent_bridge.registry.build_adapter", lambda agent, *_: Gate(agent, home))
    monkeypatch.setattr("agent_bridge.registry.install_host_env", lambda *_: None)
    await registry.start()
    try:
        assert await registry.flush_state()
        rows = _release_rows(home, spec)
        assert len(rows) == 1
        ticket = await registry.dispatch_task(
            "antigravity", "queued before confirmation", str(home), session_id=old["session_id"], user_requested=True
        )
        await asyncio.wait_for(admitted.wait(), timeout=5)
        with pytest.raises(SlotCleanupConflictError, match="no longer eligible"):
            _release(home, spec, rows)
        finish.set()
        result = await registry.wait_task(ticket["task_id"], timeout_sec=5)
        assert result["status"] == "completed"
        assert await registry.flush_state()
        assert not _release_rows(home, spec)
        after_finish = datetime.now(UTC) + timedelta(days=2)
        now = next(
            after_finish + timedelta(days=n)
            for n in range(3)
            if _find_roles_for_now(cfg.get("antigravity").agy_slots, after_finish + timedelta(days=n))["releasable"]
            == spec
        )
        rows = _release_rows(home, spec, now)
        assert len(rows) == 1
        _release(home, spec, rows, now)
        registry.save()
        assert await registry.flush_state()
        disk = json.loads(state_path(home).read_bytes())
        assert disk["sessions"][0]["proc_state"] == "dead"
        assert disk["sessions"][0]["native_session_id"] == cid
        with pytest.raises(agy_slots.SlotGuardError, match=r"confirmed.*binding release"):
            await registry.dispatch_task(
                "antigravity", "never admitted", str(home), session_id=old["session_id"], user_requested=True
            )
    finally:
        finish.set()
        await registry.stop()
    reopened = Registry(home, cfg, runtime_context="coordinator")
    await reopened.start()
    try:
        assert reopened.sessions[old["session_id"]].proc_state is ProcState.dead
        assert reopened.tasks[ticket["task_id"]].status is TaskStatus.completed
    finally:
        await reopened.stop()


def test_binding_release_invalidates_preview_and_preserves_native_receipts(enabled_home):
    home = enabled_home
    spec = releasable_slot(home)
    row = idle_binding(home, spec, "old")
    atomic_write_json(state_path(home), {"sessions": [row], "tasks": []})
    preview = run_slot(home, spec, preview_one)
    receipts_path = agy_slots.agy_slot_receipts_path(home)
    old_receipts = receipts_path.read_bytes()
    assert preview["outcome"] == "completed" and preview["receipt_saved"]
    _release(home, spec, _release_rows(home, spec))
    [slot] = [row for row in overview(home)["slots"] if row["name"] == spec.name]
    assert slot["preview_expired"] and slot["last_cleanup"]["operation_id"] == preview["operation_id"]
    assert receipts_path.read_bytes() == old_receipts
    with pytest.raises(SlotCleanupConflictError, match="preview"):
        cleanup_agy_slot(
            home,
            spec.name,
            dry_run=False,
            confirm=spec.name,
            preview_operation_id=preview["operation_id"],
            now=FIXED_NOW,
            projects_dir=agy_projects_dir(),
            cleaner_runner=unexpected_runner,
        )
    repeat = run_slot(home, spec, preview_one)
    assert repeat["outcome"] == "completed"
    [slot] = [row for row in overview(home)["slots"] if row["name"] == spec.name]
    assert not slot["preview_expired"]


_BINDING_BROWSER = r"""
const assert = require("node:assert/strict");
const [, , endpoint, url, slot, encodedIds] = process.argv;
const ids = JSON.parse(encodedIds);
const ws = new WebSocket(endpoint);
const requests = new Map();
let sequence = 0;
const errors = [];

function cdp(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++sequence;
    requests.set(id, { resolve, reject });
    ws.send(JSON.stringify({ id, method, params }));
  });
}

ws.addEventListener("message", ({ data }) => {
  const response = JSON.parse(data);
  if (response.method === "Runtime.exceptionThrown") errors.push(response.params.exceptionDetails.text);
  const waiting = requests.get(response.id);
  if (!waiting) return;
  requests.delete(response.id);
  if (response.error) waiting.reject(Error(response.error.message));
  else waiting.resolve(response.result);
});

async function evaluate(pageFn, ...args) {
  const response = await cdp("Runtime.evaluate", {
    expression: "(" + pageFn.toString() + ")(..." + JSON.stringify(args) + ")",
    returnByValue: true,
  });
  if (response.exceptionDetails) throw Error(JSON.stringify(response.exceptionDetails));
  return response.result.value;
}

async function waitFor(pageFn, ...args) {
  for (let retries = 0; retries < 200; retries++) {
    const result = await evaluate(pageFn, ...args);
    if (result) return result;
    await new Promise((resolve) => setTimeout(resolve, 30));
  }
  throw Error("Timed out: " + pageFn + " " + JSON.stringify(args));
}

async function main() {
  await new Promise((resolve, reject) => {
    ws.addEventListener("open", resolve);
    ws.addEventListener("error", reject);
  });
  await cdp("Page.enable");
  await cdp("Runtime.enable");
  await cdp("Emulation.setDeviceMetricsOverride", { width: 375, height: 860, deviceScaleFactor: 1, mobile: false });
  await cdp("Page.navigate", { url });
  await waitFor(() => document.documentElement.getAttribute("data-i18n-ready") === "1");
  assert.equal(await evaluate(() => document.querySelector('.tab[data-tab="storage"]').click()), undefined);
  await waitFor(() => document.querySelector(".agy-slot-card"));
  await evaluate((slot) => [...document.querySelectorAll(".agy-slot-card")]
    .find((card) => card.querySelector(".agy-slot-name").textContent === slot).click(), slot);

  async function release(locale, heading, selection) {
    await evaluate((locale) => document.querySelector('#lang-switch [data-locale="' + locale + '"]').click(), locale);
    const info = await waitFor((lang, heading, selection) => {
      const panel = document.querySelector("[data-agy-binding-release]");
      if (document.documentElement.lang !== lang || !panel?.textContent.includes(heading)) return null;
      const boxes = [...panel.querySelectorAll("input[type=checkbox]")];
      if (!selection.every(id => boxes.some(box => box.dataset.agyBindingId === id))) return null;
      const button = panel.querySelector("button[type=submit]");
      return {
        selected: boxes.filter(e => e.checked).length,
        disabled: button.disabled,
        rootOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
        panelOverflow: panel.scrollWidth - panel.clientWidth,
        overflow: [...document.querySelectorAll("body *")].filter(e => e.getBoundingClientRect().right > innerWidth + 1).slice(0, 20).map(e => [e.tagName, e.id, e.className, e.closest("section,[id]")?.id, e.textContent.slice(0, 40), Math.round(e.getBoundingClientRect().right)]),
      };
    }, locale, heading, selection);
    assert.ok(info.rootOverflow <= 1 && info.panelOverflow <= 1, JSON.stringify(info));
    assert.equal(info.selected, 0);
    assert.equal(info.disabled, true);
    const released = await evaluate((slot, selection) => {
      const panel = document.querySelector("[data-agy-binding-release]");
      const button = panel.querySelector("button[type=submit]");
      const confirm = panel.querySelector("#agy-binding-confirm");
      for (const id of selection) panel.querySelector('[data-agy-binding-id="' + id + '"]').click();
      if (!button.disabled) throw Error("Confirmation was optional");
      confirm.value = slot;
      confirm.dispatchEvent(new Event("input", { bubbles: true }));
      if (button.disabled) throw Error("Valid explicit selection could not be confirmed");
      button.click();
      return true;
    }, slot, selection);
    assert.equal(released, true);
    await waitFor((selection) => {
      const panel = document.querySelector("[data-agy-binding-release]");
      const remaining = [...(panel?.querySelectorAll("[data-agy-binding-id]") || [])].map(e => e.dataset.agyBindingId);
      return remaining.length > 0 && selection.every(id => !remaining.includes(id));
    }, selection);
    return info;
  }

  const reports = [
    await release("zh-CN", "关闭 Bridge 续聊入口", ids.slice(0, 1)),
    await release("en", "Release Bridge continuations", ids.slice(1, 3)),
  ];
  assert.deepEqual(errors, []);
  console.log(JSON.stringify(reports));
}

main().catch(error => { console.error(error); process.exitCode = 1; }).finally(() => ws.close());
"""


def test_binding_release_real_browser_narrow_bilingual(enabled_home, chromium_layout):
    home = enabled_home
    spec = releasable_slot(home)
    records = [_release_binding(home, spec, cid=str(uuid.uuid4()) if i % 2 else None) for i in range(4)]
    closed_at = (FIXED_NOW - timedelta(days=4)).isoformat()
    tasks = [
        _release_task(records[1], status="completed", finished_at=closed_at),
        _release_task(records[2], status="cancelled", finished_at=closed_at),
    ]
    atomic_write_json(state_path(home), {"sessions": records, "tasks": tasks})
    node, endpoint = chromium_layout
    script = home / "binding-browser.cjs"
    script.write_text(_BINDING_BROWSER, encoding="utf-8")
    with _release_dashboard(home, FIXED_NOW) as server:
        result = subprocess.run(
            [node, str(script), endpoint, server.url, spec.name, json.dumps([row["session_id"] for row in records])],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=40,
        )
        assert result.returncode == 0, result.stderr
        assert len(json.loads(result.stdout)) == 2
    after = json.loads(state_path(home).read_bytes())
    assert [row["proc_state"] for row in after["sessions"]] == ["dead", "dead", "dead", "idle_unloaded"]
    assert after["tasks"] == tasks


@pytest.mark.parametrize("interface", ["http", "cli"])
async def test_binding_release_keeps_selected_history_through_restart_and_normal_pruning(
    enabled_home, monkeypatch, capsys, interface
):
    from agent_bridge import registry as registry_module
    from agent_bridge.cli import main
    from agent_bridge.paths import receipt_path, result_path, transcript_path
    from agent_bridge.registry import Registry

    home = enabled_home
    now = datetime.now(UTC)
    cfg = load_config(home).get("antigravity").agy_slots
    spec = _find_roles_for_now(cfg, now)["releasable"]
    monkeypatch.setenv("AGENT_BRIDGE_HOME", str(home))
    monkeypatch.delenv("AGENT_BRIDGE_PARENT_CONTEXT", raising=False)
    monkeypatch.setenv("AGENT_BRIDGE_ENABLE_FAKE", "1")
    monkeypatch.setattr(registry_module, "install_host_env", lambda *_: None)
    aged = (now - timedelta(days=31)).isoformat()
    chosen = [
        _release_binding(home, spec, owner_pid=None, last_active_at=aged),
        _release_binding(
            home, spec, owner_pid=None, cid=str(uuid.uuid4()), last_active_at=(now - timedelta(days=2)).isoformat()
        ),
    ]
    unselected = _release_binding(home, spec, owner_pid=None, last_active_at=aged)
    ordinary = [
        Session(
            session_id=f"sess_{uuid.uuid4().hex}",
            agent="fake",
            cwd=str(home),
            last_active_at=(now - timedelta(minutes=10 + n)).isoformat(),
        ).model_dump(mode="json")
        for n in range(3)
    ]
    # Native cleanup retains its existing age policy.
    native_closed = _release_binding(
        home,
        spec,
        owner_pid=None,
        cid=str(uuid.uuid4()),
        last_active_at=aged,
        proc_state="dead",
        agy_cleanup_id=str(uuid.uuid4()),
    )
    # More than the per-session task cap, and more released tasks than the total cap.
    selected_tasks = [
        _release_task(
            session,
            status="completed",
            created_at=(now - timedelta(days=i + 2)).isoformat(),
            finished_at=(now - timedelta(days=i + 2)).isoformat(),
        )
        for session in chosen
        for i in range(4)
    ]
    unselected_task = _release_task(unselected, status="completed", created_at=now.isoformat())
    ordinary_tasks = [
        _release_task(ordinary[0], status="completed", created_at=(now - timedelta(hours=i + 1)).isoformat())
        for i in range(3)
    ]
    native_task = _release_task(native_closed, status="completed", created_at=aged)
    requests = [
        {"request_id": str(uuid.uuid4()), "task_id": t["task_id"], "fingerprint": f"synthetic-{i}"}
        for i, t in enumerate([*selected_tasks, *ordinary_tasks, unselected_task, native_task])
    ]
    rows = [*chosen, unselected, *ordinary, native_closed]
    tasks = [*selected_tasks, *ordinary_tasks, unselected_task, native_task]
    original_state = {"sessions": rows, "tasks": tasks, "requests": requests}
    atomic_write_json(state_path(home), original_state)
    artifacts = {}
    for row in [*chosen, unselected, native_closed]:
        path = transcript_path(row["session_id"], home)
        artifacts[path] = b'{"type":"message_chunk","data":{"text":"synthetic historic turn"}}\n'
    for task in tasks:
        artifacts[result_path(task["task_id"], home)] = b"synthetic historic result"
        artifacts[receipt_path(task["task_id"], home)] = b'{"status":"completed","fixture":true}'
    for path, content in artifacts.items():
        path.write_bytes(content)

    ids = {row["session_id"] for row in chosen}
    protected_tasks = {t["task_id"] for t in selected_tasks}
    expected_links = {r["request_id"]: r["task_id"] for r in requests if r["task_id"] in protected_tasks}

    old = None
    if interface == "cli":
        # Hold a live Registry with the preceding in-memory snapshots.
        old = Registry(home, load_config(home), runtime_context="coordinator")
        await old.start()
    try:
        if interface == "http":
            with _release_dashboard(home, now) as server:
                code, overview = _release_http(server, "GET")
                assert code == 200
                [slot] = [item for item in overview["slots"] if item["name"] == spec.name]
                candidates = [item for item in slot["binding_release"]["candidates"] if item["session_id"] in ids]
                payload = {
                    "slot": spec.name,
                    "project_id": spec.project_id,
                    "confirm": spec.name,
                    "bindings": _selected(candidates[:1]),
                }
                path = "/api/agy/slots/bindings/release"
                code, released = _release_http(server, "POST", path, payload)
                assert code == 200 and released["released_session_ids"] == [candidates[0]["session_id"]]
                before = state_path(home).read_bytes()
                assert _release_http(server, "POST", path, payload)[0] == 409
                assert state_path(home).read_bytes() == before
                payload["bindings"] = _selected(candidates[1:])
                code, second_release = _release_http(server, "POST", path, payload)
                assert code == 200 and second_release["released_session_ids"] == [candidates[1]["session_id"]]
                assert released["operation_id"] != second_release["operation_id"]
        else:
            main(["agy-slots", "list-bindings", spec.name])
            choices = json.loads(capsys.readouterr().out)["candidates"]
            args = ["agy-slots", "release-bindings", spec.name, "--project-id", spec.project_id, "--confirm", spec.name]
            for row in choices:
                if row["session_id"] in ids:
                    args.extend(["--binding", f"{row['session_id']}={row['snapshot']}"])
            main(args)
            assert set(json.loads(capsys.readouterr().out)["released_session_ids"]) == ids
            before = state_path(home).read_bytes()
            with pytest.raises(SystemExit) as repeated:
                main(args)
            assert repeated.value.code == 1 and state_path(home).read_bytes() == before
            capsys.readouterr()

        assert all(
            artifacts[p] == p.read_bytes()
            for p in artifacts
            if p.name
            not in {
                f"{native_closed['session_id']}.jsonl",
                f"{native_task['task_id']}.txt",
                f"{native_task['task_id']}.json",
            }
        )
        monkeypatch.setattr(registry_module, "SESSION_KEEP_INACTIVE", 2)
        monkeypatch.setattr(registry_module, "TASK_KEEP_PER_SESSION", 2)
        monkeypatch.setattr(registry_module, "TASK_KEEP_TOTAL", 3)
        monkeypatch.setattr(registry_module, "REQUEST_KEEP_MAX", 2)
        if old is not None:
            assert all(old.sessions[sid].proc_state is ProcState.idle_unloaded for sid in ids)
            old.tasks[selected_tasks[0]["task_id"]].result_text = "stale Registry snapshot"
            old._requests.pop(next(iter(expected_links)))
            old.save()
            assert await old.flush_state()
            saved = json.loads(state_path(home).read_bytes())
            assert {
                task["task_id"]: task["result_text"] for task in saved["tasks"] if task["task_id"] in protected_tasks
            } == {task["task_id"]: task["result_text"] for task in selected_tasks}
            assert all(
                any(link["request_id"] == rid and link["task_id"] == tid for link in saved["requests"])
                for rid, tid in expected_links.items()
            )
            # Prune via the real dispatch entry while its Session copies still
            # carry the pre-release proc_state and closure ID.
            first = await old.dispatch_task("fake", "synthetic unrelated turn", str(home), user_requested=True)
            assert (await old.wait_task(first["task_id"], timeout_sec=5))["status"] == "completed"
    finally:
        if old is not None:
            await old.stop()

    fresh = Registry(home, load_config(home), runtime_context="coordinator")
    await fresh.start()
    try:
        ticket = await fresh.dispatch_task(
            "fake", "another synthetic unrelated turn", str(home), user_requested=True, request_id=str(uuid.uuid4())
        )
        assert (await fresh.wait_task(ticket["task_id"], timeout_sec=5))["status"] == "completed"
    finally:
        await fresh.stop()

    reopened = Registry(home, load_config(home), runtime_context="coordinator")
    await reopened.start()
    try:
        listed = {r["session_id"]: r for r in reopened.list_sessions()}
        for row in chosen:
            sid = row["session_id"]
            assert listed[sid]["proc_state"] == "dead"
            assert listed[sid]["last_active_at"] == row["last_active_at"]
            assert reopened.get_transcript(sid)["events"][0]["data"]["text"] == "synthetic historic turn"
            with pytest.raises(agy_slots.SlotGuardError, match=r"confirmed.*binding release"):
                await reopened.dispatch_task("antigravity", "refused", str(home), session_id=sid, user_requested=True)
        for task in selected_tasks:
            tid = task["task_id"]
            result = await reopened.get_result(tid)
            assert result["result_source"] == "artifact" and result["result_text"] == "synthetic historic result"
            receipt = receipt_path(tid, home)
            assert receipt.read_bytes() == artifacts[receipt]
        persisted = json.loads(state_path(home).read_bytes())
        links = {r["request_id"]: r["task_id"] for r in persisted["requests"]}
        assert all(links.get(rid) == tid for rid, tid in expected_links.items())
        assert len(set(links) - set(expected_links)) <= 2
        assert len(set(reopened.tasks) - protected_tasks) <= 3
        assert ordinary[2]["session_id"] not in listed and native_closed["session_id"] not in listed
        assert not receipt_path(native_task["task_id"], home).exists()
        assert not result_path(ordinary_tasks[-1]["task_id"], home).exists()
        assert listed[unselected["session_id"]]["proc_state"] == "idle_unloaded"
        assert (await reopened.get_result(unselected_task["task_id"]))["result_text"] == "synthetic historic result"
        assert (
            transcript_path(unselected["session_id"], home).read_bytes()
            == artifacts[transcript_path(unselected["session_id"], home)]
        )
    finally:
        await reopened.stop()


def test_binding_release_projects_follow_rename_but_never_a_reassigned_name(enabled_home, capsys, monkeypatch):
    from agent_bridge.cli import main

    home = enabled_home
    now = datetime.now(UTC)
    cfg = load_config(home).get("antigravity").agy_slots
    original = _find_roles_for_now(cfg, now)["releasable"]
    renamed = AgySlotSpec(name=original.name + "Renamed", project_id=original.project_id)
    reassigned = AgySlotSpec(name=renamed.name, project_id=str(uuid.uuid4()))
    old_rows = [
        _release_binding(home, original),
        _release_binding(home, renamed, cid=str(uuid.uuid4())),
    ]
    different = _release_binding(home, reassigned)
    atomic_write_json(state_path(home), {"sessions": [*old_rows, different], "tasks": []})
    monkeypatch.setenv("AGENT_BRIDGE_HOME", str(home))
    monkeypatch.delenv("AGENT_BRIDGE_PARENT_CONTEXT", raising=False)
    route = "/api/agy/slots/bindings/release"

    def fetch(server, slot):
        code, body = _release_http(server, "GET")
        assert code == 200
        [row] = [row for row in body["slots"] if row["name"] == slot.name]
        return row["binding_release"]["candidates"]

    def confirm(server, slot, choices):
        return _release_http(
            server,
            "POST",
            route,
            {
                "slot": slot.name,
                "project_id": slot.project_id,
                "confirm": slot.name,
                "bindings": _selected(choices),
            },
        )

    def cli_choices(slot):
        main(["agy-slots", "list-bindings", slot.name])
        result = json.loads(capsys.readouterr().out)
        assert result["project_id"] == slot.project_id
        return result["candidates"]

    config_file = home / "agents.toml"
    with _release_dashboard(home, now) as server:
        before = fetch(server, original)
        expected = {row["session_id"] for row in old_rows}
        assert {item["session_id"] for item in before} == expected and cli_choices(original) == before
        text = config_file.read_text(encoding="utf-8").replace(f'"{original.name}"', f'"{renamed.name}"')
        config_file.write_text(text, encoding="utf-8")
        # Keep one valid synthetic project registration with the original UUID.
        assert agy_slots.inspect_slot_project_file(original.project_id, agy_projects_dir()) == (True, True, None)
        after = fetch(server, renamed)
        assert {item["session_id"] for item in after} == expected and cli_choices(renamed) == after
        assert confirm(server, original, before)[0] == 400
        assert confirm(server, renamed, before)[0] == 409
        config_file.write_text(text.replace(original.project_id, reassigned.project_id), encoding="utf-8")
        (agy_projects_dir() / f"{reassigned.project_id}.json").write_text(
            json.dumps({"id": reassigned.project_id, "projectResources": {}}), encoding="utf-8"
        )
        moved = fetch(server, reassigned)
        assert [item["session_id"] for item in moved] == [different["session_id"]]
        assert cli_choices(reassigned) == moved
        assert confirm(server, renamed, after)[0] == 400
        assert confirm(server, reassigned, after)[0] == 409
        assert confirm(server, reassigned, moved)[0] == 200
    state = json.loads(state_path(home).read_bytes())
    assert state["sessions"][:2] == old_rows
    assert state["sessions"][-1]["agy_project_id"] == reassigned.project_id
    assert state["sessions"][-1]["proc_state"] == "dead"
