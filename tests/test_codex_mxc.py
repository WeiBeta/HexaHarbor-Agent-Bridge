from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from agent_bridge import cli, server
from agent_bridge.adapters import codex as adapter
from agent_bridge.adapters.codex import CodexAdapter, MxcWriteRoot
from agent_bridge.codex_exec import build_codex_exec_argv
from agent_bridge.config import AgentConfig, load_config
from agent_bridge.models import Session, Task, TaskStatus, iso
from agent_bridge.paths import WORKER_CONTEXT_ENV, receipt_path, state_path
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


@pytest.fixture
def mxc_host(tmp_path, bridge_home, monkeypatch):
    if sys.platform != "win32":
        pytest.skip("MXC launcher is Windows-only")
    monkeypatch.delenv(WORKER_CONTEXT_ENV, raising=False)
    root = tmp_path / "隔离 workspace"
    codex_home = tmp_path / "codex-home"
    for folder in (bridge_home, codex_home, root):
        folder.mkdir()
    exe = tmp_path / "synthetic.exe"
    exe.write_bytes(b"placeholder only")
    gateway = codex_home / "gateway.toml"
    gateway.write_text('openai_base_url="http://127.0.0.1:8761/v1"', encoding="utf8")
    (bridge_home / "agents.toml").write_text(
        f"[agents.codex]\ncommand = ['{exe}']\ncodex_gateway_path = '{gateway}'\ncodex_gateway_passthrough = true\n"
        "[env]\ndiscover_proxy=false\n",
        encoding="utf8",
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr("agent_bridge.registry.install_host_env", lambda *_: None)
    monkeypatch.setattr(server, "setup_logging", lambda *_: None)
    monkeypatch.setattr(adapter, "exec_supports", lambda *_: True)
    monkeypatch.setattr(CodexAdapter, "_base_cmd", lambda *_: ["synthetic-readonly"])
    monkeypatch.setattr(
        adapter,
        "build_worker_env",
        partial(
            adapter.build_worker_env, base={"CODEX_HOME": str(codex_home)}, fallbacks={}, user_env={}, machine_env={}
        ),
    )
    return root, bridge_home, codex_home


def _offline_completion(thread, returncode=0):
    stream = asyncio.StreamReader()
    stream.feed_data(
        (
            f'{{"type":"thread.started","thread_id":"{thread}"}}\n'
            '{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}\n'
            '{"type":"turn.completed"}\n'
        ).encode()
    )
    stream.feed_eof()
    return SimpleNamespace(pid=0, stdin=None, stdout=stream, stderr=None, returncode=returncode, wait=AsyncMock())


@pytest.mark.parametrize("multiple", [False, True])
def test_stdio_mxc_exact_opt_in_and_resume(mxc_host, monkeypatch, multiple):
    first, home, codex_home = mxc_host
    root = first
    flag = "--codex-mxc-write-root"
    argv = ["agent-bridge", flag, str(first)]
    if multiple:
        root = first.parent / "second slot"
        root.mkdir()
        argv.extend([flag, str(root)])
    calls = []
    thread = "12345678-9abc-7def-8123-010000000000"

    async def spawn(*args, **kwargs):
        calls.append((args, kwargs))
        return _offline_completion(thread)

    async def serve():
        async with server.lifespan(server.mcp) as registry:
            assert registry.home == home
            ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=registry))
            session_id = None
            for index in range(2):
                ticket = await server.dispatch_task(ctx, "codex", "offline", str(root), session_id, user_requested=True)
                assert ticket["ok"], ticket
                session_id = ticket["session_id"]
                result = await registry.wait_task(ticket["task_id"], 10)
                assert result["status"] == "completed", result["error"]
                row = json.loads(receipt_path(ticket["task_id"], home).read_text(encoding="utf8"))
                assert row["requested_permission_mode"] == "workspace_write_mxc"
                assert row["observed_permission_mode"] is None
                assert result["requested_permission_mode"] == row["requested_permission_mode"]
                assert result["observed_permission_mode"] is None
                assert row["native_session_id"] == thread
                args, kwargs = calls[index]
                assert Path(args[0]) == root.parent / "synthetic.exe"
                assert args[args.index("-C") + 1] == str(root)
                assert args.count("--sandbox") == 1
                assert args[args.index("--sandbox") + 1] == "workspace-write" and "--approve-for-me" not in args
                assert 'approval_policy="never"' in args and 'windows.sandbox="mxc"' in args
                assert ("--no-subagents" in args) is (index == 0)
                if index:
                    assert args[-3:] == ("resume", thread, "-") and "agents.enabled=false" in args
                assert kwargs["cwd"] == str(root)
                env = kwargs["env"]
                assert env[WORKER_CONTEXT_ENV] == "worker" and env["CODEX_HOME"] == str(codex_home)
                assert Path(env["AGENT_BRIDGE_HOME"]) == home / "nested"
                assert env["TEMP"] == env["TMP"] == env["TMPDIR"]
                assert Path(env["TEMP"]).parent == root
                assert not Path(env["TEMP"]).exists()
            assert calls[0][1]["env"]["TMP"] != calls[1][1]["env"]["TMP"]
            if multiple:
                assert not list(first.glob(".bridge-tmp-*"))
                with pytest.raises(ValueError, match="MXC"):
                    await registry.dispatch_task("codex", "cross slot", str(first), session_id)
            with pytest.raises(ValueError, match="MXC"):
                await registry.dispatch_task("codex", "wrong mode", str(root), session_id, readonly=True)
            read = await registry.dispatch_task("codex", "read", str(root), readonly=True, user_requested=True)
            await registry.wait_task(read["task_id"], 10)
            assert registry.tasks[read["task_id"]].requested_permission_mode == "read_only"
            assert "mxc_write_origin" not in _session_rows(home)[read["session_id"]]
            assert "workspace-write" not in calls[-1][0]
            with pytest.raises(ValueError, match="MXC"):
                await registry.dispatch_task("codex", "switch", str(root), read["session_id"])
            with pytest.raises(ValueError, match="MXC"):
                await registry.dispatch_task("codex", "wrong root", str(root.parent))
            cfg = registry.config.get("codex")
            cfg.fallback_commands = [["forbidden"]]
            with pytest.raises(ValueError, match="controlled"):
                await registry.dispatch_ticket("codex", "no fallback", str(root))
            cfg.fallback_commands = []
            fake = await registry.dispatch_ticket("fake", "offline", str(root.parent), user_requested=True)
            assert fake["status"] == "completed" and fake["requested_permission_mode"] is None
            assert len(calls) == 3
        async with server.lifespan(server.mcp) as reopened:
            with pytest.raises(ValueError, match="MXC"):
                await reopened.dispatch_task("codex", "old persisted session", str(root), session_id)
            assert len(calls) == 3

    monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(
        server.mcp, "run", lambda transport: asyncio.run(serve()) if transport == "stdio" else pytest.fail()
    )
    monkeypatch.setattr(sys, "argv", argv)
    server.main()
    assert server._mxc_root.get() is None


