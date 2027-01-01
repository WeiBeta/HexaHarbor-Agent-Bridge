from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_bridge import codex_exec, dashboard_service, diagnostics, probes, quota_codex, quota_grok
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


def test_stderr_redaction_uses_the_clipping_flag_from_the_same_snapshot(monkeypatch, caplog):
    capture = BoundedOutput(64)
    capture.feed(b"api_key=derived-fixture\n")
    redact = diagnostics.redact_diagnostic

    def changed_while_rendering(raw):
        # Interleave another write after snapshot collection, before logging.
        capture.feed(b"x" * 100 + b"\nnext complete line\n")
        return redact(raw)

    monkeypatch.setattr(diagnostics, "redact_diagnostic", changed_while_rendering)
    capture.log_stderr(logging.getLogger(__name__), "probe", failed=True)
    assert capture.clipped
    assert "truncated=False" in caplog.text
    assert "derived-fixture" not in caplog.text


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


@pytest.mark.parametrize("stdout", [b"", b"grok 1.2.3\n" + b"x" * 5000], ids=["empty", "clipped"])
async def test_grok_stderr_never_supplies_a_client_version(monkeypatch, stdout):
    async def spawn(*_args, **_kwargs):
        return SimpleNamespace(returncode=0, wait=_exited)

    async def capture(_proc, out, err):
        out.feed(stdout)
        err.feed(b"warning: grok 9.9.9\n")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(quota_grok, "resolve_command", lambda *_: ["synthetic"])
    monkeypatch.setattr(quota_grok, "capture_probe", capture)
    cfg = AgentConfig(name="grok", protocol="grok", command=["synthetic"])
    assert await quota_grok._grok_version(cfg, {}) is None


async def _exited():
    return 0


async def test_agy_warns_if_a_descendant_keeps_pipes_open_after_parent_exit(monkeypatch, caplog):
    async def spawn(*_args, **_kwargs):
        return SimpleNamespace(returncode=0, wait=_exited)

    async def capture(_proc, _out, err):
        err.feed(b"fixture diagnostic\n")
        raise TimeoutError

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(probes, "capture_probe", capture)
    report = await probes._agy_catalog(["synthetic"], {})
    assert report["status"] == "unknown" and "timed out" in report["reason"]
    assert "timed out" in caplog.text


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


@pytest.mark.parametrize("status_kind", ["valid", "oversized", "directory_stopped", "directory_running"])
def test_tray_start_uses_detached_stdio_and_only_accepts_a_bounded_status(tmp_path, monkeypatch, caplog, status_kind):
    script = tmp_path / "dashboard-tray.ps1"
    script.write_text("# synthetic", encoding="utf-8")
    monkeypatch.setattr(
        dashboard_service,
        "os",
        SimpleNamespace(
            name="nt",
            environ={},
        ),
    )
    observed = []
    monkeypatch.setattr(dashboard_service, "_tray_process", lambda _: observed[-1] if observed else None)
    monkeypatch.setattr(dashboard_service.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(dashboard_service, "_powershell_executable", lambda: "powershell.exe")
    monkeypatch.setattr(dashboard_service, "bundled_tray_script", lambda: script)
    monkeypatch.setattr(dashboard_service, "resolve_bridge_command", lambda: ("fixture.exe", []))

    records = []

    def launch(cmd, **kwargs):
        assert kwargs["stderr"] == kwargs["stdout"] == dashboard_service.subprocess.DEVNULL
        status = Path(cmd[cmd.index("-StartupStatusFile") + 1])
        assert status.is_file()
        records.append(status)
        marker = b"HH_TRAY setup -19\n"
        if status_kind.startswith("directory"):
            status.unlink()
            status.mkdir()
            (status / "fixture-private").write_bytes(marker)
            if os.name == "nt":
                with pytest.raises(ValueError, match="wrong file type"):
                    dashboard_service.read_direct_bytes(status, 64)
            if status_kind == "directory_running":
                observed.append(object())
        elif status_kind == "oversized":
            status.write_bytes(b"token=fixture-private\n" + b"x" * 200 + marker)
        else:
            status.write_bytes(marker)
        return SimpleNamespace(poll=lambda: 3)

    monkeypatch.setattr(dashboard_service.subprocess, "Popen", launch)
    result = dashboard_service.start_tray(tmp_path)
    assert result["stage"] == ("start.setup" if status_kind == "valid" else "start.exit")
    assert result["exit_code"] == 3 and result["running"] is (status_kind == "directory_running")
    if status_kind == "valid":
        assert result["reason"] == "HRESULT=-19"
    assert all(marker not in str(result) + caplog.text for marker in ("fixture-private", str(tmp_path), "ValueError"))
    assert len(records) == 1 and not records[0].parent.exists()
