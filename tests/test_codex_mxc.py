from __future__ import annotations

import json
import sys

import pytest

from agent_bridge import server
from agent_bridge.adapters import codex as adapter
from agent_bridge.adapters.codex import CodexAdapter
from agent_bridge.codex_exec import build_codex_exec_argv
from agent_bridge.config import AgentConfig
from agent_bridge.models import Session, Task
from agent_bridge.registry import Registry


@pytest.mark.parametrize("tool", ["dispatch_task", "dispatch_ticket"])
@pytest.mark.parametrize(
    "entry",
    [
        {"metadata": {"readonly": "false"}},
        {"metadata": {"readonly": False}},
        {"metadata": {"ReadOnly": "true"}},
        {"metadata": {"READONLY": "false"}},
        {"metadata": {"x": True}},
        {"metadata": {"bad": 1}},
        {"metadata": {"x": ["a"]}},
        {"readonly": "false"},
        {"readonly": 1},
    ],
)
async def test_dispatch_receives_only_boolean_and_string_map(bridge_home, tmp_path, tool, entry, monkeypatch):
    reg = Registry.create(bridge_home)
    monkeypatch.setattr(server, "_registry", lambda _: reg)
    args = dict(agent="codex", message="not executed", cwd=str(tmp_path), user_requested=True, **entry)
    with pytest.raises(ValueError):
        await getattr(reg, tool)(**args)
    try:
        reply = await server.mcp.call_tool(tool, args)
    except Exception as exc:
        assert "validation" in str(exc).lower() or "invalid" in str(exc).lower()
    else:
        assert reply.is_error or json.loads(reply.content[0].text)["ok"] is False
    assert not reg.tasks


async def test_legacy_metadata_is_readable_and_does_not_authorize(bridge_home, tmp_path, monkeypatch):
    archived = Task.model_validate(
        {
            "task_id": "legacy",
            "session_id": "s",
            "agent": "codex",
            "message": "old",
            "cwd": str(tmp_path),
            "metadata": {"readonly": "true"},
        }
    )
    assert json.loads(archived.model_dump_json())["metadata"] == {"readonly": "true"} and not archived.readonly
    reg = Registry.create(bridge_home)
    worker = reg.config.get("codex")
    assert "codex_mxc_trial" not in worker.model_dump()
    monkeypatch.setattr(CodexAdapter, "_base_cmd", lambda *_: ["codex"])
    monkeypatch.setattr(adapter, "exec_supports", lambda *_: True)
    session = Session(session_id="s", agent="codex", cwd=str(tmp_path))
    # no business marker influences the selected policy
    cmd = CodexAdapter(worker, bridge_home)._build_cmd(session, archived)
    assert "--approve-for-me" in cmd and "--sandbox" not in cmd