async def test_no_mxc_from_config_environment_or_ticket(mxc_host, monkeypatch):
    root, home, _ = mxc_host
    monkeypatch.setenv("AGENT_BRIDGE_CODEX_MXC_WRITE_ROOT", str(root))
    with (home / "agents.toml").open("a", encoding="utf8") as stream:
        stream.write(f"[server]\ncodex_mxc_write_root='{root}'\n")
    async with server.lifespan(server.mcp) as reg:
        ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=reg))
        spawn = AsyncMock(side_effect=OSError("synthetic spawn rejection"))
        monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", spawn)
        sent = await server.dispatch_task(
            ctx, "codex", "mxc_write=true", str(root), metadata={"mxc_write": "true"}, user_requested=True
        )
        result = await reg.wait_task(sent["task_id"], 10)
        assert result["status"] == "failed"
        assert "--approve-for-me" in spawn.await_args.args and "workspace-write" not in spawn.await_args.args
        assert reg.tasks[sent["task_id"]].requested_permission_mode is None


async def test_mxc_spawn_rejection_is_not_permission_evidence(mxc_host, monkeypatch):
    root, home, _ = mxc_host
    reg = Registry.create(home, mxc_root=MxcWriteRoot(root))
    await reg.start()
    try:
        spawn = AsyncMock(side_effect=OSError("synthetic spawn rejection"))
        monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", spawn)
        sent = await reg.dispatch_task("codex", "no worker", str(root), user_requested=True)
        result = await reg.wait_task(sent["task_id"], 10)
        assert result["status"] == "failed" and result["error"] == "synthetic spawn rejection"
        assert spawn.await_count == 1 and "workspace-write" in spawn.await_args.args
        item = reg.tasks[sent["task_id"]]
        assert item.requested_permission_mode is item.observed_permission_mode is None
        # Isolate the session from inception, even before any spawn evidence.
        assert _session_rows(home)[sent["session_id"]]["mxc_write_origin"] is True
        assert not list(root.glob(".bridge-tmp-*"))
        with pytest.raises(ValueError, match="established"):
            await reg.dispatch_task("codex", "follow", str(root), sent["session_id"])
        assert spawn.await_count == 1
    finally:
        await reg.stop()


