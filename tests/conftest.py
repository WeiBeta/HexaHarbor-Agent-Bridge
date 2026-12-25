from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import time
from contextlib import suppress
from pathlib import Path

import psutil
import pytest


@pytest.fixture
def bridge_home(tmp_path, monkeypatch):
    home = tmp_path / "bridge-home"
    monkeypatch.setenv("AGENT_BRIDGE_HOME", str(home))
    monkeypatch.setenv("AGENT_BRIDGE_ENABLE_FAKE", "1")
    return home


def _layout_browser_binary() -> str | None:
    candidates = (
        os.getenv("BRIDGE_TEST_CHROMIUM"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("msedge"),
    )
    return next((path for path in candidates if path and Path(path).is_file()), None)


def _debug_json(port: int, path: str):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"{path} returned HTTP {response.status}")
        return json.load(response)
    finally:
        connection.close()


def _remember_layout_processes(process: subprocess.Popen, owned: set[psutil.Process]) -> None:
    if process.poll() is None:
        with suppress(psutil.NoSuchProcess):
            root = psutil.Process(process.pid)
            owned.add(root)
            owned.update(root.children(recursive=True))


def _wait_for_layout_target(process: subprocess.Popen, profile: Path, owned: set[psutil.Process]) -> str:
    marker = profile / "DevToolsActivePort"
    deadline = time.monotonic() + 15
    failure = "no page target"
    while process.poll() is None and time.monotonic() < deadline:
        _remember_layout_processes(process, owned)
        try:
            port_text, browser_path = marker.read_text(encoding="ascii").splitlines()
            port = int(port_text)
            if not 0 < port < 65536 or not browser_path.startswith("/devtools/browser/"):
                raise ValueError("invalid DevTools marker in the test profile")
            prefix = f"ws://127.0.0.1:{port}"
            if _debug_json(port, "/json/version").get("webSocketDebuggerUrl") != prefix + browser_path:
                raise ValueError("DevTools endpoint did not match the test profile")
            for page in _debug_json(port, "/json/list"):
                url = page.get("webSocketDebuggerUrl", "")
                if page.get("type") == "page" and url.startswith(prefix + "/devtools/page/"):
                    return url
        except (OSError, ValueError, http.client.HTTPException) as exc:
            failure = str(exc)
        time.sleep(0.15)
    raise AssertionError(f"Owned Chromium profile did not expose CDP (exit={process.poll()}): {failure}")


def _stop_layout_browser(process: subprocess.Popen, owned: set[psutil.Process]) -> None:
    _remember_layout_processes(process, owned)
    for member in owned:
        with suppress(psutil.NoSuchProcess):
            member.terminate()
    _, alive = psutil.wait_procs(owned, timeout=3)
    for member in alive:
        with suppress(psutil.NoSuchProcess):
            member.kill()
    _, alive = psutil.wait_procs(alive, timeout=3)
    process.wait(timeout=5)
    assert not alive, f"Layout test browser processes did not exit: {[member.pid for member in alive]}"


@pytest.fixture
def chromium_layout(tmp_path):
    browser = _layout_browser_binary()
    node = shutil.which("node")
    if not browser or not node:
        pytest.skip("Chromium/Edge and Node are required for real browser layout E2E test")
    profile = tmp_path / "chromium-profile"
    profile.mkdir()
    log = tmp_path / "chromium.log"
    owned: set[psutil.Process] = set()
    with log.open("wb") as output:
        process = subprocess.Popen(
            [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-networking",
                "--disable-component-update",
                "--disable-extensions",
                "--disable-sync",
                "--no-proxy-server",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1",
                "--remote-debugging-address=127.0.0.1",
                "--remote-debugging-port=0",
                f"--user-data-dir={profile}",
                "about:blank",
            ],
            stdout=output,
            stderr=subprocess.STDOUT,
        )
        try:
            try:
                ws_url = _wait_for_layout_target(process, profile, owned)
            except AssertionError as exc:
                output.flush()
                raise AssertionError(f"{exc}\n{browser}\n{log.read_text(encoding='utf-8', errors='replace')}") from exc
            yield node, ws_url
        finally:
            _stop_layout_browser(process, owned)
