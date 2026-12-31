import json
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from pydantic import ValidationError

from agent_bridge.adapters.agy_shell import AgyShellConfigError
from agent_bridge.adapters.antigravity import (
    AgyAdapter,
    _scoped_usage,
    collect_tool_paths,
    conversation_id_of,
    discovered_agy_commands,
    find_agy_project,
    is_agy_tool_schema_error,
    is_result_event,
    permission_mode_of,
    recovered_agy_tool_error,
    result_error_of,
    result_text_of,
    text_delta_of,
)
from agent_bridge.config import AgentConfig, load_config
from agent_bridge.models import Session, Task, agy_effort
from agent_bridge.paths import transcript_path

FAKE_AGY = Path(__file__).resolve().parent / "fake_agy.py"

INIT = {
    "event": "init",
    "conversation_id": "c3b66b04-872b-4fbe-a3a4-058a026ef20a",
    "init": {"cwd": "/home/user/project", "tools": ["write_to_file"], "permission_mode": "always-proceed"},
}
STEP_TEXT = {
    "event": "step_update",
    "step_update": {
        "conversation_id": "c3b66b04-872b-4fbe-a3a4-058a026ef20a",
        "step_index": 3,
        "state": "DONE",
        "step_type": "agent_response",
        "text_delta": "Git rebase rewrites history.\n",
    },
}
RESULT = {
    "event": "result",
    "result": {
        "conversation_id": "c3b66b04-872b-4fbe-a3a4-058a026ef20a",
        "status": "SUCCESS",
        "response": "Git rebase rewrites history.\n",
        "usage": {"total_tokens": 11007},
    },
}
ERROR = {
    "event": "result",
    "result": {"conversation_id": "", "status": "ERROR", "response": "", "error": "authentication required"},
}


def test_init_is_not_a_result():
    assert conversation_id_of(INIT) == "c3b66b04-872b-4fbe-a3a4-058a026ef20a"
    assert is_result_event(INIT) is False
    assert result_text_of(INIT) == ""


def test_text_delta_and_result_envelope():
    assert text_delta_of(STEP_TEXT) == "Git rebase rewrites history.\n"
    assert is_result_event(RESULT) is True
    assert result_text_of(RESULT) == "Git rebase rewrites history.\n"
    assert result_error_of(RESULT) is None


def test_error_result():
    assert is_result_event(ERROR) is True
    assert result_error_of(ERROR) == "authentication required"


CODECONTENT_ERROR = (
    "declaring permissions: cortex tool write_to_file: convert tool call for "
    "permissions: model output error: invalid tool call error (invalid_signature) "
    "CodeContent is a required parameter. Please follow the function call schema exactly."
)


def test_tool_schema_error_is_not_a_hard_failure_when_the_turn_recovered():
    assert is_agy_tool_schema_error(CODECONTENT_ERROR) is True
    assert is_agy_tool_schema_error("authentication required") is False
    recovered = {
        "event": "result",
        "result": {
            "status": "ERROR",
            "response": "Implemented scoreboard and 26 tests passed.\n",
            "error": CODECONTENT_ERROR,
        },
    }
    assert recovered_agy_tool_error(recovered, recovered["result"]["response"], 0) is True
    assert recovered_agy_tool_error(recovered, "", 0) is False
    assert recovered_agy_tool_error(ERROR, "authentication required", 1) is False


def test_collect_tool_paths():
    files: set[str] = set()
    collect_tool_paths(
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "tool_info": {"name": "write_to_file", "parameters": {"Path": "/tmp/a.txt"}},
            },
        },
        files,
    )
    assert files == {"/tmp/a.txt"}


def test_collect_tool_paths_skips_read_only_tools():
    files: set[str] = set()
    for name, key in (("view_file", "AbsolutePath"), ("list_dir", "Path"), ("grep_search", "Path")):
        collect_tool_paths(
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "tool",
                    "tool_name": name,
                    "tool_info": {"name": name, "parameters": {key: "/tmp/read-only.txt"}},
                },
            },
            files,
        )
    assert files == set()
    collect_tool_paths(
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "tool_info": {"name": "replace_file_content", "parameters": {"TargetFile": "/tmp/b.txt"}},
            },
        },
        files,
    )
    assert files == {"/tmp/b.txt"}