@pytest.mark.skipif(sys.platform != "win32", reason="Windows managed launch")
@pytest.mark.parametrize("resume", [None, "11680008-192b-4aa6-b3f8-63acbd35ff43"])
def test_managed_workspace_flags_never_expand(bridge_home, tmp_path, resume):
    gw = tmp_path / "projected.toml"
    gw.write_text('openai_base_url="http://127.0.0.1:10000/v1"', encoding="utf8")
    settings = AgentConfig(
        name="codex",
        protocol="codex",
        command=[str(tmp_path / "codex.exe")],
        codex_gateway_path=gw,
        codex_gateway_passthrough=True,
    )
    session = Session(session_id="turn", agent="codex", cwd=str(tmp_path), native_session_id=resume)
    entry = Task(task_id="task_012345679a", session_id="turn", agent="codex", cwd=str(tmp_path), message="synthetic")
    worker = CodexAdapter(settings, bridge_home, mxc_write=True)
    argv = worker._build_cmd(session, entry, {})
    assert argv.count("--web-search") == 1 and argv[argv.index("--web-search") + 1] == "disabled"
    assert not set(argv).intersection(
        {"--yolo", "--approve-for-me", "--add-dir", "--dangerously-bypass-approvals-and-sandbox"}
    )
    for value in (
        'windows.sandbox="mxc"',
        'sandbox_mode="workspace-write"',
        'approval_policy="never"',
        "sandbox_workspace_write.writable_roots=[]",
        "sandbox_workspace_write.network_access=false",
        "sandbox_workspace_write.exclude_tmpdir_env_var=true",
        "sandbox_workspace_write.exclude_slash_tmp=true",
        "features.multi_agent_v2=false",
    ):
        assert argv.count(value) == 1 and argv[argv.index(value) - 1] == "-c"
    assert argv[argv.index("--sandbox") + 1] == "workspace-write"
    if resume:
        assert argv[-3:] == ["resume", resume, "-"] and "--no-subagents" not in argv and "agents.enabled=false" in argv
    else:
        assert "--no-subagents" in argv
    for field, bad in [
        ("env", {"EXTRA": "x"}),
        ("config_overrides", ["agents.enabled=true"]),
        ("session_meta", {"yolo": True}),
        ("fallback_commands", [["another.exe"]]),
        ("codex_gateway_passthrough", False),
        ("command", [str(tmp_path / "codex.exe"), "--other"]),
    ]:
        before = getattr(settings, field)
        setattr(settings, field, bad)
        with pytest.raises(ValueError):
            worker._build_cmd(session, entry, {})
        setattr(settings, field, before)
    entry.readonly = True
    with pytest.raises(ValueError):
        worker._build_cmd(session, entry, {})


@pytest.mark.parametrize(
    "change",
    [
        dict(command=["abc", "--approve-for-me"]),
        dict(yolo=True),
        dict(readonly=True),
        dict(no_subagents=False),
        dict(resume_id="--last"),
        dict(config_overrides=['sandbox_mode="unrestricted"']),
        dict(config_overrides=['openai_base_url="https://fake.invalid"', 'openai_base_url="https://second.invalid"']),
        dict(config_overrides=['model_providers.hidden.base_url="https://fixture.invalid"']),
        dict(config_overrides=[]),
        dict(config_overrides=['web_search="live"']),
        dict(model="--add-dir"),
    ],
)
def test_workspace_mxc_rejects_launcher_overrides(tmp_path, change):
    args = dict(
        command=["worker"],
        cwd=str(tmp_path),
        model="codex",
        effort="high",
        mxc_write=True,
        no_subagents=True,
        config_overrides=['openai_base_url="https://synthetic.invalid"'],
    )
    with pytest.raises(ValueError):
        build_codex_exec_argv(**(args | change))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows managed launch")
@pytest.mark.parametrize("readonly", [True, False])
def test_ordinary_launch_stays_ordinary(bridge_home, tmp_path, readonly, monkeypatch):
    cfg = AgentConfig.model_validate(
        dict(name="codex", protocol="codex", command=["local-fixture"], codex_mxc_trial=True, mxc_write=True)
    )
    assert not hasattr(cfg, "codex_mxc_trial") and not hasattr(cfg, "mxc_write")
    monkeypatch.setattr(adapter, "exec_supports", lambda *_: True)
    monkeypatch.setattr(CodexAdapter, "_base_cmd", lambda *_: ["offline"])
    ticket = Task(
        task_id="task_0123456789",
        session_id="sid",
        agent="codex",
        cwd=str(tmp_path),
        metadata={"write_mode": "repo_write", "mxc_write": "true"},
        message="write",
        readonly=readonly,
    )
    session = Session(session_id="sid", agent="codex", cwd=ticket.cwd)
    cmd = CodexAdapter(cfg, bridge_home)._build_cmd(session, ticket, {})
    assert "workspace-write" not in cmd
    assert ("read-only" in cmd) is readonly and ("--approve-for-me" in cmd) is not readonly
