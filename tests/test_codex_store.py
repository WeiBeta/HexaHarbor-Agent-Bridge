"""Offline policy, native handle and actual launch-site tests. Never execute Codex."""

from __future__ import annotations

import asyncio
import ctypes as c
import os
import sys
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_bridge import codex_exec, codex_store, probes, quota_codex
from agent_bridge import codex_store_win32 as native
from agent_bridge.adapters import codex as adapter
from agent_bridge.config import AgentConfig, EnvConfig, load_config
from agent_bridge.models import Session, Task

_FAMILY = "OpenAI.Codex_2p2nqsd0c76g0"
_PACKAGE = _FAMILY.replace("_", "_1.2.3.4_x64__")
_WINDOWS = pytest.mark.skipif(sys.platform != "win32", reason="Windows SDK")


@pytest.mark.parametrize(
    "heads",
    [
        [],
        [(_PACKAGE, 0), (_PACKAGE.replace("1.2.3.4", "1.2.3.5"), 0)],
        [(_PACKAGE, 2)],  # resource
        [(_PACKAGE, 0x10000)],  # development
        [(_PACKAGE, 4)],  # bundle
        [(_PACKAGE.replace("x64", "neutral_split.scale-100"), 0)],
        [(_PACKAGE.replace("x64", "arm64"), 0)],
        [(_PACKAGE + "x", 0)],
        [(_PACKAGE.replace("Codex", "Other"), 0)],
    ],
)
def test_does_not_guess_a_package(monkeypatch, heads):
    monkeypatch.setattr(native, "registered_heads", lambda family: heads)
    monkeypatch.setattr(native, "store_root", lambda _: pytest.fail("untrusted registration reached path lookup"))
    with pytest.raises(ValueError, match="main package"):
        codex_store._registered_image()


@pytest.mark.parametrize(
    "prefix",
    ["relative", r"\\server\share\WindowsApps", r"C:\other", r"C:\..\WindowsApps", r"\\?\C:\WindowsApps"],
)
def test_registered_path_is_not_a_search_root(monkeypatch, prefix):
    monkeypatch.setattr(native, "registered_heads", lambda family: [(_PACKAGE, 0)])
    monkeypatch.setattr(native, "store_root", lambda _: PureWindowsPath(prefix) / _PACKAGE)
    with pytest.raises(ValueError, match="installation root"):
        codex_store._registered_image()


def test_fixed_location_and_family(monkeypatch):
    def registered(family):
        assert family == _FAMILY
        return [(_PACKAGE, 0)]

    def package_path(name):
        assert name == _PACKAGE
        return PureWindowsPath("D:/WindowsApps") / name

    monkeypatch.setattr(native, "registered_heads", registered)
    monkeypatch.setattr(native, "store_root", package_path)
    assert codex_store._registered_image() == package_path(_PACKAGE) / "app/resources/codex.exe"
    monkeypatch.setattr(native, "store_root", lambda _: PureWindowsPath("D:/WindowsApps") / (_PACKAGE + ".extra"))
    with pytest.raises(ValueError, match="installation root"):
        codex_store._registered_image()


def test_registration_filter_and_origin_are_not_guesses(monkeypatch):
    def resource_filter(family, flags, count, names, length, buf, props):
        assert flags == 0x10 and family == _FAMILY  # head only, no PACKAGE_FILTER_RESOURCE
        count._obj.value = 1
        length._obj.value = len(_PACKAGE) + 1
        if names is None:
            return 122
        names[0] = _PACKAGE
        props[0] = 0
        return 0

    def origin(name, result):
        assert name == _PACKAGE
        result._obj.value = 5  # DeveloperSigned
        return 0

    def api(dll, name, *abi):
        return {"FindPackagesByPackageFamily": resource_filter, "GetStagedPackageOrigin": origin}[name]

    monkeypatch.setattr(native, "_api", api)
    assert native.registered_heads(_FAMILY) == [(_PACKAGE, 0)]
    with pytest.raises(ValueError, match="Microsoft Store"):
        native.store_root(_PACKAGE)


