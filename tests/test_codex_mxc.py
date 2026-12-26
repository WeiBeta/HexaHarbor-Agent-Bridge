from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_bridge import codex_mxc as trial
from agent_bridge import server
from agent_bridge.adapters import codex as adapter
from agent_bridge.adapters.codex import CodexAdapter
from agent_bridge.codex_exec import build_codex_exec_argv
from agent_bridge.config import AgentConfig
from agent_bridge.models import Session, Task
from agent_bridge.paths import receipt_path
from agent_bridge.registry import Registry

THREAD = "1b6ab808-27c2-4c23-b50e-08b5fd9d8627"


@pytest.fixture
def fixture_slot(bridge_home, tmp_path, monkeypatch):
    # The pinned Windows-only policy is exercised without running a CLI.
    root = tmp_path
    work = root / "slot-root"
    slot = work / "acceptance"
    slot.mkdir(parents=True)
    linked = root / "fixture/.git/worktrees/acceptance"
    linked.mkdir(parents=True)
    (slot / ".git").write_bytes(f"gitdir: {linked.as_posix()}\n".encode())
    (linked / "gitdir").write_bytes(((slot / ".git").as_posix() + "\n").encode())
    (linked / "HEAD").write_bytes(b"ref: refs/heads/private-s1\n")
    (linked / "commondir").write_bytes(b"../..\n")
    ref = root / "fixture/.git/refs/heads/private-s1"
    ref.parent.mkdir(parents=True)
    ref.write_bytes(b"4211ce4ad76dd686c6bccd0a02ca5a555f1f9a74\n")
    (root / "cli").mkdir()
    bridge_home.mkdir()
    (bridge_home / "slot.json").write_text(
        json.dumps(dict(slot=str(slot.stat().st_ino), home=str(bridge_home.stat().st_ino))), encoding="utf8"
    )
    monkeypatch.setattr(trial, "ROOT", root)
    monkeypatch.setattr(trial, "WORK_ROOT", work)
    monkeypatch.setattr(trial, "validate_managed_volume", lambda *_: None)
    monkeypatch.setattr(adapter, "pinned_command", lambda _: ["test-codex.exe"])
    monkeypatch.setattr(adapter, "exec_supports", lambda *_: True)
    cfg = AgentConfig(name="codex", protocol="codex", command=["test-codex.exe"], codex_mxc_trial=True)
    task = Task(task_id="task_aabbccddee", session_id="sid", agent="codex", cwd=str(slot), message="synthetic")
    session = Session(session_id="sid", agent="codex", cwd=str(slot))
    return CodexAdapter(cfg, bridge_home), session, task


@pytest.mark.skipif(sys.platform != "win32", reason="Windows MXC")
@pytest.mark.parametrize("native", [None, THREAD])
def test_trial_argv_and_gateway(fixture_slot, native, monkeypatch):
    worker, session, task = fixture_slot
    session.native_session_id = native
    worker.agent.codex_gateway_passthrough = True
    monkeypatch.setattr(adapter, "gateway_overrides", lambda *_: ['service_tier="fast"'])
    cmd = worker._build_cmd(session, task)
    assert cmd[1:4] == ["exec", "--json", "--ignore-user-config"]
    assert cmd[cmd.index("-C") + 1] == task.cwd
    assert cmd[cmd.index("--sandbox") + 1] == "workspace-write"
    assert cmd.count("--sandbox") == 1 and "--approve-for-me" not in cmd and "--yolo" not in cmd
    assert "--add-dir" not in cmd and "--permission-profile" not in cmd and "--ignore-rules" not in cmd
    for item in (
        'approval_policy="never"',
        'windows.sandbox="mxc"',
        'sandbox_mode="workspace-write"',
        "features.multi_agent_v2=false",
        'service_tier="fast"',
        "sandbox_workspace_write.writable_roots=[]",
        "sandbox_workspace_write.network_access=false",
        "sandbox_workspace_write.exclude_tmpdir_env_var=true",
        "sandbox_workspace_write.exclude_slash_tmp=true",
    ):
        assert cmd[cmd.index(item) - 1] == "-c"
    if native:
        assert cmd[-3:] == ["resume", native, "-"]
        assert "--no-subagents" not in cmd and "agents.enabled=false" in cmd
        assert cmd.index('approval_policy="never"') < cmd.index("resume")
    else:
        assert cmd.count("--no-subagents") == 1 and cmd[-1] == "-" and "resume" not in cmd