def test_mxc_rejects_incomplete_or_overlapping_pairs(mxc_host, monkeypatch):
    first, home, codex_home = mxc_host
    second = first.parent / "second"
    second.mkdir()
    flag = "--codex-mxc-write-root"
    monkeypatch.setattr(server, "run_mxc_stdio", lambda _: pytest.fail("unexpected launch"))
    for tail in ([flag], [str(second)], ["--other", str(second)], [flag, str(second), flag], [flag, flag]):
        with pytest.raises(SystemExit):
            cli.main([flag, str(first), *tail])
    child = second / "child"
    child.mkdir()
    for left, right in ((second, second), (second, child), (child, second)):
        with pytest.raises(SystemExit):
            cli.main([flag, str(left), flag, str(right)])
    for dedicated in (home, codex_home):
        nested = dedicated / "slot"
        nested.mkdir()
        with pytest.raises(SystemExit):
            cli.main([flag, str(first), flag, str(nested)])


def test_mxc_rejects_same_directory_identity_under_different_names(mxc_host, monkeypatch):
    root, _, _ = mxc_host
    other = root.parent / "alias"
    other.mkdir()
    direct = adapter._direct_directory
    monkeypatch.setattr(adapter, "_direct_directory", lambda path: direct(root if path == other else path))
    with pytest.raises(ValueError, match="separate"):
        MxcWriteRoot(root, other)


async def test_mxc_exact_slots_and_independent_turns(mxc_host, monkeypatch):
    first, home, _ = mxc_host
    second = first.parent / "second"
    unlisted = first.parent / "unlisted"
    child = second / "child"
    for folder in (second, unlisted, child):
        folder.mkdir()
    reg = Registry.create(home, mxc_root=MxcWriteRoot(first, second))
    reg.config.server.managed_work_root = first.parent
    volume = UUID("12345678-9abc-7def-8123-010000000000")
    reg.config.server.managed_volume_id = volume
    monkeypatch.setattr("agent_bridge.workspace._windows_volume_id", lambda _: volume)
    threads = {first: "12345678-9abc-7def-8123-010000000000", second: "22345678-9abc-7def-8123-010000000000"}
    leaves = {}

    async def spawn(*args, **kwargs):
        cwd = Path(kwargs["cwd"])
        assert Path(args[args.index("-C") + 1]) == cwd
        assert "--add-dir" not in args and "sandbox_workspace_write.writable_roots=[]" in args
        leaf = Path(kwargs["env"]["TMP"])
        assert leaf.parent == cwd and leaf.is_dir()
        leaves[cwd] = leaf
        return _offline_completion(threads[cwd])

    monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", spawn)
    await reg.start()
    try:
        for path in (first.parent, child, unlisted):
            with pytest.raises(ValueError, match="MXC"):
                await reg.dispatch_task("codex", "wrong slot", str(path), user_requested=True)
        assert not reg.tasks
        tickets = [
            await reg.dispatch_task("codex", "offline", str(path), user_requested=True) for path in (first, second)
        ]
        for ticket in tickets:
            assert (await reg.wait_task(ticket["task_id"], 10))["status"] == "completed"
        assert set(leaves) == {first, second} and not any(leaf.exists() for leaf in leaves.values())
        for ticket, path in zip(tickets, (second, first), strict=True):
            with pytest.raises(ValueError, match="MXC"):
                await reg.dispatch_task("codex", "cross slot", str(path), ticket["session_id"])
        monkeypatch.setattr("agent_bridge.workspace._windows_volume_id", lambda _: UUID(int=42))
        with pytest.raises(ValueError, match="volume mismatch"):
            await reg.dispatch_task("codex", "wrong volume", str(second), user_requested=True)
        assert len(reg.tasks) == 2
    finally:
        await reg.stop()