def test_agy_model_and_effort_precede_print(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "agent_bridge.adapters.antigravity.resolve_command",
        lambda command, fallbacks=None: ["agy"],
    )
    projects = tmp_path / "projects"
    projects.mkdir()
    monkeypatch.setattr("agent_bridge.adapters.antigravity.agy_projects_dir", lambda: projects)
    adapter = AgyAdapter(
        AgentConfig(name="antigravity", protocol="agy", command=["agy"]),
        tmp_path,
    )
    session = Session(
        session_id="sess_m",
        agent="antigravity",
        cwd=str(tmp_path),
        model="gemini-3.7-flash",
        effort="low",
    )
    task = Task(
        task_id="task_m",
        session_id=session.session_id,
        agent="antigravity",
        message="do it",
        cwd=str(tmp_path),
        model="gemini-3.7-flash",
        effort="low",
    )
    cmd = adapter._build_cmd(session, task)
    assert cmd.index("--model") < cmd.index("-p")
    assert cmd.index("--effort") < cmd.index("-p")
    assert cmd.index("--mode") < cmd.index("-p")
    assert cmd[cmd.index("--mode") + 1] == "auto"
    assert cmd.index("--add-dir") < cmd.index("-p")
    assert cmd.index("--new-project") < cmd.index("-p")
    assert cmd[cmd.index("--model") + 1] == "gemini-3.7-flash"
    assert cmd[cmd.index("--effort") + 1] == "low"
    assert cmd[cmd.index("--add-dir") + 1] == str(tmp_path)
    assert "--conversation" not in cmd
    assert "--sandbox" not in cmd
    assert "--dangerously-skip-permissions" not in cmd
    assert "--input-format" in cmd
    assert cmd[cmd.index("-p") + 1] == ""
    assert task.message not in cmd


def test_agy_sandbox_and_skip_permissions_flags(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "agent_bridge.adapters.antigravity.resolve_command",
        lambda command, fallbacks=None: ["agy"],
    )
    monkeypatch.setattr("agent_bridge.adapters.antigravity.agy_projects_dir", lambda: tmp_path / "projects")
    adapter = AgyAdapter(
        AgentConfig(
            name="antigravity",
            protocol="agy",
            command=["agy"],
            agy_mode="",
            agy_sandbox=True,
            skip_permissions=True,
        ),
        tmp_path,
    )
    session = Session(session_id="sess_s", agent="antigravity", cwd=str(tmp_path))
    task = Task(task_id="task_s", session_id=session.session_id, agent="antigravity", message="go", cwd=str(tmp_path))
    cmd = adapter._build_cmd(session, task)
    assert "--mode" not in cmd
    assert cmd.index("--sandbox") < cmd.index("-p")
    assert "--dangerously-skip-permissions" in cmd
    assert "--settings" not in cmd


def test_agy_effort_preserves_xhigh_and_max():
    assert agy_effort("off") == "low"
    assert agy_effort("low") == "low"
    assert agy_effort("medium") == "medium"
    assert agy_effort("high") == "high"
    assert agy_effort("xhigh") == "xhigh"
    assert agy_effort("max") == "max"


def test_permission_mode_of_reads_init_block():
    assert permission_mode_of({"event": "init", "init": {"permission_mode": "always-proceed"}}) == "always-proceed"
    assert permission_mode_of({"event": "init", "init": {}}) is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows LOCALAPPDATA fallback")
def test_discovered_agy_commands_finds_localappdata_exe(tmp_path):
    exe = tmp_path / "agy" / "bin" / "agy.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("", encoding="utf-8")
    found = discovered_agy_commands({"LOCALAPPDATA": str(tmp_path)})
    assert found == [[str(exe.resolve())]]


def test_agy_follow_up_uses_conversation_not_new_project(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "agent_bridge.adapters.antigravity.resolve_command",
        lambda command, fallbacks=None: ["agy"],
    )
    monkeypatch.setattr(
        "agent_bridge.adapters.antigravity.agy_projects_dir",
        lambda: tmp_path / "projects",
    )
    adapter = AgyAdapter(
        AgentConfig(name="antigravity", protocol="agy", command=["agy"]),
        tmp_path,
    )
    session = Session(
        session_id="sess_c",
        agent="antigravity",
        cwd=str(tmp_path),
        native_session_id="conv-1",
    )
    task = Task(
        task_id="task_c",
        session_id=session.session_id,
        agent="antigravity",
        message="again",
        cwd=str(tmp_path),
    )
    cmd = adapter._build_cmd(session, task)
    assert cmd.index("--conversation") < cmd.index("-p")
    assert cmd[cmd.index("--conversation") + 1] == "conv-1"
    assert "--new-project" not in cmd
    assert "--project" not in cmd
    assert "--input-format" in cmd
    assert cmd[cmd.index("-p") + 1] == ""
    assert task.message not in cmd