@pytest.mark.parametrize("status,certificate", [(1, True), (-1, True), (0, False), (0, True)])
def test_offline_authenticode_requires_verified_leaf_and_closes(monkeypatch, status, certificate):
    actions = []

    def verify(window, action, ptr):
        data = ptr._obj
        assert window == -1 and data.ui == 2 and data.choice == 1 and data.flags & 0x1000
        assert data.info.contents.file == 123 and data.info.contents.path == "codex.exe"
        actions.append(data.action)
        data.state = 17
        return status

    def signer(provider, index, counter, counter_index):
        assert (provider, index, counter, counter_index) == (17, 0, False, 0)
        return 18

    def leaf(primary, index):
        assert (primary, index) == (18, 0)
        return c.pointer(native._ProviderCert(c.sizeof(native._ProviderCert), 19)) if certificate else None

    def wrong_publisher(cert, kind, flags, oid, output, capacity):
        assert cert == 19 and kind == 3 and flags == 0
        output.value = "Other"
        return len(output.value) + 1

    functions = {
        "WinVerifyTrust": verify,
        "WTHelperProvDataFromStateData": lambda state: state,
        "WTHelperGetProvSignerFromChain": signer,
        "WTHelperGetProvCertFromChain": leaf,
        "CertGetNameStringW": wrong_publisher,
    }
    monkeypatch.setattr(native, "_api", lambda dll, name, *_: functions[name])
    expected = "verification failed" if status else "publisher mismatch" if certificate else "unavailable"
    with pytest.raises(ValueError, match=expected):
        native.verify_signature(Path("codex.exe"), 123)
    assert actions == [1, 2]


@_WINDOWS
def test_real_handles_deny_substitution_only_while_pinned(tmp_path):
    exe = tmp_path / "package" / "app" / "resources" / "codex.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"unsigned synthetic")
    codex_store._check_direct_path(exe)
    with native.locked_image(exe) as (handle, identity):
        assert identity[0] and any(identity[1])
        with pytest.raises(ValueError, match="verification failed"):
            native.verify_signature(exe, handle)
        with pytest.raises(OSError):
            exe.rename(exe.with_suffix(".other"))
        with pytest.raises(OSError):
            exe.write_bytes(b"replaced")
        with pytest.raises(OSError):
            exe.parent.rename(exe.parent.with_name("moved"))
        with native.locked_image(exe) as (_, other):
            assert other == identity
    exe.rename(exe.with_suffix(".other"))
    exe.write_bytes(b"unsigned synthetic")
    with native.locked_image(exe) as (_, replaced):
        assert replaced != identity


@_WINDOWS
def test_reparse_point_on_parent_is_refused(tmp_path, monkeypatch):
    exe = tmp_path / "package" / "app" / "resources" / "codex.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"synthetic")
    original = Path.lstat

    def indirect(path):
        if path == exe.parents[1]:
            return SimpleNamespace(st_mode=original(path).st_mode, st_file_attributes=0x400)
        return original(path)

    monkeypatch.setattr(Path, "lstat", indirect)
    with pytest.raises(ValueError, match="indirect"):
        codex_store._check_direct_path(exe)


