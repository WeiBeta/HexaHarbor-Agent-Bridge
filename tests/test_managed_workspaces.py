import json
import stat
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from agent_bridge import workspace
from agent_bridge.config import load_config, write_coordinator_overlay
from agent_bridge.registry import Registry
from agent_bridge.server import dispatch_task, dispatch_ticket, list_agents

VOLUME = UUID("01234567-89ab-4cde-8123-456789abcdef")
OTHER_VOLUME = UUID("fedcba98-7654-4321-8765-ba9876543210")
POLICY_POINTER = "Read the local dispatch policy before choosing a workspace."


def write_overlay(home, root):
    home.mkdir(exist_ok=True)
    (home / "agents.toml").write_text(
        "[env]\ndiscover_proxy = false\n[quota]\nenabled = false\n"
        '[server]\nenabled_agents = ["fake"]\n'
        f"managed_work_root = {json.dumps(root.as_posix())}\nmanaged_volume_id = {json.dumps(str(VOLUME))}\n"
        f"[coordinator]\ninstructions = {json.dumps(POLICY_POINTER)}\n",
        encoding="utf-8",
    )


def context(registry):
    return SimpleNamespace(request_context=SimpleNamespace(lifespan_context=registry))


@pytest.mark.parametrize(
    "settings",
    (
        'managed_volume_id = "01234567-89ab-4cde-8123-456789abcdef"',
        'managed_work_root = "relative/work"',
        'managed_work_root = "relative/work"\nmanaged_volume_id = "01234567-89ab-4cde-8123-456789abcdef"',
        'managed_volume_id = "not-a-uuid"',
    ),
)
def test_managed_workspace_requires_absolute_root_and_valid_volume(tmp_path, settings):
    (tmp_path / "agents.toml").write_text(f"[server]\n{settings}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"managed_work_root|managed_volume_id"):
        load_config(tmp_path)


async def test_dispatches_existing_workspaces_and_preserves_deduplication(bridge_home, tmp_path, monkeypatch):
    managed = tmp_path / "managed"
    project = managed / "project"
    project.mkdir(parents=True)
    legacy = tmp_path / "legacy"
    legacy.mkdir()

    def unavailable(anchor):
        raise OSError(f"volume unavailable at {anchor}")

    monkeypatch.setattr(workspace, "_windows_volume_id", unavailable)
    original = Registry.create(bridge_home)
    assert "managed_work_root" not in original.coordinator_status()
    await original.start()
    try:
        old = await original.dispatch_ticket(agent="fake", cwd=str(legacy), message="old workspace")
        assert old["status"] == "completed"
    finally:
        await original.stop()

    write_overlay(bridge_home, managed)
    write_coordinator_overlay(bridge_home, instructions=POLICY_POINTER + "\nExisting preference retained.")
    registry = Registry.create(bridge_home)
    await registry.start()
    ctx = context(registry)
    try:
        info = await list_agents(ctx)
        assert info["ok"] is True
        assert Path(info["coordinator"]["managed_work_root"]) == managed
        assert info["coordinator"]["managed_volume_id"] == str(VOLUME)
        assert info["coordinator"]["instructions"] == POLICY_POINTER + "\nExisting preference retained."
        follow = await dispatch_ticket(
            ctx, agent="fake", cwd=str(legacy), message="old follow-up", session_id=old["session_id"]
        )
        assert follow["ok"] and follow["status"] == "completed" and follow["session_id"] == old["session_id"]
        explicit = await dispatch_ticket(ctx, agent="fake", cwd=str(legacy), message="explicit existing workspace")
        assert explicit["ok"] and explicit["session_id"] != old["session_id"]

        monkeypatch.setattr(workspace, "_windows_volume_id", lambda anchor: VOLUME)
        args = dict(agent="fake", cwd=str(project), message="managed workspace", request_id=str(uuid4()))
        first = await dispatch_task(ctx, **args)
        assert first["ok"] is True
        receipt = await dispatch_ticket(ctx, **args)
        assert receipt["ok"] and receipt["reused"] and receipt["status"] == "completed"
        assert receipt["task_id"] == first["task_id"]
        managed_follow = await dispatch_ticket(
            ctx, agent="fake", cwd=str(project), message="managed follow-up", session_id=first["session_id"]
        )
        assert managed_follow["ok"] and managed_follow["session_id"] == first["session_id"]

        monkeypatch.setattr(workspace, "_windows_volume_id", unavailable)
        replay = await dispatch_ticket(ctx, **args)
        assert replay["ok"] and replay["reused"] and replay["task_id"] == first["task_id"]
        different = await dispatch_task(ctx, **(args | {"message": "different request"}))
        assert different["ok"] is False
        assert "already bound to a different dispatch request" in different["error"]
    finally:
        await registry.stop()


@pytest.mark.parametrize("dispatch", (dispatch_task, dispatch_ticket))
async def test_managed_workspace_rejections_have_no_dispatch_side_effects(bridge_home, tmp_path, monkeypatch, dispatch):
    managed = tmp_path / "managed"
    project = managed / "project"
    project.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    write_overlay(bridge_home, managed)
    registry = Registry.create(bridge_home)
    await registry.start()
    ctx = context(registry)
    try:
        before = (bridge_home / "state.json").read_bytes()

        async def reject(cwd, reason):
            result = await dispatch(ctx, agent="fake", cwd=str(cwd), message="rejected", request_id=str(uuid4()))
            assert result["ok"] is False and reason in result["error"]

        monkeypatch.setattr(workspace, "_windows_volume_id", lambda anchor: OTHER_VOLUME)
        await reject(project, "volume mismatch")
        await reject(managed / "missing", "cwd does not exist")
        await reject(managed / ".." / "outside", "must be a direct path")

        def volume_unavailable(anchor):
            raise OSError("volume offline")

        monkeypatch.setattr(workspace, "_windows_volume_id", volume_unavailable)
        await reject(project, "volume cannot be verified")
        original_lstat = Path.lstat

        def reparse_lstat(path):
            info = original_lstat(path)
            if path == managed:
                return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return info

        monkeypatch.setattr(Path, "lstat", reparse_lstat)
        await reject(project, "not a direct directory")
        assert not registry.tasks and not registry.sessions
        assert (bridge_home / "state.json").read_bytes() == before
        assert not list((bridge_home / "receipts").iterdir())
        assert not (managed / "missing").exists()
    finally:
        await registry.stop()