@pytest.mark.parametrize("which", ["second", "bridge", "codex"])
def test_mxc_pins_second_slot_and_both_homes(mxc_host, which):
    root, home, codex_home = mxc_host
    other = root.parent / "other"
    other.mkdir()
    scope = MxcWriteRoot(root, other)
    changed = {"second": other, "bridge": home, "codex": codex_home}[which]
    changed.rename(changed.with_name("moved"))
    changed.mkdir()
    with pytest.raises(ValueError, match="identity"):
        scope.verify(other)
    with pytest.raises(ValueError, match="identity"):
        Registry.create(home, mxc_root=scope)


@pytest.mark.parametrize("file", ["exe", "gateway"])
def test_mxc_launcher_must_be_outside_every_slot(mxc_host, file):
    root, home, codex_home = mxc_host
    other = root.parent / "other"
    other.mkdir()
    cfg = load_config(home)
    agent = cfg.get("codex")
    if file == "exe":
        exe = other / "synthetic.exe"
        exe.write_bytes(b"placeholder")
        agent.command = [str(exe)]
    else:
        gateway = other / "gateway.toml"
        gateway.write_bytes((codex_home / "gateway.toml").read_bytes())
        agent.codex_gateway_path = gateway
    with pytest.raises(ValueError, match="outside"):
        Registry.create(home, cfg, mxc_root=MxcWriteRoot(root, other))


def test_mxc_root_must_be_explicit_direct_and_stable(mxc_host, monkeypatch):
    root, home, codex_home = mxc_host
    with pytest.raises(SystemExit):
        cli.main(["--codex-mxc-write-root", str(root), "--codex-mxc-write-root", str(home)])
    with pytest.raises(SystemExit):
        cli.main(["--codex-mxc-write-root"])
    for path in (Path("relative"), Path(root.anchor), root.parent, home, codex_home, root / ".." / root.name):
        with pytest.raises(ValueError):
            MxcWriteRoot(path)
    pinned = MxcWriteRoot(root)
    child = root / "child"
    child.mkdir()
    for path in (root.parent, child, child / "..", home):
        with pytest.raises(ValueError):
            pinned.verify(path)
    root.rename(root.with_name("original"))
    root.mkdir()
    with pytest.raises(ValueError, match="identity"):
        pinned.verify(root)
    monkeypatch.setenv(WORKER_CONTEXT_ENV, "worker")
    with pytest.raises(ValueError, match="coordinator"):
        MxcWriteRoot(root)
    monkeypatch.delenv(WORKER_CONTEXT_ENV)
    for key in ("AGENT_BRIDGE_HOME", "CODEX_HOME"):
        with monkeypatch.context() as patch:
            patch.delenv(key)
            with pytest.raises(ValueError):
                MxcWriteRoot(root)