@pytest.fixture
def package(tmp_path, monkeypatch):
    original = tmp_path / "Store v1" / "codex.exe"
    original.parent.mkdir()
    original.write_bytes(b"v1")
    current = SimpleNamespace(path=original, identity=(9, b"image"), digest=b"v1", held=0, probes=[])

    @contextmanager
    def lock(expected=None):
        if expected is not None and expected != str(current.path):
            raise FileNotFoundError("registration changed; reload Bridge")
        current.held += 1
        try:
            yield current.path, 123, current.identity
        finally:
            current.held -= 1

    def verify(path, handle):
        assert current.held and handle == 123
        return current.digest

    class Probe:
        returncode = 0

        def __init__(self, args, *, executable, **kwargs):
            assert current.held and args[0] == executable == str(current.path)
            current.probes.append(args)
            self.args = args

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def communicate(self, timeout):
            assert not current.held, "probe must release the launch guard after process creation"
            if self.args[1:] == ["--version"]:
                return b"codex-cli synthetic", b""
            assert self.args[1:] == ["exec", "--help"]
            return " ".join([*codex_exec.REQUIRED_EXEC_FLAGS, "--sandbox", "--no-subagents"]).encode(), b""

    monkeypatch.setattr(codex_store, "_locked_image", lock)
    monkeypatch.setattr(codex_store, "_registered_image", lambda: current.path)
    monkeypatch.setattr(codex_store, "_check_direct_path", lambda _: None)
    monkeypatch.setattr(codex_store, "_verify", verify)
    monkeypatch.setattr(codex_exec.subprocess, "Popen", Probe)
    monkeypatch.setattr(codex_exec, "discovered_codex_commands", lambda *args: pytest.fail("discovery attempted"))
    monkeypatch.setattr(codex_exec, "resolve_command", lambda *args, **kwargs: pytest.fail("fallback attempted"))
    monkeypatch.setattr(adapter.CodexAdapter, "_worker_env", lambda _: {})
    monkeypatch.setattr(probes, "build_worker_env", lambda *args, **kwargs: {})
    monkeypatch.setattr(quota_codex, "quota_block_reason", lambda *args: None)
    return current


def _enabled(**overrides):
    settings = dict(name="codex", protocol="codex", command=["stale-launcher"], codex_windows_store=True)
    return AgentConfig.model_validate(settings | overrides)


def test_strict_opt_in_and_independent_homes(package, tmp_path):
    first = tmp_path / "mxc"
    second = tmp_path / "agy"
    for home in (first, second):
        home.mkdir()
        (home / "agents.toml").write_text("[agents.codex]\ncodex_windows_store=true\n", encoding="utf8")
    cfg = load_config(first).get("codex")
    assert cfg.command == [str(package.path)] and cfg.pinned_codex is not None
    assert load_config(tmp_path).get("codex").command == ["codex"]
    for options in (
        {"codex_windows_store": "true"},
        {"name": "other"},
        {"protocol": "acp"},
        {"command": ["codex", "--yolo"]},
        {"fallback_commands": [["fallback"]]},
    ):
        with pytest.raises(ValueError):
            _enabled(**options)
    original = cfg.command.copy()
    package.path = tmp_path / "Store v2" / "codex.exe"
    assert load_config(second).get("codex").command == [str(package.path)]
    assert cfg.command == original
    with pytest.raises(FileNotFoundError, match="reload Bridge"):
        codex_exec.store_command(cfg.pinned_codex)
    assert load_config(first).get("codex").command == [str(package.path)]
    assert not package.probes and not package.held


@pytest.mark.parametrize("change", ["path", "id", "content", "signed", "config"])
def test_refuse_replacement_even_when_capability_is_cached(package, monkeypatch, change):
    cfg = _enabled()
    assert probes.command_exists(cfg)
    assert len(package.probes) == 2
    if change == "path":
        package.path = package.path.with_name("other.exe")
    elif change == "id":
        package.identity = (9, b"replacement")
    elif change == "content":
        package.digest = b"v2"
    elif change == "signed":

        def reject(*args):
            raise FileNotFoundError("signer untrusted; reload Bridge")

        monkeypatch.setattr(codex_store, "_verify", reject)
    else:
        cfg.command = ["other"]
    assert not probes.command_exists(cfg, env={"CODEX_CLI_PATH": "alternative.exe"})
    assert len(package.probes) == 2 and not package.held


def test_legacy_mode_still_resolves_the_configured_command(monkeypatch, tmp_path):
    cfg = AgentConfig(name="codex", protocol="codex", command=["wrapper", "fixed"], fallback_commands=[["fallback"]])
    monkeypatch.setattr(codex_store.StoreCodex, "bind", lambda: pytest.fail("not opted in"))
    captured = []

    def resolve(command, fallbacks, *, env):
        captured.append((command, fallbacks, env))
        return command

    monkeypatch.setattr(adapter, "resolve_codex_command", resolve)
    assert adapter.CodexAdapter(cfg, tmp_path)._base_cmd({"A": "B"}) == cfg.command
    assert captured == [(["wrapper", "fixed"], [["fallback"]], {"A": "B"})]