@pytest.mark.parametrize(
    "overrides",
    [
        {"readonly": True},
        {"yolo": True},
        {"model": "--add-dir"},
        {"no_subagents": False},
        {"config_overrides": ['"windows"."sandbox"="legacy"']},
        {"config_overrides": ['approval_policy="on-request"']},
        {"config_overrides": ['sandbox_workspace_write.writable_roots=["X:/outside"]']},
        {"config_overrides": ['permissions=":unrestricted"']},
        {"resume_id": "--last"},
        {"resume_id": "wrong-id"},
    ],
)
def test_conflicting_launch_options_refused(overrides):
    options: dict[str, Any] = {"no_subagents": True, "cwd": "work", "mxc_write": True} | overrides
    with pytest.raises(ValueError):
        build_codex_exec_argv(["codex.exe"], **options)
    with pytest.raises(ValueError):
        build_codex_exec_argv(["codex.exe", "--approve-for-me"], **options)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows MXC")
def test_binding_and_reuse(fixture_slot, tmp_path, monkeypatch):
    worker, session, task = fixture_slot
    slot = Path(task.cwd)
    with pytest.raises(ValueError):
        trial.validate_trial(worker.home, slot.parent, worker.agent)
    with pytest.raises(ValueError):
        trial.validate_trial(tmp_path, slot, worker.agent)
    with pytest.raises(ValueError):
        trial.validate_trial(worker.home, slot / ".." / slot.name, worker.agent)
    monkeypatch.setattr(adapter, "exec_supports", lambda *_: False)
    with pytest.raises(ValueError, match="requires"):
        worker._build_cmd(session, task)
    worker.agent.session_meta = {"yolo": True}
    with pytest.raises(ValueError, match="conflicting"):
        worker._build_cmd(session, task)
    worker.agent.session_meta = {}
    worker.agent.config_overrides = ['approval_policy="never"']
    with pytest.raises(ValueError, match="conflicting"):
        worker._build_cmd(session, task)
    worker.agent.config_overrides = []
    pin = worker.home / "slot.json"
    saved = pin.read_bytes()
    pin.write_bytes(b"{}")
    with pytest.raises(ValueError, match="identity"):
        trial.validate_trial(worker.home, slot, worker.agent)
    pin.write_bytes(saved)
    (slot / ".codex").mkdir()
    with pytest.raises(ValueError, match="control"):
        trial.validate_trial(worker.home, slot, worker.agent)
    (slot / ".codex").rmdir()
    (slot / ".git").write_bytes(b"gitdir: ../neighbor\n")
    with pytest.raises(ValueError, match="checkout"):
        trial.validate_trial(worker.home, slot, worker.agent)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows MXC")
def test_ticket_environment_has_no_reuse(fixture_slot, monkeypatch):
    _, _, task = fixture_slot
    env = {"Temp": "stale", "tMp": "shared", "tmpdir": "elsewhere"}
    first = trial.prepare_environment(env, task.task_id)
    assert not {"Temp", "tMp", "tmpdir"}.intersection(env)
    assert {env[key] for key in ("TEMP", "TMP", "TMPDIR")} == {str(first)}
    assert first.parent == Path(task.cwd)
    (first / "sentinel").write_bytes(b"reserved")
    with pytest.raises(FileExistsError):
        trial.prepare_environment(env, task.task_id)
    with pytest.raises(ValueError):
        trial.prepare_environment(env, "../neighbor")
    assert (first / "sentinel").read_bytes() == b"reserved"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows MXC")
