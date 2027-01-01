from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
import time
from types import SimpleNamespace

import pytest

from agent_bridge import codex_exec, dashboard_service, probes, quota_codex, quota_grok
from agent_bridge.adapters.codex import _controlled_command
from agent_bridge.config import AgentConfig
from agent_bridge.diagnostics import BoundedOutput


def test_bounded_capture_keeps_first_and_tail_and_redacts(caplog):
    capture = BoundedOutput(96)
    capture.feed(b"first error\napi_key=fixture-private\n")
    for _ in range(10000):
        capture.feed(b"middle payload\n")
    capture.feed(b"last error\n")
    assert len(capture.data) == 96 and capture.clipped
    capture.log_stderr(logging.getLogger(__name__), "probe", failed=True)
    assert "truncated=True" in caplog.text
    assert "first error" in caplog.text and "last error" in caplog.text
    assert "fixture-private" not in caplog.text


def test_store_probe_reaps_direct_child_without_waiting_for_inherited_pipes(tmp_path, monkeypatch, caplog):
    # The fixture descendant deliberately holds both pipes after its parent
    # is killed. It exits on its own and writes a local completion marker.
    ready = tmp_path / "ready"
    exited = tmp_path / "released-pipes"
    descendant = (
        f"import time; from pathlib import Path; Path({str(ready)!r}).touch(); "
        f"time.sleep(2); Path({str(exited)!r}).touch()"
    )
    parent = (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-I', '-B', '-c', {descendant!r}], stdin=subprocess.DEVNULL); "
        "time.sleep(20)"
    )
    binding = SimpleNamespace(executable=sys.executable, guard=lambda _: contextlib.nullcontext())
    monkeypatch.setattr(codex_exec, "_HELP_TIMEOUT_SEC", 0.55)
    monkeypatch.setattr(codex_exec, "_HELP_REAP_TIMEOUT_SEC", 0.1)
    started = time.monotonic()
    result = codex_exec._store_probe(binding, "-I", "-B", "-c", parent)
    elapsed = time.monotonic() - started
    try:
        assert ready.is_file() and not exited.is_file()
        assert elapsed < 1.75 and result == ""
        assert "output pipes did not close after termination" in caplog.text
    finally:
        limit = time.monotonic() + 3
        while not exited.is_file() and time.monotonic() < limit:
            time.sleep(0.02)
        assert exited.is_file()


def test_store_probe_still_accepts_stderr_only():
    binding = SimpleNamespace(executable=sys.executable, guard=lambda _: contextlib.nullcontext())
    assert codex_exec._store_probe(
        binding, "-I", "-B", "-c", "import sys; print('codex-cli 1.2.3', file=sys.stderr)"
    ) == ("codex-cli 1.2.3")


def _quiet_env() -> dict[str, str]:
    return {"SYSTEMROOT": os.environ["SYSTEMROOT"]} if "SYSTEMROOT" in os.environ else {}