@pytest.mark.asyncio
async def test_version_and_quota_use_the_pin_after_async_resolution(package, monkeypatch):
    cfg = _enabled()
    calls = []

    async def spawn(*args, **kwargs):
        assert package.held and args[0] == str(package.path)
        calls.append(args)
        if args[1] == "app-server":
            raise RuntimeError("synthetic quota reached")
        return SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"codex-cli 0.1.0", b"")))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    row = await probes.probe_agent(cfg)
    assert row["available"] and not package.held
    with pytest.raises(RuntimeError, match="synthetic quota reached"):
        await quota_codex.fetch_codex_quota(cfg, {})
    assert calls == [(cfg.command[0], "--version"), (cfg.command[0], "app-server")]
    package.identity = (10, b"replacement")
    assert not (await probes.probe_agent(cfg))["available"]
    with pytest.raises(FileNotFoundError, match="reload Bridge"):
        await quota_codex.fetch_codex_quota(cfg, {})
    assert len(calls) == 2 and not package.held


@pytest.mark.asyncio
async def test_probe_detects_change_between_resolution_and_version(package, monkeypatch):
    cfg = _enabled()
    original = probes.store_command

    def switch(binding):
        found = original(binding)
        package.digest = b"other"
        return found

    monkeypatch.setattr(probes, "store_command", switch)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(side_effect=AssertionError("unexpected spawn")))
    row = await probes.probe_agent(cfg)
    assert not row["available"] and "reload Bridge" in row["detail"] and not package.held


@pytest.mark.asyncio
async def test_dispatch_resume_readonly_and_replacement_at_spawn(package, tmp_path, monkeypatch):
    cfg = _enabled()
    worker = adapter.CodexAdapter(cfg, tmp_path)
    session = Session(session_id="s", agent="codex", cwd=str(tmp_path))
    calls = []

    async def spawn(*args, **kwargs):
        assert package.held
        calls.append(args)
        raise ValueError("synthetic spawn")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    for index, readonly in enumerate((False, True)):
        if index:
            session.native_session_id = "12345678-9abc-7def-8123-010000000000"
        task = Task(
            task_id="example", session_id="s", agent="codex", cwd=str(tmp_path), message="offline", readonly=readonly
        )
        with pytest.raises(ValueError, match="synthetic spawn"):
            await worker.run_turn(session, task)
    assert calls[0][:2] == (cfg.command[0], "exec") and "--approve-for-me" in calls[0]
    assert "--no-subagents" in calls[0] and calls[1][-3:] == ("resume", session.native_session_id, "-")
    assert "--sandbox" in calls[1] and "read-only" in calls[1]
    assert len(package.probes) == 2 and not package.held

    def replace(*args):
        package.identity = (9, b"other")

    monkeypatch.setattr(adapter, "append_event", replace)
    with pytest.raises(FileNotFoundError, match="reload Bridge"):
        await worker.run_turn(session, task)
    assert len(calls) == 2 and not package.held


@pytest.mark.asyncio
async def test_concurrent_uses_and_release_on_cancel(package, monkeypatch):
    cfg = _enabled()
    exe = cfg.command[0]
    entered = asyncio.Event()
    leave = asyncio.Event()

    async def hold():
        async with codex_store.launch_guard(cfg.pinned_codex, exe):
            entered.set()
            await leave.wait()

    task = asyncio.create_task(hold())
    await entered.wait()
    async with codex_store.launch_guard(cfg.pinned_codex, exe):
        assert package.held == 2
    assert package.held == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not package.held
    async with codex_store.launch_guard(cfg.pinned_codex, exe):
        assert package.held == 1