def test_mxc_no_launcher_or_gateway_fallback(mxc_host):
    root, home, codex_home = mxc_host
    scope = MxcWriteRoot(root)
    cfg = load_config(home)
    agent = cfg.get("codex")
    for field, bad in [
        ("command", ["codex.exe"]),
        ("command", [agent.command[0], "--add-dir", str(root.parent)]),
        ("command", [str(root / "missing.exe")]),
        ("fallback_commands", [["other"]]),
        ("env", {"EXTRA": "x"}),
        ("codex_gateway_passthrough", False),
        ("config_overrides", ["agents.enabled=true"]),
        ("session_meta", {"yolo": True}),
    ]:
        original = getattr(agent, field)
        setattr(agent, field, bad)
        with pytest.raises(ValueError):
            Registry.create(home, cfg, mxc_root=scope)
        setattr(agent, field, original)
    cfg.env.set = {"CODEX_HOME": str(home)}
    with pytest.raises(ValueError, match="trusted"):
        Registry.create(home, cfg, mxc_root=scope)
    cfg.env.set = {}
    for source in ("", 'openai_base_url="https://example.invalid"', 'openai_base_url="http://127.0.0.1@10.0.0.1"'):
        (codex_home / "gateway.toml").write_text(source, encoding="utf8")
        with pytest.raises(ValueError):
            Registry.create(home, cfg, mxc_root=scope)


async def test_mxc_rejects_changed_startup_launcher(mxc_host):
    root, home, codex_home = mxc_host
    reg = Registry.create(home, mxc_root=MxcWriteRoot(root))
    (codex_home / "gateway.toml").write_text('openai_base_url="http://127.0.0.1:9090/v2"', encoding="utf8")
    with pytest.raises(ValueError, match="launcher changed"):
        await reg.dispatch_task("codex", "refuse", str(root))
    assert not reg.sessions and not reg.tasks


async def test_mxc_adapter_rejects_different_listed_slot_for_its_session(mxc_host, monkeypatch):
    root, home, _ = mxc_host
    other = root.parent / "other"
    other.mkdir()
    scope = MxcWriteRoot(root, other)
    worker = CodexAdapter(load_config(home).get("codex"), home, mxc_write=True, mxc_root=scope)
    session = Session(session_id="s", agent="codex", cwd=str(root))
    entry = Task(task_id="task_0123456789", session_id="s", agent="codex", cwd=str(other), message="offline")
    spawn = AsyncMock()
    monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(ValueError, match="MXC"):
        await worker.run_turn(session, entry)
    spawn.assert_not_awaited()
    assert not list(root.iterdir()) and not list(other.iterdir())


async def test_mxc_rechecks_on_actual_spawn(mxc_host, monkeypatch):
    root, home, _ = mxc_host
    first = root.parent / "first"
    first.mkdir()
    reg = Registry.create(home, mxc_root=MxcWriteRoot(first, root))
    await reg.start()
    try:

        async def no_spawn(*args, **kwargs):
            pytest.fail("must not spawn after root changed")

        def replace(*_):
            root.rename(root.with_name("before-spawn"))
            root.mkdir()
            return {}

        monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", no_spawn)
        monkeypatch.setattr("agent_bridge.registry.snapshot_workspace", replace)
        sent = await reg.dispatch_task("codex", "attempt", str(root), user_requested=True)
        result = await reg.wait_task(sent["task_id"], 10)
        assert result["status"] == "failed" and "identity" in result["error"]
        assert reg.tasks[sent["task_id"]].requested_permission_mode is None
        assert not list(root.iterdir())
    finally:
        await reg.stop()


def test_mxc_rejects_reparse_ancestor_and_wrong_home(mxc_host, monkeypatch):
    root, _, _ = mxc_host
    scope = MxcWriteRoot(root)
    other = root.parent / "not-the-bound-home"
    with pytest.raises(ValueError, match="dedicated"):
        Registry.create(other, mxc_root=scope)
    assert not other.exists()
    original = Path.lstat

    def reparse(path):
        info = original(path)
        if path == root.parent:
            return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400)
        return info

    monkeypatch.setattr(Path, "lstat", reparse)
    with pytest.raises(ValueError, match="direct"):
        scope.verify(root)