@pytest.mark.parametrize("probe", ["agy", "grok", "codex"])
async def test_auxiliary_probes_drain_and_redact_stderr(tmp_path, monkeypatch, caplog, probe):
    caplog.set_level(logging.DEBUG)
    prefix = (
        "import json, sys\n"
        "print('initial diagnostic', file=sys.stderr, flush=True)\n"
        "print('Authorization: Bearer fixture-private', file=sys.stderr, flush=True)\n"
        "sys.stderr.write('fixture noise' * 10000 + chr(10))\n"
        "print('tail diagnostic', file=sys.stderr, flush=True)\n"
    )
    scripts = {
        "agy": "print('new-model\\tNew Model')",
        "grok": "print('grok 1.2.3')",
        "codex": (
            "for line in sys.stdin:\n"
            "    payload = json.loads(line)\n"
            "    if 'id' in payload:\n"
            "        print(json.dumps({'id': payload['id'], 'result': {'synthetic': True}}), flush=True)\n"
            "    if payload.get('id') == 2:\n"
            "        break\n"
        ),
    }
    script = tmp_path / "probe_fixture.py"
    # A child uses only the private script and a minimal, non-secret env.
    script.write_text(prefix + scripts[probe], encoding="utf-8")
    original = asyncio.create_subprocess_exec
    children = []

    async def spawn(*_args, **kwargs):
        assert kwargs["stderr"] == asyncio.subprocess.PIPE
        child = await original(sys.executable, "-I", "-B", str(script), **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    if probe == "agy":
        result = await probes._agy_catalog(["synthetic"], _quiet_env())
        assert result["models"] == [{"id": "new-model", "label": "New Model"}]
    elif probe == "grok":
        monkeypatch.setattr(quota_grok, "resolve_command", lambda *_: ["synthetic"])
        config = AgentConfig(name="grok", protocol="grok", command=["synthetic"])
        assert await quota_grok._grok_version(config, _quiet_env()) == "1.2.3"
    else:
        monkeypatch.setattr(quota_codex, "POST_INIT_SETTLE_SEC", 0)
        result = await quota_codex.read_codex_rate_limits(["synthetic"], _quiet_env())
        assert result == {"synthetic": True}
    assert len(children) == 1 and children[0].returncode is not None
    assert "truncated=True" in caplog.text
    assert "initial diagnostic" in caplog.text and "tail diagnostic" in caplog.text
    assert "fixture-private" not in caplog.text


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"fallback_commands": [["private"]]}, "fallback_commands"),
        ({"config_overrides": ["private"]}, "config_overrides"),
        ({"env": {"TOKEN": "private"}}, "agent env"),
        ({"command": []}, "exactly one executable"),
        ({"command": ["private"]}, "absolute path"),
        ({"codex_gateway_passthrough": False}, "codex_gateway_passthrough"),
        ({"codex_gateway_path": None}, "codex_gateway_path"),
        ({"session_meta": {"yolo": True, "other": "private"}}, "session_meta.yolo"),
    ],
)
def test_controlled_validation_names_field_without_its_value(tmp_path, changes, field):
    values = {
        "name": "codex",
        "protocol": "codex",
        "command": [str(tmp_path / "codex.exe")],
        "codex_gateway_passthrough": True,
        "codex_gateway_path": tmp_path / "config.toml",
    }
    assert _controlled_command(AgentConfig.model_validate(values)) == values["command"]
    cfg = AgentConfig.model_validate({**values, **changes})
    with pytest.raises(ValueError) as exc:
        _controlled_command(cfg)
    assert field in str(exc.value) and "private" not in str(exc.value)


def test_restricted_path_falls_back_to_system_powershell(tmp_path, monkeypatch):
    ps = tmp_path / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    ps.parent.mkdir(parents=True)
    ps.write_bytes(b"fixture")
    monkeypatch.setattr(dashboard_service, "os", SimpleNamespace(name="nt", environ={"SystemRoot": str(tmp_path)}))
    monkeypatch.setattr(dashboard_service.shutil, "which", lambda _: None)
    assert dashboard_service._powershell_executable() == str(ps)


def test_tray_start_retains_a_bounded_sanitized_error_tail(tmp_path, monkeypatch, caplog):
    script = tmp_path / "dashboard-tray.ps1"
    script.write_text("# synthetic", encoding="utf-8")
    monkeypatch.setattr(
        dashboard_service,
        "os",
        SimpleNamespace(
            name="nt",
            pipe=os.pipe,
            fdopen=os.fdopen,
            environ={},
        ),
    )
    monkeypatch.setattr(dashboard_service, "_tray_process", lambda _: None)
    monkeypatch.setattr(dashboard_service, "_powershell_executable", lambda: "powershell.exe")
    monkeypatch.setattr(dashboard_service, "bundled_tray_script", lambda: script)
    monkeypatch.setattr(dashboard_service, "resolve_bridge_command", lambda: ("fixture.exe", []))

    def launch(*args, **kwargs):
        kwargs["stderr"].write(
            b"token=fixture-private\n" + b"ignored stdout in diagnostic\n" * 700 + b"HH_TRAY setup -19\n"
        )
        return SimpleNamespace(poll=lambda: 3)

    monkeypatch.setattr(dashboard_service.subprocess, "Popen", launch)
    result = dashboard_service.start_tray(tmp_path)
    assert result["reason"] == "HRESULT=-19"
    assert result["stage"] == "start.setup" and result["exit_code"] == 3
    assert "truncated=True" in caplog.text and "fixture-private" not in caplog.text