@_WINDOWS
@pytest.mark.asyncio
async def test_four_controlled_slots_keep_homes_gateway_and_no_probe(package, tmp_path, monkeypatch):
    bridge = tmp_path / "bridge"
    codex = tmp_path / "codex"
    slots = [tmp_path / f"slot-{i}" for i in range(4)]
    for root in (bridge, codex, *slots):
        root.mkdir()
    gateway = codex / "gateway.toml"
    gateway.write_text('openai_base_url="http://127.0.0.1:8123/v1"\n', encoding="utf-8")
    monkeypatch.setenv("AGENT_BRIDGE_HOME", str(bridge))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    monkeypatch.delenv("AGENT_BRIDGE_PARENT_CONTEXT", raising=False)
    cfg = _enabled(codex_gateway_passthrough=True, codex_gateway_path=gateway)
    scope = adapter.MxcWriteRoot(*slots)
    worker = adapter.CodexAdapter(cfg, bridge, EnvConfig(discover_proxy=False), mxc_write=True, mxc_root=scope)
    parent_home = tmp_path / "untrusted-parent-home"
    parent_sqlite = tmp_path / "untrusted-parent-sqlite"
    monkeypatch.setenv("CODEX_HOME", str(parent_home))
    monkeypatch.setenv("CODEX_SQLITE_HOME", str(parent_sqlite))
    monkeypatch.setattr(
        worker,
        "_worker_env",
        lambda: {
            "AGENT_BRIDGE_PARENT_CONTEXT": "worker",
            "CODEX_HOME": str(parent_home),
            "codex_home": str(parent_home),
            "CODEX_SQLITE_HOME": str(parent_sqlite),
            "codex_sqlite_home": str(parent_sqlite),
        },
    )
    scope.verify_startup()
    calls = []

    async def spawn(*cmd, **kwargs):
        assert package.held
        calls.append(cmd)
        assert cmd[:2] == (cfg.command[0], "exec")
        assert "workspace-write" in cmd and 'approval_policy="never"' in cmd and 'windows.sandbox="mxc"' in cmd
        assert "openai_base_url=" in " ".join(cmd)
        worker_env = kwargs["env"]
        assert worker_env["CODEX_HOME"] == worker_env["CODEX_SQLITE_HOME"] == str(codex)
        assert "codex_home" not in worker_env and "codex_sqlite_home" not in worker_env
        assert Path(worker_env["TEMP"]).parent == Path(kwargs["cwd"])
        raise ValueError("synthetic controlled spawn")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    for index, root in enumerate(slots):
        session = Session(session_id=f"s{index}", agent="codex", cwd=str(root))
        task = Task(task_id=f"t{index}", session_id=session.session_id, agent="codex", cwd=str(root), message="offline")
        with pytest.raises(ValueError, match="synthetic controlled spawn"):
            await worker.run_turn(session, task)
        assert not list(root.glob(".bridge-tmp-*"))
    assert len(calls) == 4 and not package.probes and not package.held
    assert os.environ["CODEX_HOME"] == str(parent_home)
    assert os.environ["CODEX_SQLITE_HOME"] == str(parent_sqlite)
    original = cfg.pinned_codex.verify

    def change_gateway():
        original()
        gateway.write_text('openai_base_url="http://127.0.0.1:48000/v1"\n', encoding="utf8")

    monkeypatch.setattr(cfg.pinned_codex, "verify", change_gateway)
    with pytest.raises(ValueError, match="MXC launcher changed"):
        await worker.run_turn(session, task)
    assert not list(root.glob(".bridge-tmp-*"))
    package.identity = (9, b"new")
    with pytest.raises(FileNotFoundError, match="reload Bridge"):
        await worker.run_turn(session, task)
    assert len(calls) == 4 and not package.held


def test_invalid_capability_does_not_fall_back_to_cached_cli(package, monkeypatch):
    cfg = _enabled()
    monkeypatch.setattr(codex_exec, "_store_probe", lambda *_: "codex-cli incomplete")
    monkeypatch.setattr(codex_exec, "_capability_cache", {codex_exec._identity(package.path): None})
    assert not probes.command_exists(cfg)
    assert cfg.pinned_codex.flags is None and not package.held