async def test_mxc_rejects_stale_shared_ordinary_adapter(mxc_host, monkeypatch):
    root, home, _ = mxc_host
    reg = Registry.create(home, mxc_root=MxcWriteRoot(root))
    await reg.start()
    try:
        ordinary = CodexAdapter(reg.config.get("codex"), home)
        monkeypatch.setattr(reg, "_adapter_for", lambda _: ordinary)
        monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", AsyncMock())
        sent = await reg.dispatch_task("codex", "no downgrade", str(root), user_requested=True)
        result = await reg.wait_task(sent["task_id"], 10)
        assert result["status"] == "failed" and "controlled" in result["error"]
        adapter.asyncio.create_subprocess_exec.assert_not_awaited()
        assert reg.tasks[sent["task_id"]].requested_permission_mode is None
    finally:
        await reg.stop()


@pytest.mark.parametrize("denied", ["TEMP", "CODEX_HOME", "CODEX_SQLITE_HOME"])
async def test_private_worker_paths_respect_final_environment_deny(mxc_host, monkeypatch, denied):
    root, home, _ = mxc_host
    reg = Registry.create(home, mxc_root=MxcWriteRoot(root))
    reg.config.env.deny = [denied]
    await reg.start()
    try:
        spawn = AsyncMock()
        monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", spawn)
        entry = await reg.dispatch_ticket("codex", "cannot pass private paths", str(root), user_requested=True)
        assert entry["status"] == "failed" and "MXC" in entry["error"]
        assert entry["requested_permission_mode"] is entry["observed_permission_mode"] is None
        spawn.assert_not_awaited()
        assert not list(root.glob(".bridge-tmp-*"))
    finally:
        await reg.stop()


async def test_mxc_history_only_vetoes_cross_mode_resume(mxc_host, monkeypatch):
    root, home, _ = mxc_host
    sibling = root.parent / "sibling"
    sibling.mkdir()
    thread = "12345678-9abc-7def-8123-010000000000"
    handled = []

    async def spawn(*args, **kwargs):
        handled.append(args)
        return _offline_completion(thread)

    monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", spawn)
    request = dict(
        agent="codex",
        message="fixed request",
        cwd=str(root),
        user_requested=True,
        request_id="30345678-9abc-7def-8123-010000000000",
    )
    scoped = Registry.create(home, mxc_root=MxcWriteRoot(sibling, root))
    await scoped.start()
    try:
        start = await scoped.dispatch_task("codex", "seed", str(root), user_requested=True)
        assert (await scoped.wait_task(start["task_id"], 10))["status"] == "completed"
        request["session_id"] = start["session_id"]
        first = await scoped.dispatch_task(**request)
        assert (await scoped.wait_task(first["task_id"], 10))["status"] == "completed"
        assert "workspace-write" in handled[0] and handled[1][-3:] == ("resume", thread, "-")
    finally:
        await scoped.stop()

    async with server.lifespan(server.mcp) as ordinary:
        sid = first["session_id"]
        assert ordinary.sessions[sid].native_session_id == thread
        assert (await ordinary.get_result(first["task_id"]))["requested_permission_mode"] == "workspace_write_mxc"
        resumed = await ordinary.dispatch_task(**request)
        assert resumed["reused"] and resumed["task_id"] == first["task_id"]
        for readonly in (True, False):
            with pytest.raises(ValueError, match="MXC"):
                await ordinary.dispatch_task("codex", "do not resume", str(root), sid, readonly=readonly)
        assert len(handled) == 2
        assert (await ordinary.ack_task(first["task_id"], end_session=True))["session_ended"]
        clean = await ordinary.dispatch_ticket(
            "codex",
            "new ordinary",
            str(root),
            metadata={"requested_permission_mode": "workspace_write_mxc"},
            user_requested=True,
        )
        assert clean["status"] == "completed" and "--approve-for-me" in handled[-1]

    async with server.lifespan(server.mcp) as again:
        with pytest.raises(ValueError, match="MXC"):
            await again.dispatch_task("codex", "cannot reopen", str(root), sid)
        prior = await again.dispatch_ticket(
            "codex", "ordinary follow-up", str(root), session_id=clean["session_id"], user_requested=True
        )
        assert prior["status"] == "completed" and "--approve-for-me" in handled[-1]
        assert len(handled) == 4
    controlled = Registry.create(home, mxc_root=MxcWriteRoot(root))
    await controlled.start()
    try:
        with pytest.raises(ValueError, match="MXC"):
            await controlled.dispatch_task("codex", "old ordinary", str(root), clean["session_id"])
        assert len(handled) == 4
    finally:
        await controlled.stop()