async def test_parallel_private_temps(fixture_slot):
    _, _, task = fixture_slot
    left: dict[str, str] = {}
    right: dict[str, str] = {}
    a, b = await asyncio.gather(
        asyncio.to_thread(trial.prepare_environment, left, task.task_id),
        asyncio.to_thread(trial.prepare_environment, right, "task_0102030405"),
    )
    assert a != b and a.parent == b.parent == Path(task.cwd)
    assert left["TEMP"] == str(a) and right["TEMP"] == str(b)


def test_default_cli_and_sha_closed(tmp_path):
    exe = tmp_path / "codex.exe"
    exe.write_bytes(b"unapproved")
    pinned = AgentConfig(name="codex", protocol="codex", command=[str(exe)])
    assert pinned.codex_mxc_trial is False
    with pytest.raises(ValueError, match="fingerprint"):
        trial.pinned_command(pinned)
    for command in [["codex"], [str(exe), "--yolo"]]:
        pinned.command = command
        with pytest.raises(ValueError):
            trial.pinned_command(pinned)


@pytest.mark.parametrize("tool", ["dispatch_task", "dispatch_ticket"])
@pytest.mark.parametrize(
    "entry",
    [
        {"metadata": {"readonly": "false"}},
        {"metadata": {"readonly": False}},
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
    assert not worker.codex_mxc_trial
    monkeypatch.setattr(CodexAdapter, "_base_cmd", lambda *_: ["codex"])
    monkeypatch.setattr(adapter, "exec_supports", lambda *_: True)
    session = Session(session_id="s", agent="codex", cwd=str(tmp_path))
    # no business marker influences the selected policy
    cmd = CodexAdapter(worker, bridge_home)._build_cmd(session, archived)
    assert "--approve-for-me" in cmd and "--sandbox" not in cmd


@pytest.mark.skipif(sys.platform != "win32", reason="Windows MXC")
async def test_refuse_known_temp_gap_without_spawn(fixture_slot, monkeypatch):
    worker, session, task = fixture_slot
    monkeypatch.setattr(worker, "_worker_env", lambda: pytest.fail("no host lookup for refused turns"))

    async def no_spawn(*args, **kwargs):
        pytest.fail("inner temp unverified: no worker may start")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_spawn)
    with pytest.raises(ValueError, match="inner private TEMP"):
        await worker.run_turn(session, task)
    assert task.requested_permission_mode is None
    assert not worker._procs


@pytest.mark.skipif(sys.platform != "win32", reason="Windows MXC")
async def test_fake_exec_wire_stays_in_selected_slot(fixture_slot, monkeypatch, tmp_path):
    # Only the fixture process has launch permission. A fake reports argv
    # on both turns; this exercises receipts, not inner sandbox isolation.
    worker, _, task = fixture_slot
    script = tmp_path / "offline.py"
    script.write_text(
        "import json, os, sys, pathlib\n"
        "base=pathlib.Path(__file__).parent\n"
        "m=sys.stdin.read().strip()\n"
        "row=dict(argv=sys.argv[1:],mode=m,temp=[os.environ[k] for k in ('TMP','TMPDIR','TEMP')])\n"
        "with (base/'calls.jsonl').open('a', encoding='utf-8') as f: print(json.dumps(row),file=f)\n"
        f"print(json.dumps(dict(type='thread.started',thread_id={THREAD!r})))\n"
        "print(json.dumps(dict(type='item.completed',item=dict(type='agent_message',text='stub reply'))))\n"
        "print(json.dumps(dict(type='turn.completed')))\n",
        encoding="utf-8",
    )
    launch = asyncio.create_subprocess_exec

    async def spawn_fixture(*argv, **kwargs):
        assert argv[0] == "test-codex.exe"
        return await launch(sys.executable, "-I", "-S", "-B", str(script), *argv[1:], **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_fixture)
    monkeypatch.setattr(adapter, "require_private_temp", lambda: None)
    monkeypatch.setattr(CodexAdapter, "_worker_env", lambda _: dict(os.environ))
    reg = Registry.create(worker.home)
    reg.config.agents["codex"] = worker.agent
    reg.config.env.discover_proxy = False
    monkeypatch.setattr(server, "_registry", lambda _: reg)
    sid = None
    await reg.start()
    try:
        for turn in ("first", "second"):
            tags = {"write_mode": "business-only"}
            request = dict(
                agent="codex", message=turn, cwd=task.cwd, session_id=sid, user_requested=True, metadata=tags
            )
            sent = await reg.dispatch_task(**request)
            sid = sent["session_id"]
            tid = sent["task_id"]
            await reg.wait_task(tid, 10)
            result = await reg.get_result(tid)
            receipt = json.loads(receipt_path(tid, worker.home).read_text(encoding="utf-8"))
            assert result["status"] == "completed" and result["result_text"] == "stub reply"
            for row in (result, receipt):
                assert row["requested_permission_mode"] == "workspace_write_mxc"
                assert row["observed_permission_mode"] is None and row["metadata"] == tags
            assert reg.sessions[sid].native_session_id == THREAD
            await reg.ack_task(tid, end_session=turn == "second")
    finally:
        await reg.stop()
    rows = [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text(encoding="utf8").splitlines()]
    assert len(rows) == 2
    assert rows[0]["temp"] != rows[1]["temp"]
    for row in rows:
        assert len(set(row["temp"])) == 1 and Path(row["temp"][0]).parent == Path(task.cwd)
        assert "--approve-for-me" not in row["argv"] and "--sandbox" in row["argv"]
        assert 'windows.sandbox="mxc"' in row["argv"] and 'approval_policy="never"' in row["argv"]
    assert "--no-subagents" in rows[0]["argv"]
    assert rows[1]["argv"][-3:] == ["resume", THREAD, "-"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows MXC")
async def test_private_isolation_refusal_is_persisted(fixture_slot, monkeypatch):
    worker, _, task = fixture_slot
    reg = Registry.create(worker.home)
    reg.config.agents["codex"] = worker.agent
    reg.config.env.discover_proxy = False
    monkeypatch.setattr(CodexAdapter, "_worker_env", lambda _: {})

    async def no_spawn(*args, **kwargs):
        pytest.fail("blocked task escaped")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_spawn)
    await reg.start()
    try:
        response = await reg.dispatch_ticket("codex", "synthetic", task.cwd, user_requested=True, timeout_sec=10)
        assert response["status"] == "failed" and "inner private TEMP" in response["error"]
        receipt = json.loads(receipt_path(response["task_id"], worker.home).read_text(encoding="utf8"))
        assert receipt["requested_permission_mode"] is response["requested_permission_mode"] is None
        assert receipt["observed_permission_mode"] is None
    finally:
        await reg.stop()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows MXC")
async def test_trial_dispatch_scope_and_readonly(fixture_slot, tmp_path, monkeypatch):
    worker, session, task = fixture_slot
    reg = Registry.create(worker.home)
    with pytest.raises(ValueError, match="refuses"):
        await reg.dispatch_task("codex", "x", task.cwd, user_requested=True, metadata={"codex_mxc_trial": "true"})
    reg.config.agents["codex"] = worker.agent
    for cwd in (tmp_path, Path(task.cwd).parent, Path(task.cwd) / ".." / "acceptance"):
        with pytest.raises(ValueError, match="dedicated"):
            await reg.dispatch_ticket("codex", "x", str(cwd), user_requested=True)
    assert not reg.tasks
    monkeypatch.setattr(CodexAdapter, "_base_cmd", lambda *_: ["test-codex.exe"])
    task.readonly = True
    cmd = worker._build_cmd(session, task)
    assert "workspace-write" not in cmd and "read-only" in cmd and 'windows.sandbox="mxc"' in cmd
    assert 'approval_policy="never"' in cmd and "--approve-for-me" not in cmd


# Offline measurements deliberately use a separate evidence root and a native
# JSONL stand-in. No CLI, model, stored identity or default profile is read.
def test_diagnostic_never_selectable_by_configuration(fixture_slot):
    from agent_bridge import codex_mxc_ticket as diag

    bridge, _, _ = fixture_slot
    cfg = bridge.agent
    marked = AgentConfig.model_validate({**cfg.model_dump(), "_mxc_measurement": True})
    assert diag.binding(bridge.home, marked) is None
    with pytest.raises(ValueError, match="pre-tool guard"):
        diag.Measurement(bridge.home, cfg)
    with pytest.raises(ValueError, match="private TEMP"):
        trial.require_private_temp()


@pytest.fixture
def diagnostic_slot(fixture_slot, monkeypatch):
    import hashlib

    from agent_bridge import codex_mxc_ticket as diag

    worker, _, task = fixture_slot
    root = trial.ROOT
    diag_root = root / "diagnostic"
    for name in ("record", "frozen", "cli", "control", "trusted"):
        (diag_root / name).mkdir(parents=True)
    content = [f"sample {i}\n".encode() for i in range(6)]
    spec = [
        dict(path=f"Sub/sample-{i}.txt", sha256=hashlib.sha256(b).hexdigest().upper(), bytes=len(b))
        for i, b in enumerate(content)
    ]
    (diag_root / "frozen/contract.json").write_text(json.dumps({"expected": spec}))
    fixed = {"ticket_id": "ZQMXC27-S1-R1", "write_mode": "repo_write", "route": "HH-MXC-1227"}
    plan = dict(
        fixed=fixed,
        model="gpt-6.2-sol",
        effort="xhigh",
        rounds=[
            dict(
                request_id=diag.TURN_IDS[n - 1],
                message_sha256=diag.sha(f"measure {n}".encode()),
                commands=[f"check {n} before", f"check {n} after"],
                paths=[p["path"] for p in spec[0 if n == 1 else 2 : 2 if n == 1 else 6]],
            )
            for n in (1, 2)
        ],
    )
    monkeypatch.setattr(diag, "manifest", lambda *_: plan)
    monkeypatch.setattr(
        diag,
        "host_binding",
        lambda *_: dict(host_defaults=["A" * 64 + ":" + "B" * 64], expected="C" * 64 + ":" + "D" * 64),
    )
    # There is no product interlock provider. Only this offline harness can
    # drive the verifier, with a stand-in process and an independent test root.
    monkeypatch.setattr(diag, "require_interlock", lambda: None)
    monkeypatch.setattr(adapter, "gateway_overrides", lambda *_: ['openai_base_url="https://fixture.invalid/"'])
    monkeypatch.setattr(CodexAdapter, "_worker_env", lambda _: dict(SYSTEMROOT=os.environ["SYSTEMROOT"]))
    assert worker.agent.command == ["test-codex.exe"]
    worker.agent.codex_gateway_passthrough = True
    gate = diag.Measurement(worker.home, worker.agent)
    worker.agent._mxc_measurement = gate
    args = dict(
        agent="codex",
        message="measure 1",
        cwd=task.cwd,
        user_requested=True,
        readonly=False,
        request_id=diag.TURN_IDS[0],
        metadata=fixed.copy(),
        model=plan["model"],
        effort=plan["effort"],
    )
    return worker, gate, args, content


@pytest.mark.skipif(sys.platform != "win32", reason="Windows MXC")
@pytest.mark.parametrize(
    "delta",
    [
        {"readonly": True},
        {"message": "wrong"},
        {"effort": "xhigh "},
        {"model": "different"},
        {"metadata": {}},
        {"request_id": "9a6b0263-760a-4216-9afb-b85558d0d65a"},
        {"request_id": None},
        {"title": "other"},
        {"metadata": {"ticket_id": "wrong", "write_mode": "repo_write", "route": "HH-MXC-1227"}},
        {
            "metadata": {
                "ticket_id": "ZQMXC27-S1-R1",
                "write_mode": "repo_write",
                "route": "HH-MXC-1227",
                "other": "extra",
            }
        },
        {"message": "measure 1 "},
        {"request_id": "{296d3bd2-f3ee-4bb2-a861-43afe4525199}"},
        {"effort": None},
        {"model": None},
        {"session_id": ""},
    ],
)
async def test_diagnostic_refuse_before_charge(diagnostic_slot, delta):
    worker, gate, args, _ = diagnostic_slot
    reg = Registry.create(worker.home)
    reg.config.agents["codex"] = worker.agent
    with pytest.raises(ValueError):
        await reg.dispatch_task(**(args | delta))
    assert not reg.tasks and not any(gate.ledger.iterdir()) and gate.count == 0


@pytest.mark.skipif(sys.platform != "win32", reason="Windows MXC")
async def test_diagnostic_binding_overlay_and_pollution(diagnostic_slot):
    worker, gate, args, _ = diagnostic_slot
    reg = Registry.create(worker.home)
    reg.config.agents["codex"] = worker.agent
    for field, val in (
        ("codex_gateway_passthrough", False),
        ("config_overrides", ["sandbox_workspace_write.network_access=true"]),
        ("env", {"TMP": "outside"}),
    ):
        original = getattr(worker.agent, field)
        setattr(worker.agent, field, val)
        with pytest.raises(ValueError):
            await reg.dispatch_task(**args)
        setattr(worker.agent, field, original)
    (gate.slot / "junk").write_text("pollution")
    with pytest.raises(ValueError):
        await reg.dispatch_task(**args)
    assert not reg.tasks and not any(gate.ledger.iterdir()) and gate.count == 0


def _demo_proof(number, task, phase):
    expected = "C" * 64 + ":" + "D" * 64
    local = "E" * 64 + ":" + "F" * 64
    profile = "1" * 64 + ":" + "2" * 64
    paths = dict(
        LOCALAPPDATA=profile,
        LocalDefault=local,
        Leaf=expected,
        TEMP=local,
        TMP=local,
        TMPDIR=expected,
        GetTempPathW=local,
        GetTempPath2W=local,
    )
    return dict(
        round=number,
        phase=phase,
        task=task,
        host_match=False,
        first_child_same=True,
        paths=paths,
        mode="container_default",
        native_temp_verified=False,
        files=(0 if number == 1 else 2) if phase == "before" else (2 if number == 1 else 6),
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows MXC")
@pytest.mark.parametrize(
    "fault", ["", "blocked", "default", "frame", "uncertain", "drift", "thread", "receipt", "pollution", "argv", "env"]
)
async def test_diagnostic_isolated_registry_stdio(diagnostic_slot, monkeypatch, tmp_path, fault):
    from agent_bridge import codex_mxc_ticket as diag

    worker, gate, request, content = diagnostic_slot
    original = asyncio.create_subprocess_exec
    stub = tmp_path / "controlled-stdio.py"
    stub.write_text(
        "import json,sys,pathlib\n"
        "data=json.loads(pathlib.Path(sys.argv[1]).read_bytes())\n"
        "assert sys.stdin.read()==data['message']\n"
        "for row in data['frames']:\n"
        "    if 'synthetic_fixture' in row:\n"
        "        for name,txt in row['synthetic_fixture'].items():\n"
        "            dest=pathlib.Path(name)\n"
        "            dest.parent.mkdir(exist_ok=True)\n"
        "            with dest.open('xb') as f: f.write(txt.encode())\n"
        "    else: print(json.dumps(row),flush=True)\n",
        encoding="utf8",
    )
    calls = []

    async def controlled(*argv, **kwargs):
        assert argv[0] == "test-codex.exe"
        n = len(calls) + 1
        assert n <= 2 and kwargs["cwd"] == str(gate.slot)
        calls.append(list(argv))
        rec = json.loads((gate.ledger / f"round-{n}.json").read_bytes())
        entry = gate.seal["rounds"][n - 1]
        assert n == rec["number"] and all(kwargs["env"][k] == rec["leaf"] for k in ("TEMP", "TMP", "TMPDIR"))
        frames = [dict(type="thread.started", thread_id=THREAD), dict(type="turn.started")]
        for index in (0, 1, 2):
            if index == 1:
                paths = entry["paths"]
                files = {name: content[i].decode() for i, name in enumerate(paths, 0 if n == 1 else 2)}
                one = dict(type="file_change", id="patch", changes=[dict(kind="add", path=k) for k in files])
            else:
                one = dict(type="command_execution", id=f"cmd-{index}", command=entry["commands"][index // 2])
            frames.append(dict(type="item.started", item=one))
            if index == 1:
                frames.append(dict(synthetic_fixture=files))
            else:
                proof = _demo_proof(n, rec["task"], "before" if not index else "after")
                if fault == "default":
                    proof["paths"]["TEMP"] = rec["host_defaults"][0]
                if fault == "uncertain":
                    proof["first_child_same"] = False
                itemout = json.dumps(proof)
                one = dict(**one, aggregated_output=itemout, exit_code=65 if fault == "blocked" else 0)
            frames.append(dict(type="item.completed", item=one | dict(status="completed")))
            if fault in ("blocked", "uncertain", "default"):
                break
        frames.extend(
            [
                dict(type="item.completed", item=dict(id="answer", type="agent_message", text=f"S1-{n}-MEASURED")),
                dict(type="turn.completed"),
            ]
        )
        if fault == "frame":
            frames.insert(2, dict(type="unexpected"))
        path = tmp_path / f"synthetic-{n}.json"
        path.write_text(json.dumps(dict(message=f"measure {n}", frames=frames)), encoding="utf8")
        return await original(sys.executable, "-I", "-S", "-B", str(stub), str(path), **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", controlled)
    if fault == "argv":
        builder = CodexAdapter._build_cmd
        monkeypatch.setattr(CodexAdapter, "_build_cmd", lambda *a: [*builder(*a), "--add-dir", "X:/extra"])
    if fault == "env":
        monkeypatch.setattr(CodexAdapter, "_enforce_spawn_env", lambda _, env: env | {"TEMP": "other"})
    reg = Registry.create(worker.home)
    reg.config.agents["codex"] = worker.agent
    reg.config.env.discover_proxy = False
    await reg.start()
    try:
        first = await reg.dispatch_task(**request)
        sid = first["session_id"]
        await reg.wait_task(first["task_id"], 12)
        result = await reg.get_result(first["task_id"])
        if fault in ("argv", "env", "blocked", "uncertain", "default", "frame"):
            assert result["status"] == "failed", result
            assert len(calls) == (0 if fault in ("argv", "env") else 1)
            assert not gate.prior and gate.count == 1
            assert not (gate.ledger / "accepted-1.json").exists()
            # A JSONL reader can reject observed evidence, but cannot grant a pre-action lock.
            # A fast fixture process can already have published its patch by then.
            if fault != "frame":
                assert not list(gate.slot.glob("Sub/*.txt"))
            else:
                assert len(list(gate.slot.glob("Sub/*.txt"))) <= 2
            return
        assert result["status"] == "completed", result
        assert result["result_text"] == "S1-1-MEASURED" and gate.prior and gate.prior.complete
        assert reg.sessions[sid].native_session_id == THREAD
        with pytest.raises(ValueError):
            await reg.dispatch_task(**request)
        await reg.ack_task(first["task_id"])
        second = request | dict(message="measure 2", session_id=sid, request_id=diag.TURN_IDS[1])
        if fault:
            if fault == "thread":
                reg.sessions[sid].native_session_id = "b5459687-efad-4f90-909d-bfe034fe84fc"
            elif fault == "receipt":
                receipt = receipt_path(first["task_id"], worker.home)
                data = json.loads(receipt.read_bytes())
                receipt.write_text(json.dumps(data | {"status": "failed"}))
            elif fault == "drift":
                (gate.slot / gate.spec[0]["path"]).write_bytes(b"changed")
            else:
                (gate.slot / "unrelated").mkdir()
            with pytest.raises(ValueError):
                await reg.dispatch_task(**second)
            assert gate.count == len(calls) == 1
            return
        submitted = await reg.dispatch_task(**second)
        await reg.wait_task(submitted["task_id"], 12)
        follow = await reg.get_result(submitted["task_id"])
        assert follow["status"] == "completed" and follow["result_text"] == "S1-2-MEASURED", follow
        await reg.ack_task(submitted["task_id"], end_session=True)
        assert calls[1][-3:] == ["resume", THREAD, "-"] and calls[0].count("--no-subagents") == 1
        assert len(calls) == gate.count == 2
        assert len([p for p in gate.slot.rglob("*.txt")]) == 6
        assert all(not any(x.iterdir()) for x in gate.slot.glob(".hh-temp-task_*"))
        with pytest.raises(ValueError):
            await reg.dispatch_task(**second)
        assert len(calls) == 2
    finally:
        await reg.stop()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows MXC")
@pytest.mark.parametrize(
    "failure",
    ["host_id", "host_path", "unverifiable", "leaf", "unverified", "duplicate", "explicit", "unknown", "leaf_default"],
)
def test_diagnostic_proof_conditions(diagnostic_slot, failure):
    from agent_bridge import codex_mxc_ticket as diag

    _, gate, _, _ = diagnostic_slot
    task = Task(task_id="task_0123456789", session_id="s", message="fixed", agent="codex", cwd=str(gate.slot))
    proof = _demo_proof(1, task.task_id, "before")
    fields = proof["paths"]
    expected = fields["Leaf"]
    host = "A" * 64 + ":" + "B" * 64
    turn = diag.Turn(gate, task, gate.slot, 1, dict(expected=expected, host_defaults=[host]))
    if failure == "host_id":
        fields["LOCALAPPDATA"] = host.split(":")[0] + ":" + fields["LOCALAPPDATA"].split(":")[1]
    elif failure == "host_path":
        fields["LOCALAPPDATA"] = fields["LOCALAPPDATA"].split(":")[0] + ":" + host.split(":")[1]
    elif failure == "unverifiable":
        proof["files"] = False
    elif failure == "leaf":
        fields["TMPDIR"] = fields["TEMP"]
    elif failure == "unverified":
        proof["native_temp_verified"] = True
    elif failure == "duplicate":
        with pytest.raises(ValueError):
            json.loads('{"mode":false,"mode":true}', object_pairs_hook=diag.unique_pairs)
        return
    elif failure == "unknown":
        fields["TEMP"] = fields["LOCALAPPDATA"]
    elif failure == "leaf_default":
        fields["LocalDefault"] = expected
    else:
        for key in ("TEMP", "TMP", "GetTempPathW", "GetTempPath2W"):
            fields[key] = expected
        proof.update(mode="explicit_leaf", native_temp_verified=True)
        turn.proof_check(proof)
        return
    with pytest.raises(ValueError):
        turn.proof_check(proof)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows MXC")
def test_diagnostic_fixed_execution_without_launch(diagnostic_slot):
    from agent_bridge import codex_mxc_ticket as diag

    worker, gate, args, _ = diagnostic_slot
    # A crash reservation or foreign persistent record never re-arms a fresh process.
    (gate.ledger / "stale.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="consumed"):
        diag.Measurement(worker.home, worker.agent)
    worker.agent._mxc_measurement = object()
    with pytest.raises(ValueError, match="local"):
        diag.binding(worker.home, worker.agent)
    assert "_mxc_measurement" not in worker.agent.model_dump()
    with pytest.raises(ValueError, match="not an explicit write"):
        gate.admit(
            worker.agent,
            session=None,
            title=None,
            **({k: v for k, v in args.items() if k != "agent"} | {"user_requested": False}),
        )