def test_non_windows_opt_in_fails_without_using_a_launcher(monkeypatch):
    monkeypatch.setattr(codex_store, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(native, "registered_heads", lambda _: pytest.fail("Windows package API reached"))
    with pytest.raises(FileNotFoundError, match="requires Windows"):
        _enabled()


@_WINDOWS
def test_invalid_signature_or_registration_drift_rejects_at_cold_start(tmp_path, monkeypatch):
    path = tmp_path / "package" / "app" / "resources" / "codex.exe"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"synthetic")
    monkeypatch.setattr(codex_store, "_registered_image", lambda: path)
    with pytest.raises(FileNotFoundError, match="verification failed"):
        _enabled()
    roots = iter((path, path.with_name("other.exe")))
    monkeypatch.setattr(codex_store, "_registered_image", lambda: next(roots))
    monkeypatch.setattr(native, "verify_signature", lambda *args: None)
    with pytest.raises(FileNotFoundError, match="registration changed"):
        _enabled()


@pytest.mark.asyncio
async def test_quota_change_between_command_check_and_rpc(package, monkeypatch):
    cfg = _enabled()
    original = quota_codex.store_command

    def switch(binding):
        command = original(binding)
        package.identity = (99, b"other")
        return command

    monkeypatch.setattr(quota_codex, "store_command", switch)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(side_effect=AssertionError("unexpected RPC")))
    with pytest.raises(FileNotFoundError, match="reload Bridge"):
        await quota_codex.fetch_codex_quota(cfg, {})
    assert not package.held


def test_disabled_route_uses_exact_legacy_priority_without_registration(tmp_path, monkeypatch):
    cfg = AgentConfig(name="codex", protocol="codex", command=["missing"], codex_windows_store=False)
    pinned = tmp_path / "explicit.exe"
    pinned.write_bytes(b"synthetic")
    monkeypatch.setattr(codex_store, "_locked_image", lambda: pytest.fail("not enabled"))
    monkeypatch.setattr(codex_exec, "desktop_codex_binaries", lambda *_: [])
    monkeypatch.setattr(codex_exec, "codex_command_problem", lambda _: None)
    command = adapter.CodexAdapter(cfg, tmp_path)._base_cmd({"CODEX_CLI_PATH": str(pinned)})
    assert command == [str(pinned.resolve())]


def test_recheck_between_version_and_exec_help(package, monkeypatch):
    cfg = _enabled()
    original = codex_exec.subprocess.Popen

    class UpgradingProbe(original):
        def communicate(self, timeout):
            out = super().communicate(timeout)
            package.identity = (9, b"updated")
            return out

    monkeypatch.setattr(codex_exec.subprocess, "Popen", UpgradingProbe)
    assert not probes.command_exists(cfg)
    assert package.probes == [[cfg.command[0], "--version"]] and not package.held
    assert cfg.pinned_codex.flags is None
    package.identity = cfg.pinned_codex.image.identity  # no reuse after an observed failure
    assert not probes.command_exists(cfg)


@pytest.mark.asyncio
async def test_version_retry_only_for_unchanged_image(package, monkeypatch):
    cfg = _enabled()
    attempts = []

    async def spawn(path, flag, **kwargs):
        attempts.append((path, flag))
        assert kwargs["executable"] == path and package.held
        package.digest = b"changed"
        return SimpleNamespace(returncode=1, communicate=AsyncMock(return_value=(b"", b"")))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    row = await probes.probe_agent(cfg)
    assert not row["available"] and "reload Bridge" in row["detail"]
    assert attempts == [(cfg.command[0], "--version")]