def test_find_agy_project_matches_cwd_folder_uri(tmp_path):
    projects = tmp_path / "projects"
    projects.mkdir()
    cwd = tmp_path / "repo"
    cwd.mkdir()
    (projects / "z-nonmatch.json").write_text(
        json.dumps(
            {
                "id": "other-id",
                "projectResources": {"resources": [{"folderUri": "file:///somewhere/else"}]},
            }
        ),
        encoding="utf-8",
    )
    (projects / "corrupt.json").write_text("{not json", encoding="utf-8")
    (projects / "m-b.json").write_text(
        json.dumps(
            {
                "id": "b-id",
                "projectResources": {"resources": [{"folderUri": "file://" + cwd.as_posix()}]},
            }
        ),
        encoding="utf-8",
    )
    (projects / "a-a.json").write_text(
        json.dumps(
            {
                "id": "a-id",
                "projectResources": {
                    "resources": [
                        {"gitFolder": {"folderUri": "file:///" + quote(str(cwd), safe=""), "defaultBranch": "main"}}
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    assert find_agy_project(str(cwd), projects) == "a-id"
    assert find_agy_project(str(tmp_path / "elsewhere"), projects) is None
    assert find_agy_project(str(cwd), tmp_path / "missing") is None


def test_agy_new_session_reuses_existing_project(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "agent_bridge.adapters.antigravity.resolve_command",
        lambda command, fallbacks=None: ["agy"],
    )
    projects = tmp_path / "projects"
    projects.mkdir()
    cwd = tmp_path / "repo"
    cwd.mkdir()
    (projects / "p.json").write_text(
        json.dumps(
            {
                "id": "proj-1",
                "projectResources": {"resources": [{"folderUri": "file://" + cwd.as_posix()}]},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("agent_bridge.adapters.antigravity.agy_projects_dir", lambda: projects)
    adapter = AgyAdapter(
        AgentConfig(name="antigravity", protocol="agy", command=["agy"]),
        tmp_path,
    )
    session = Session(session_id="sess_p", agent="antigravity", cwd=str(cwd))
    task = Task(
        task_id="task_p",
        session_id=session.session_id,
        agent="antigravity",
        message="do it",
        cwd=str(cwd),
    )
    cmd = adapter._build_cmd(session, task)
    assert cmd.index("--project") < cmd.index("-p")
    assert cmd[cmd.index("--project") + 1] == "proj-1"
    assert "--new-project" not in cmd
    assert "--conversation" not in cmd


@pytest.mark.skipif(sys.platform != "win32", reason="drive-letter URI normalization is Windows-specific")
def test_find_agy_project_windows_drive_uris(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "p.json").write_text(
        json.dumps(
            {
                "id": "plain-id",
                "projectResources": {"resources": [{"folderUri": "file://E:/example-workspace"}]},
            }
        ),
        encoding="utf-8",
    )
    encoded = tmp_path / "encoded"
    encoded.mkdir()
    (encoded / "p.json").write_text(
        json.dumps(
            {
                "id": "encoded-id",
                "projectResources": {
                    "resources": [
                        {
                            "gitFolder": {
                                "folderUri": "file:///e%3A%5Cexample-workspace",
                                "defaultBranch": "main",
                            }
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    assert find_agy_project("E:\\example-workspace", plain) == "plain-id"
    assert find_agy_project("E:\\example-workspace", encoded) == "encoded-id"


def _agy_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgyAdapter:
    monkeypatch.setattr(
        "agent_bridge.adapters.antigravity.resolve_command",
        lambda command, fallbacks=None: [sys.executable, str(FAKE_AGY)],
    )
    monkeypatch.setattr(
        "agent_bridge.adapters.antigravity.agy_projects_dir",
        lambda: tmp_path / "projects",
    )
    return AgyAdapter(
        AgentConfig(name="antigravity", protocol="agy", command=["agy"]),
        tmp_path,
    )


@pytest.mark.parametrize("profile", ["ordinary", "sandbox", "shell", "project_binding"])
@pytest.mark.parametrize("native", [None, "synthetic-conversation"])
async def test_agy_child_alone_disables_swarm_rules(tmp_path, monkeypatch, profile, native):
    import os

    from agent_bridge.adapters import antigravity
    from agent_bridge.adapters.codex import CodexAdapter
    from agent_bridge.config import EnvConfig

    key = "AGY_FAST_SWARM_RULES"
    monkeypatch.setenv(key, "host-on")
    # Include variants a restored host profile can add after process inheritance.
    profile_home = tmp_path / "isolated"
    profile_home.mkdir()
    inherited = {
        key: "host-on",
        key.lower(): "on",
        key.title(): "mixed",
        "HOME": str(profile_home),
        "USERPROFILE": str(profile_home),
        "SYNTHETIC_KEEP": "yes",
        "STRIP_ON_OUTPUT": "private",
    }
    original = dict(inherited)
    monkeypatch.setattr(antigravity, "build_worker_env", lambda *_args, **_kwargs: inherited)
    monkeypatch.setattr(antigravity, "discovered_agy_commands", lambda: [])
    monkeypatch.setattr(antigravity, "agy_projects_dir", lambda: tmp_path / "projects")
    monkeypatch.setattr(antigravity, "resolve_command", lambda *_: ["fake-agy"])
    adapter = AgyAdapter(
        AgentConfig(
            name="agy-worker",
            protocol="agy",
            command=["stub"],
            agy_sandbox=(profile == "sandbox"),
            agy_shell_sandbox=(profile == "shell"),
            agy_mode="accept-edits",
        ),
        tmp_path,
        env_config=EnvConfig(discover_proxy=False, deny=["STRIP_*"]),
    )
    session = Session(session_id="s", agent="agy-worker", cwd=str(tmp_path), native_session_id=native)
    task = Task(task_id="t", session_id="s", agent="agy-worker", message="synthetic", cwd=str(tmp_path))
    checkpoints = []
    if profile == "project_binding":
        slot = SimpleNamespace(project_id="project", name="slot")
        monkeypatch.setattr(antigravity, "bound_slot", lambda *_: slot)
        monkeypatch.setattr(antigravity, "require_empty_project", lambda *_, **_kwargs: None)
        session.agy_project_id = slot.project_id
        if not native:
            adapter.agent.agy_slots.enabled = True
            adapter._prepared_session_id = session.session_id

        async def checkpoint(*args):
            checkpoints.append(True)
            return True

        adapter.persist_checkpoint = checkpoint

    class Captured(Exception):
        pass

    launches = []

    async def capture(*cmd, **kwargs):
        launches.append((cmd, kwargs["env"]))
        raise Captured

    monkeypatch.setattr(antigravity.asyncio, "create_subprocess_exec", capture)
    with pytest.raises(Captured):
        await adapter.run_turn(session, task)
    assert len(launches) == 1
    argv, env = launches[0]
    assert [(k, v) for k, v in env.items() if k.upper() == key] == [(key, "off")]
    assert env["SYNTHETIC_KEEP"] == "yes" and "STRIP_ON_OUTPUT" not in env
    assert ("--conversation" in argv) is bool(native)
    assert ("--sandbox" in argv) is (profile in ("sandbox", "shell"))
    assert len(checkpoints) == int(profile == "project_binding")
    assert os.environ[key] == "host-on" and inherited == original
    assert not adapter._procs
    other = CodexAdapter(AgentConfig(name="test", protocol="codex", command=["fake"]), tmp_path)
    assert other._enforce_spawn_env(inherited) == original
    assert not any(profile_home.iterdir())


async def test_agy_deny_policy_stops_before_any_unprotected_spawn(tmp_path, monkeypatch):
    from agent_bridge.adapters import antigravity

    adapter = _agy_adapter(tmp_path, monkeypatch)
    adapter.env_config.deny = ["AGY_*"]
    monkeypatch.setattr(antigravity, "build_worker_env", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(antigravity, "discovered_agy_commands", lambda: [])
    monkeypatch.setattr(
        antigravity.asyncio, "create_subprocess_exec", lambda *_args, **_kwargs: pytest.fail("must not spawn")
    )
    session = Session(session_id="s", agent="agy", cwd=str(tmp_path))
    task = Task(task_id="t", session_id="s", agent="agy", message="offline", cwd=str(tmp_path))
    with pytest.raises(ValueError, match="AGY_FAST_SWARM_RULES"):
        await adapter.run_turn(session, task)
    assert not task.agy_launch_attempted and not adapter._procs


@pytest.mark.asyncio
async def test_run_turn_sends_prompt_over_stdin(tmp_path, monkeypatch):
    adapter = _agy_adapter(tmp_path, monkeypatch)
    report = tmp_path / "len.txt"
    monkeypatch.setenv("FAKE_AGY_REPORT", str(report))
    session = Session(session_id="sess_stdin", agent="antigravity", cwd=str(tmp_path))
    task = Task(
        task_id="task_stdin",
        session_id=session.session_id,
        agent="antigravity",
        message="x" * 50000,
        cwd=str(tmp_path),
    )
    result = await adapter.run_turn(session, task)
    assert result.stop_reason == "end_turn"
    assert result.text.startswith("echo:")
    assert report.read_text(encoding="utf-8") == "50000"
    assert session.native_session_id == "conv-fake-agy"
    assert result.usage["scope"] == "turn"


@pytest.mark.asyncio
async def test_run_turn_labels_resumed_usage_as_conversation(tmp_path, monkeypatch):
    adapter = _agy_adapter(tmp_path, monkeypatch)
    session = Session(
        session_id="sess_resume",
        agent="antigravity",
        cwd=str(tmp_path),
        native_session_id="conv-1",
    )
    task = Task(
        task_id="task_resume",
        session_id=session.session_id,
        agent="antigravity",
        message="again",
        cwd=str(tmp_path),
    )
    result = await adapter.run_turn(session, task)
    assert result.stop_reason == "end_turn"
    assert result.usage["scope"] == "conversation"


def test_scoped_usage_leaves_empty_dict_alone():
    assert _scoped_usage({}, True) == {}


@pytest.mark.asyncio
async def test_run_turn_captures_observed_permission_mode(tmp_path, monkeypatch):
    script = tmp_path / "emit_pm.py"
    script.write_text(
        "import json, sys\n"
        "sys.stdin.readline()\n"
        "print(json.dumps({'event':'init','conversation_id':'c1','init':{'permission_mode':'always-proceed'}}))\n"
        "print(json.dumps({'event':'result','result':{'conversation_id':'c1','status':'SUCCESS','response':'done'}}))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "agent_bridge.adapters.antigravity.resolve_command",
        lambda command, fallbacks=None: [sys.executable, str(script)],
    )
    monkeypatch.setattr(
        "agent_bridge.adapters.antigravity.agy_projects_dir",
        lambda: tmp_path / "projects",
    )
    adapter = AgyAdapter(
        AgentConfig(name="antigravity", protocol="agy", command=["agy"]),
        tmp_path,
    )
    session = Session(session_id="sess_pm", agent="antigravity", cwd=str(tmp_path))
    task = Task(task_id="task_pm", session_id=session.session_id, agent="antigravity", message="hi", cwd=str(tmp_path))
    result = await adapter.run_turn(session, task)
    assert result.stop_reason == "end_turn"
    assert result.observed_permission_mode == "always-proceed"


@pytest.mark.asyncio
async def test_run_turn_early_exit_reports_stderr(tmp_path, monkeypatch):
    adapter = _agy_adapter(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_AGY_MODE", "early_exit")
    session = Session(session_id="sess_early", agent="antigravity", cwd=str(tmp_path))
    task = Task(
        task_id="task_early",
        session_id=session.session_id,
        agent="antigravity",
        message="hello",
        cwd=str(tmp_path),
    )
    result = await adapter.run_turn(session, task)
    assert result.stop_reason == "error"
    assert result.error is not None
    assert "agy exit 3" in result.error
    assert "fake agy refused to start" in result.error


@pytest.mark.parametrize(
    ("scenario", "expected", "notices"),
    [
        ("clean", [], []),
        ("no_init", ["did not report init"], ["missing_init"]),
        ("wrong_cwd", ["cwd different"], ["cwd_mismatch"]),
        (
            "downgrade",
            ["sandbox unavailability", "auto mode was unavailable"],
            ["sandbox_unavailable", "auto_mode_unavailable"],
        ),
        ("soft_denial", ["tool permission denial"], ["tool_denied"]),
        ("tool_failure", ["failed tool step"], ["tool_failed"]),
    ],
)
async def test_agy_reports_worker_diagnostics_without_equating_them_to_turn_failure(
    tmp_path, monkeypatch, scenario, expected, notices
):
    adapter = _agy_adapter(tmp_path, monkeypatch)
    adapter.agent.agy_sandbox = True
    reported_cwd = tmp_path / "other" if scenario == "wrong_cwd" else tmp_path
    init = {"event": "init", "init": {"cwd": str(reported_cwd), "permission_mode": "request-review"}}
    events = [] if scenario == "no_init" else [init]
    diagnostic_marker = "synthetic-marker-must-not-appear-in-diagnostics"
    if scenario == "tool_failure":
        events.append(
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "tool",
                    "tool_info": {"name": "run_command", "error": {"message": f"Authorization: {diagnostic_marker}"}},
                },
            }
        )
    # Worker text must never be used as evidence of a downgrade or tool denial.
    response = "fixture response mentions sandbox unavailable and command denied"
    events.append({"event": "result", "result": {"status": "SUCCESS", "response": response}})
    stderr = {
        "downgrade": f"sandbox is unavailable\nauto mode is unavailable: {diagnostic_marker}",
        "soft_denial": f"tool was soft-denied; see permissions.allow: {diagnostic_marker}",
    }.get(scenario, "")
    script = tmp_path / "emit.py"
    script.write_text(
        "import json, sys\n"
        "assert '--sandbox' in sys.argv\n"
        "sys.stdin.readline()\n"
        f"print({stderr!r}, file=sys.stderr)\n"
        f"for event in {events!r}: print(json.dumps(event))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "agent_bridge.adapters.antigravity.resolve_command", lambda *args: [sys.executable, str(script)]
    )
    session = Session(session_id="sess_diagnostics", agent="antigravity", cwd=str(tmp_path))
    task = Task(
        task_id="task_diagnostics",
        session_id=session.session_id,
        agent=session.agent,
        message="fixture",
        cwd=session.cwd,
    )
    result = await adapter.run_turn(session, task)

    assert result.stop_reason == "end_turn" and not result.error
    assert result.text == response
    assert result.observed_permission_mode == (None if scenario == "no_init" else "request-review")
    assert result.agy_shell_sandbox.state == "requested"
    assert result.agy_shell_sandbox.actual == ("reported_unavailable" if scenario == "downgrade" else "unknown")
    assert result.agy_shell_sandbox.notices == notices
    assert len(result.warnings) == len(expected) + int(scenario == "tool_failure")
    assert all(
        fragment in warning for fragment, warning in zip(expected, result.warnings[: len(expected)], strict=True)
    )
    if scenario == "tool_failure":
        assert "run_command: [redacted]" in result.warnings[-1]
    assert diagnostic_marker not in str(result.warnings)
    assert diagnostic_marker not in transcript_path(session.session_id, tmp_path).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("extra_args", "issue"),
    [
        (["--mode=auto"], "--mode conflicts"),
        (["--mode", "plan"], "--mode conflicts"),
        (["--sandbox=false"], "--sandbox conflicts"),
        (["--dangerously-skip-permissions"], "conflicts with --dangerously"),
        (["--settings", '{"toolPermission":"strict"}'], "conflicts with toolPermission"),
        (["--settings", '{"enableTerminalSandbox":false}'], "disables the requested terminal sandbox"),
        (["--settings", '{"agentMode":"auto"}'], "conflicts with agentMode"),
        (["--settings", "{}", "--settings={}"], "single --settings"),
        (["--settings", '{"permissions":{"deny":[],"deny":["command(*)"]}}'], "unique keys"),
        (["--project", "fixture-other-project"], "select the local project"),
        (["--remote-agent"], "select the local project"),
    ],
)
def test_agy_shell_rejects_conflicting_settings_and_native_flags(tmp_path, monkeypatch, extra_args, issue):
    adapter = _agy_adapter(tmp_path, monkeypatch)
    adapter.agent.agy_mode = "accept-edits"
    adapter.agent.agy_shell_sandbox = True
    monkeypatch.setattr("agent_bridge.adapters.antigravity.resolve_command", lambda *a: ["agy", *extra_args])
    session = Session(session_id="sess_shell", agent="antigravity", cwd=str(tmp_path))
    task = Task(
        task_id="task_shell", session_id=session.session_id, agent=session.agent, message="fixture", cwd=session.cwd
    )
    with pytest.raises(AgyShellConfigError, match=issue):
        adapter._build_cmd(session, task)


@pytest.mark.parametrize("native_id", [None, "fixture-native"])
@pytest.mark.parametrize("permission", ["request-review", "strict"])
@pytest.mark.parametrize("source", ["profile", "inline", "file"])
async def test_agy_shell_preserves_conflicting_approval_before_prompt_logging(
    tmp_path, monkeypatch, native_id, permission, source
):
    adapter = _agy_adapter(tmp_path, monkeypatch)
    adapter.agent.agy_mode = "accept-edits"
    adapter.agent.agy_shell_sandbox = True
    profile = tmp_path / "profile"
    settings = (
        profile / ".gemini" / "antigravity-cli" / "settings.json"
        if source == "profile"
        else tmp_path / "agy-settings.json"
    )
    settings.parent.mkdir(parents=True, exist_ok=True)
    original = json.dumps({"toolPermission": permission, "permissions": {"deny": ["command(*)"]}}).encode()
    if source != "inline":
        settings.write_bytes(original)
    extra = {
        "profile": [],
        "inline": ["--settings", original.decode()],
        "file": ["--settings", settings.name],
    }[source]
    monkeypatch.setattr("agent_bridge.adapters.antigravity.resolve_command", lambda *a: ["agy", *extra])
    monkeypatch.setattr(
        "agent_bridge.adapters.antigravity.build_worker_env",
        lambda *args, **kwargs: {"HOME": str(profile), "USERPROFILE": str(profile)},
    )

    def forbidden(*args, **kwargs):
        pytest.fail("AGY tried to start despite an incompatible explicit approval policy")

    monkeypatch.setattr("agent_bridge.adapters.antigravity.asyncio.create_subprocess_exec", forbidden)
    session = Session(session_id="sess_shell", agent="antigravity", cwd=str(tmp_path), native_session_id=native_id)
    task = Task(
        task_id="task_shell", session_id=session.session_id, agent=session.agent, message="fixture", cwd=session.cwd
    )
    issue = {
        "profile": f"{permission} approval",
        "inline": "conflicts with toolPermission",
        "file": "conflicts with toolPermission",
    }[source]
    with pytest.raises(AgyShellConfigError, match=issue) as rejected:
        await adapter.run_turn(session, task)
    assert rejected.value.failure.kind == "agy_shell_sandbox_conflict"
    assert rejected.value.failure.prompt_may_have_been_sent is False
    assert session.native_session_id == native_id
    if source != "inline":
        assert settings.read_bytes() == original
    assert not transcript_path(session.session_id, tmp_path).exists()


@pytest.mark.parametrize("field, value", [("agy_shell_sandbox", '"false"'), ("agy_require_sandbox", "true")])
def test_agy_shell_config_rejects_malformed_or_retired_opt_in(tmp_path, field, value):
    (tmp_path / "agents.toml").write_text(
        f"[agents.antigravity]\n{field} = {value}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match=field):
        load_config(tmp_path)


@pytest.mark.parametrize("setting_source", ["default", "inline", "file"])
def test_agy_shell_builds_matching_fresh_and_resume_argv_and_preserves_settings(tmp_path, monkeypatch, setting_source):
    adapter = _agy_adapter(tmp_path, monkeypatch)
    adapter.agent.agy_mode = "accept-edits"
    adapter.agent.agy_shell_sandbox = True
    rules = {"deny": ["command(git push)"], "ask": ["command(git fetch)"], "allow": ["write_file(/fixture-cache)"]}
    custom = {"permissions": rules, "showThinking": True}
    expected = {"toolPermission": "proceed-in-sandbox"}
    settings_file = tmp_path / "agy-settings.json"
    extra = []
    if setting_source == "inline":
        extra = ["--settings=" + json.dumps(custom), "--sandbox", "--mode=accept-edits"]
        expected.update(custom)
    elif setting_source == "file":
        expected.update(custom)
        settings_file.write_text(json.dumps(expected, indent=2), encoding="utf-8")
        extra = ["--settings", settings_file.name]
        original = settings_file.read_bytes()
    monkeypatch.setattr("agent_bridge.adapters.antigravity.resolve_command", lambda *a: ["agy", *extra])
    session = Session(session_id="sess_shell", agent="antigravity", cwd=str(tmp_path))
    task = Task(
        task_id="task_shell", session_id=session.session_id, agent=session.agent, message="fixture", cwd=session.cwd
    )
    first = adapter._build_cmd(session, task)
    assert "--new-project" in first and "--conversation" not in first
    session.native_session_id = "fixture-native"
    resumed = adapter._build_cmd(session, task)
    assert resumed[resumed.index("--conversation") + 1] == "fixture-native"
    assert "--new-project" not in resumed and "--project" not in resumed
    for argv in (first, resumed):
        assert argv.count("--settings") == argv.count("--sandbox") == argv.count("--mode") == 1
        assert argv.index("--sandbox") < argv.index("-p")
        assert argv[argv.index("--mode") + 1] == "accept-edits"
        assert argv[argv.index("--add-dir") + 1] == str(tmp_path)
        assert "--dangerously-skip-permissions" not in argv
        setting = argv[argv.index("--settings") + 1]
        if setting_source == "file":
            assert setting == settings_file.name and settings_file.read_bytes() == original
        else:
            assert json.loads(setting) == expected
    if setting_source == "file":
        settings_file.write_text(json.dumps(custom), encoding="utf-8")
        with pytest.raises(AgyShellConfigError, match="in the supplied AGY --settings file"):
            adapter._build_cmd(session, task)
        assert json.loads(settings_file.read_text(encoding="utf-8")) == custom


@pytest.mark.parametrize("permission_mode", ["proceed-in-sandbox", "request-review"])
@pytest.mark.parametrize("profile_permission", [None, "proceed-in-sandbox"])
@pytest.mark.parametrize("native_id", [None, "fixture-native"])
async def test_agy_managed_shell_observes_reported_approval_without_claiming_isolation(
    tmp_path, monkeypatch, permission_mode, profile_permission, native_id
):
    adapter = _agy_adapter(tmp_path, monkeypatch)
    adapter.agent.agy_mode = "accept-edits"
    adapter.agent.agy_shell_sandbox = True
    script = tmp_path / "shell.py"
    script.write_text(
        "import json, sys\n"
        "settings = json.loads(sys.argv[sys.argv.index('--settings') + 1])\n"
        "assert settings['toolPermission'] == 'proceed-in-sandbox'\n"
        "sys.stdin.readline()\n"
        f"print(json.dumps({{'event':'init','init':{{'permission_mode':{permission_mode!r}}}}}))\n"
        "print(json.dumps({'event':'result','result':{'status':'SUCCESS','response':'fixture complete'}}))\n",
        encoding="utf-8",
    )
    original = '{"permissions":{"deny":["command(secret-fixture-label)"]}}'
    monkeypatch.setattr(
        "agent_bridge.adapters.antigravity.resolve_command",
        lambda *a: [sys.executable, str(script), "--settings", original],
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    settings = tmp_path / ".gemini" / "antigravity-cli" / "settings.json"
    settings.parent.mkdir(parents=True)
    profile = {"permissions": {"ask": ["command(git fetch)"]}}
    if profile_permission is not None:
        profile["toolPermission"] = profile_permission
    profile_bytes = json.dumps(profile).encode()
    settings.write_bytes(profile_bytes)
    session = Session(session_id="sess_shell", agent="antigravity", cwd=str(tmp_path), native_session_id=native_id)
    task = Task(
        task_id="task_shell", session_id=session.session_id, agent=session.agent, message="fixture", cwd=session.cwd
    )
    result = await adapter.run_turn(session, task)
    assert result.error is None and result.stop_reason == "end_turn"
    assert result.agy_shell_sandbox.state == "requested"
    assert result.agy_shell_sandbox.actual == "unknown"
    assert result.agy_shell_sandbox.requested_tool_permission == "proceed-in-sandbox"
    assert result.agy_shell_sandbox.notices == (
        [] if permission_mode == "proceed-in-sandbox" else ["permission_mode_changed"]
    )
    assert "secret-fixture-label" not in transcript_path(session.session_id, tmp_path).read_text(encoding="utf-8")
    assert settings.read_bytes() == profile_bytes


def test_agy_build_cmd_distinguishes_xhigh_max_off_and_none(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "agent_bridge.adapters.antigravity.resolve_command",
        lambda command, fallbacks=None: ["agy"],
    )
    monkeypatch.setattr("agent_bridge.adapters.antigravity.agy_projects_dir", lambda: tmp_path / "projects")
    adapter = AgyAdapter(
        AgentConfig(name="antigravity", protocol="agy", command=["agy"]),
        tmp_path,
    )

    session_xhigh = Session(session_id="sess_x", agent="antigravity", cwd=str(tmp_path), effort="xhigh")
    task_followup = Task(task_id="task_f", session_id="sess_x", agent="antigravity", message="m", cwd=str(tmp_path))
    cmd_xhigh = adapter._build_cmd(session_xhigh, task_followup)
    assert cmd_xhigh.index("--effort") < cmd_xhigh.index("-p")
    assert cmd_xhigh[cmd_xhigh.index("--effort") + 1] == "xhigh"

    task_max = Task(
        task_id="task_m",
        session_id="sess_x",
        agent="antigravity",
        message="m",
        cwd=str(tmp_path),
        effort="max",
    )
    cmd_max = adapter._build_cmd(session_xhigh, task_max)
    assert cmd_max[cmd_max.index("--effort") + 1] == "max"

    task_off = Task(
        task_id="task_o",
        session_id="sess_x",
        agent="antigravity",
        message="m",
        cwd=str(tmp_path),
        effort="off",
    )
    cmd_off = adapter._build_cmd(Session(session_id="sess_o", agent="antigravity", cwd=str(tmp_path)), task_off)
    assert cmd_off[cmd_off.index("--effort") + 1] == "low"

    task_none = Task(task_id="task_n", session_id="sess_n", agent="antigravity", message="m", cwd=str(tmp_path))
    cmd_none = adapter._build_cmd(Session(session_id="sess_n", agent="antigravity", cwd=str(tmp_path)), task_none)
    assert "--effort" not in cmd_none


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "effort"),
    [
        ("gemini-4-hydrogen", "xhigh"),
        ("gemini-4-neon-high", None),
        ("gemini-4-neon-xhigh", None),
        ("gemini-pro-orchestrator-neon", None),
    ],
)
async def test_agy_fresh_turn_passes_exact_selection_to_subprocess(tmp_path, monkeypatch, model, effort):
    captured = tmp_path / "argv.json"
    script = tmp_path / "stub_agy.py"
    script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "sys.stdin.readline()\n"
        f"Path({str(captured)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
        "print(json.dumps({'event':'result','result':{'conversation_id':'c-xhigh','status':'SUCCESS','response':'ok'}}))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "agent_bridge.adapters.antigravity.resolve_command",
        lambda command, fallbacks=None: [sys.executable, str(script)],
    )
    monkeypatch.setattr("agent_bridge.adapters.antigravity.agy_projects_dir", lambda: tmp_path / "projects")
    adapter = AgyAdapter(
        AgentConfig(name="antigravity", protocol="agy", command=["agy"]),
        tmp_path,
    )
    session = Session(
        session_id="sess_run_x",
        agent="antigravity",
        cwd=str(tmp_path),
        model=model,
        effort=effort,
    )
    task = Task(
        task_id="task_run_x",
        session_id=session.session_id,
        agent="antigravity",
        message="hi",
        cwd=str(tmp_path),
        model=model,
        effort=effort,
    )
    result = await adapter.run_turn(session, task)
    assert result.stop_reason == "end_turn"
    argv = json.loads(captured.read_text(encoding="utf-8"))
    assert argv.count("--model") == 1
    assert argv[argv.index("--model") + 1] == model
    assert argv.index("--model") < argv.index("-p")
    assert "--conversation" not in argv
    if effort is None:
        assert "--effort" not in argv
    else:
        assert argv[argv.index("--effort") + 1] == effort
        assert argv.index("--effort") < argv.index("-p")