def _session_rows(home):
    snapshot = json.loads(state_path(home).read_text(encoding="utf8"))
    return {row["session_id"]: row for row in snapshot["sessions"]}


async def test_mxc_veto_survives_real_default_task_rotation(mxc_host, monkeypatch):
    root, home, _ = mxc_host
    thread = "12345678-9abc-7def-8123-010000000000"

    async def offline(*args, **kwargs):
        # The session record has to precede the first successful spawn.
        assert [row.get("mxc_write_origin") for row in _session_rows(home).values()] == [True]
        return _offline_completion(thread)

    spawn = AsyncMock(side_effect=offline)
    monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", spawn)
    selected = Registry.create(home, mxc_root=MxcWriteRoot(root))
    await selected.start()
    try:
        original = await selected.dispatch_task("codex", "seed MXC", str(root), user_requested=True)
        tid, sid = original["task_id"], original["session_id"]
        result = await selected.wait_task(tid, 10)
        assert result["status"] == "completed" and result["requested_permission_mode"] == "workspace_write_mxc"
        assert (await selected.ack_task(tid))["ok"]
    finally:
        await selected.stop()

    async with server.lifespan(server.mcp) as ordinary:
        with pytest.raises(ValueError, match="MXC"):
            await ordinary.dispatch_task("codex", "before rotation", str(root), sid)
        # 10 unrelated sessions x 20 later terminal turns. Leave the
        # default per-session and global caps intact; startup prunes organically.
        base = datetime.now(UTC)
        for index in range(10):
            other = f"sess_offline{index:03d}"
            ordinary.sessions[other] = Session(session_id=other, agent="codex", cwd=str(root))
            for number in range(20):
                order = 20 * index + number + 1
                key = f"task_offline{order:04d}"
                ordinary.tasks[key] = Task(
                    task_id=key,
                    session_id=other,
                    agent="codex",
                    message="synthetic history",
                    cwd=str(root),
                    status=TaskStatus.completed,
                    acked=True,
                    created_at=iso(base + timedelta(seconds=order)),
                )
        ordinary.save()
        assert await ordinary.flush_state()
        assert len(ordinary.tasks) == 201

    async with server.lifespan(server.mcp) as reopened:
        assert len(reopened.tasks) == 200 and tid not in reopened.tasks
        assert not any(t.session_id == sid for t in reopened.tasks.values())
        assert reopened.sessions[sid].native_session_id == thread
        for readonly in (False, True):
            with pytest.raises(ValueError, match="MXC"):
                await reopened.dispatch_task("codex", "after rotation", str(root), sid, readonly=readonly)
        assert spawn.await_count == 1
        rows = _session_rows(home)
        assert len(rows) == 11 and rows[sid]["mxc_write_origin"] is True
        assert sum("mxc_write_origin" in row for row in rows.values()) == 1

    async with server.lifespan(server.mcp) as final:
        with pytest.raises(ValueError, match="MXC"):
            await final.dispatch_ticket("codex", "still denied", str(root), session_id=sid)
        assert spawn.await_count == 1

    controlled = Registry.create(home, mxc_root=MxcWriteRoot(root))
    await controlled.start()
    try:
        with pytest.raises(ValueError, match="MXC"):
            await controlled.dispatch_task("codex", "persisted veto cannot authorize", str(root), sid)
        assert spawn.await_count == 1
    finally:
        await controlled.stop()