@pytest.mark.asyncio
async def test_store_change_does_not_kill_or_redirect_inflight_worker(package, tmp_path, monkeypatch):
    cfg = _enabled()
    worker = adapter.CodexAdapter(cfg, tmp_path)
    running = asyncio.Event()
    stream = asyncio.StreamReader()
    identity = "12345678-9abc-7def-8123-010000000000"

    async def spawn(*args, **kwargs):
        assert package.held and kwargs["executable"] == args[0] == str(package.path)
        running.set()
        return SimpleNamespace(
            pid=0, stdin=None, stdout=stream, stderr=None, returncode=0, wait=AsyncMock(return_value=0)
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    session = Session(session_id="old", agent="codex", cwd=str(tmp_path))
    task = Task(task_id="old", session_id="old", agent="codex", message="synthetic", cwd=str(tmp_path))
    active = asyncio.create_task(worker.run_turn(session, task))
    await asyncio.wait_for(running.wait(), timeout=5)
    assert not package.held
    try:
        package.identity = (9, b"next")
        assert not await asyncio.to_thread(probes.command_exists, cfg)
        assert not active.done()
    finally:
        stream.feed_data(
            (
                f'{{"type":"thread.started","thread_id":"{identity}"}}\n'
                '{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}\n'
                '{"type":"turn.completed"}\n'
            ).encode()
        )
        stream.feed_eof()
    outcome = await active
    assert outcome.stop_reason == "end_turn" and outcome.native_session_id == identity
    assert not worker._procs and not package.held


@pytest.mark.asyncio
async def test_cancelled_before_spawn_releases_both_handle_scopes(package, monkeypatch):
    import threading

    cfg = _enabled()
    opened = threading.Event()
    finish = threading.Event()
    done = threading.Event()

    def verify(path, handle):
        opened.set()
        assert finish.wait(5)
        return package.digest

    original = cfg.pinned_codex.verify

    def worker():
        try:
            original()
        finally:
            done.set()

    monkeypatch.setattr(codex_store, "_verify", verify)
    monkeypatch.setattr(cfg.pinned_codex, "verify", worker)

    async def launch():
        async with codex_store.launch_guard(cfg.pinned_codex, cfg.command[0]):
            pytest.fail("cancelled launch")

    request = asyncio.create_task(launch())
    try:
        assert await asyncio.to_thread(opened.wait, 3) and package.held == 2
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert package.held == 1
    finally:
        finish.set()
        assert await asyncio.to_thread(done.wait, 3)
    assert not package.held


@_WINDOWS
def test_same_path_replacement_same_size_timestamp_and_signed_bytes(tmp_path, monkeypatch):
    import os

    path = tmp_path / "package" / "app" / "resources" / "codex.exe"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"original")
    monkeypatch.setattr(codex_store, "_registered_image", lambda: path)
    monkeypatch.setattr(native, "verify_signature", lambda *args: None)
    cfg = _enabled()
    original = path.stat()
    path.rename(path.with_suffix(".old"))
    path.write_bytes(b"original")
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    with pytest.raises(FileNotFoundError, match="reload Bridge"):
        cfg.pinned_codex.verify()
    fresh = _enabled()
    assert fresh.pinned_codex.image.identity != cfg.pinned_codex.image.identity
    path.write_bytes(b"modified")
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    with pytest.raises(FileNotFoundError, match="reload Bridge"):
        fresh.pinned_codex.verify()


def test_nonstore_cache_flags_cannot_satisfy_worker_after_update(package, monkeypatch, tmp_path):
    cfg = _enabled()
    key = codex_exec._identity(package.path)
    monkeypatch.setattr(codex_exec, "_exec_flags", {key: frozenset({"--sandbox"})})
    monkeypatch.setattr(codex_exec, "_store_probe", lambda *_: "codex " + " ".join(codex_exec.REQUIRED_EXEC_FLAGS))
    worker = adapter.CodexAdapter(cfg, tmp_path)
    session = Session(session_id="s", agent="codex", cwd=str(tmp_path))
    task = Task(task_id="ticket", session_id="s", agent="codex", message="offline", cwd=str(tmp_path), readonly=True)
    with pytest.raises(ValueError, match="readonly"):
        worker._build_cmd(session, task, {})
    assert not package.held


@pytest.mark.asyncio
async def test_change_after_final_thread_check_stops_before_createprocess(package, monkeypatch):
    cfg = _enabled()
    verify = cfg.pinned_codex.verify

    def switch():
        verify()
        package.path = package.path.with_name("replacement.exe")

    monkeypatch.setattr(cfg.pinned_codex, "verify", switch)
    with pytest.raises(FileNotFoundError, match="reload Bridge"):
        async with codex_store.launch_guard(cfg.pinned_codex, cfg.command[0]):
            pytest.fail("changed registration reached spawn")
    assert not package.held