async def test_mxc_legacy_state_only_promotes_known_task_evidence_to_a_veto(mxc_host, monkeypatch):
    root, home, _ = mxc_host
    native = "12345678-9abc-7def-8123-020000000000"

    async def offline(*args, **kwargs):
        return _offline_completion(native)

    spawn = AsyncMock(side_effect=offline)
    monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", spawn)
    # Two legacy sessions with no mode field on the session. A projection
    # claimed by task metadata is not evidence of a controlled launch.
    async with server.lifespan(server.mcp) as seed:
        for sid in ("legacy_mxc", "legacy_plain"):
            seed.sessions[sid] = Session(
                session_id=sid,
                agent="codex",
                cwd=str(root),
                native_session_id=native if sid == "legacy_plain" else "12345678-9abc-7def-8123-030000000000",
            )
            seed.tasks[sid] = Task(
                task_id=sid,
                session_id=sid,
                agent="codex",
                message="legacy",
                cwd=str(root),
                status=TaskStatus.completed,
                acked=True,
                requested_permission_mode="workspace_write_mxc" if sid == "legacy_mxc" else None,
                metadata={"mxc_write_origin": "true"},
            )
        seed.save()
        assert await seed.flush_state()
        assert all("mxc_write_origin" not in row for row in _session_rows(home).values())

    async with server.lifespan(server.mcp) as ordinary:
        rows = _session_rows(home)
        assert rows["legacy_mxc"]["mxc_write_origin"] is True
        assert "mxc_write_origin" not in rows["legacy_plain"]
        with pytest.raises(ValueError, match="MXC"):
            await ordinary.dispatch_task("codex", "must deny", str(root), "legacy_mxc")
        spawn.assert_not_awaited()
        old = await ordinary.dispatch_ticket(
            "codex", "legacy ordinary", str(root), session_id="legacy_plain", user_requested=True
        )
        assert old["status"] == "completed" and spawn.await_count == 1
        assert spawn.await_args.args[-3:] == ("resume", native, "-")
        assert "--approve-for-me" in spawn.await_args.args
        assert "mxc_write_origin" not in _session_rows(home)["legacy_plain"]


@pytest.mark.parametrize(
    "case", ["empty", "nonempty", "replaced", "still-live", "reparse", "cleanup-refused", "indeterminate-spawn"]
)
async def test_mxc_releases_only_owned_empty_temp_after_confirmed_exit(mxc_host, monkeypatch, case):
    root, home, _ = mxc_host
    host = Registry.create(home, mxc_root=MxcWriteRoot(root))
    await host.start()
    try:
        marker = root / ".bridge-tmp-unrelated"
        marker.mkdir()
        leaf = None

        async def spawn(*args, **kwargs):
            nonlocal leaf
            leaf = Path(kwargs["env"]["TEMP"])
            assert leaf.is_dir() and not list(leaf.iterdir())
            if case == "indeterminate-spawn":
                raise RuntimeError("indeterminate spawn")
            if case == "nonempty":
                (leaf / "deliverable.txt").write_text("real change", encoding="utf8")
            if case == "replaced":
                leaf.rename(root / "moved")
                leaf.mkdir()
            if case == "reparse":
                original = Path.lstat

                def changed(path):
                    info = original(path)
                    if path == leaf:
                        return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400)
                    return info

                monkeypatch.setattr(Path, "lstat", changed)
            if case == "cleanup-refused":
                rmdir = Path.rmdir

                def refused(path):
                    if path == leaf:
                        raise PermissionError("synthetic cleanup failure")
                    rmdir(path)

                monkeypatch.setattr(Path, "rmdir", refused)
            return _offline_completion("12345678-9abc-7def-8123-010000000000", None if case == "still-live" else 0)

        monkeypatch.setattr(adapter.asyncio, "create_subprocess_exec", spawn)
        sent = await host.dispatch_task("codex", "temp lifecycle", str(root), user_requested=True)
        result = await host.wait_task(sent["task_id"], 10)
        if case == "still-live":
            assert result["status"] == "failed" and result["stop_reason"] == "needs_verification"
        elif case == "indeterminate-spawn":
            assert result["status"] == "failed" and result["error"] == "indeterminate spawn"
        else:
            assert result["status"] == "completed", result["error"]
        assert marker.is_dir() and leaf is not None and leaf.is_dir() is (case != "empty")
        if case == "nonempty":
            artifact = leaf / "deliverable.txt"
            assert artifact.read_text(encoding="utf8") == "real change"
            assert artifact.relative_to(root).as_posix() in result["files_changed"]
        if case == "replaced":
            assert (root / "moved").is_dir()
    finally:
        await host.stop()
