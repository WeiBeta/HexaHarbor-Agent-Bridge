from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import pytest

from agent_bridge.billing_store import append_receipt_record
from agent_bridge.dashboard_server import create_dashboard_server
from agent_bridge.paths import dashboard_assets_dir


def _find_chromium_binary() -> str | None:
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("msedge"),
    ]
    for path in candidates:
        if path and Path(path).is_file():
            return str(path)
    return None


def _base_record(
    task_id: str,
    *,
    agent: str = "antigravity",
    status: str = "completed",
    title: str = "Synthetic task",
    observed_permission_mode: str | None = None,
    agy_shell_sandbox: Any = ...,
    error: str | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "task_id": task_id,
        "session_id": f"sess_{task_id}",
        "native_session_id": f"native_{task_id}",
        "agent": agent,
        "cwd": "C:/Synthetic/Workspace",
        "title": title,
        "model": "gemini-4-neon-high" if agent == "antigravity" else "gpt-5.4",
        "observed_model": "gemini-4-neon-high" if agent == "antigravity" else "gpt-5.4",
        "effective_model": "gemini-4-neon-high" if agent == "antigravity" else "gpt-5.4",
        "effort": "high",
        "observed_effort": "high",
        "observed_permission_mode": observed_permission_mode,
        "status": status,
        "stop_reason": "error" if status == "failed" else "end_turn",
        "error": error,
        "warnings": warnings or [],
        "files_changed_total": 1,
        "files_outside_cwd_total": 0,
        "created_at": "2026-12-20T01:00:00+00:00",
        "started_at": "2026-12-20T01:00:00+00:00",
        "finished_at": "2026-12-20T01:00:12+00:00",
        "duration_ms": 12000,
        "tok_per_sec": 42.5,
        "cache_hit_rate": 0.5,
        "usage_scope": "turn",
        "tokens": {
            "measured": True,
            "total_tokens": 1500,
            "input_tokens": 1000,
            "uncached_input_tokens": 500,
            "cache_reported": True,
            "cache_read_tokens": 500,
            "cache_write_tokens": 0,
            "output_tokens": 500,
            "reasoning_tokens": 0,
            "delta_from_conversation": False,
            "delta_reset_warning": False,
        },
        "cost": {
            "priced": False,
            "unavailable_reason": "price_unmatched",
            "effective_cost_usd": None,
            "list_cost_usd": None,
            "discount_multiplier": 1.0,
        },
        "usage_raw": {"input_tokens": 1000, "output_tokens": 500},
    }
    if agy_shell_sandbox is not ...:
        rec["agy_shell_sandbox"] = agy_shell_sandbox
    return rec


def _start_synthetic_records_server(
    records: list[dict[str, Any]],
) -> tuple[ThreadingHTTPServer, threading.Thread, dict[str, Any]]:
    assets_dir = dashboard_assets_dir()
    by_id = {rec["task_id"]: rec for rec in records}
    state: dict[str, Any] = {
        "lock": threading.Lock(),
        "locale": "zh-CN",
        "csrf": "synthetic-shell-csrf-016",
        "requests": [],
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_bytes(self, status: int, content_type: str, data: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, status: int, obj: Any) -> None:
            self._send_bytes(status, "application/json; charset=utf-8", json.dumps(obj).encode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            with state["lock"]:
                state["requests"].append({"method": "GET", "path": path})
                locale = state["locale"]
                csrf = state["csrf"]

            if path == "/":
                html = (assets_dir / "index.html").read_text(encoding="utf-8")
                html = html.replace("__AB_CSRF_TOKEN__", csrf).replace("__AB_LOCALE__", locale)
                self._send_bytes(200, "text/html; charset=utf-8", html.encode("utf-8"))
                return
            if path == "/assets/app.css":
                self._send_bytes(200, "text/css; charset=utf-8", (assets_dir / "app.css").read_bytes())
                return
            if path == "/assets/app.js":
                self._send_bytes(200, "application/javascript; charset=utf-8", (assets_dir / "app.js").read_bytes())
                return
            if path == "/assets/i18n.js":
                self._send_bytes(200, "application/javascript; charset=utf-8", (assets_dir / "i18n.js").read_bytes())
                return
            if path in ("/assets/locales/zh-CN.json", "/assets/locales/en.json"):
                fname = Path(path).name
                self._send_bytes(200, "application/json; charset=utf-8", (assets_dir / "locales" / fname).read_bytes())
                return
            if path == "/api/meta":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "version": "0.1.6-test",
                        "locale": locale,
                        "record_count": len(records),
                        "agents": [
                            {
                                "name": "antigravity",
                                "configured": True,
                                "record_count": 6,
                                "models": ["gemini-4-neon-high"],
                            },
                            {
                                "name": "codex",
                                "configured": True,
                                "record_count": 1,
                                "models": ["gpt-5.4"],
                            },
                        ],
                        "default_agents": ["antigravity"],
                        "cwds": ["C:/Synthetic/Workspace"],
                    },
                )
                return
            if path == "/api/version":
                self._send_json(200, {"ok": True, "revision": "rev-1", "locale": locale, "imported_receipts": 0})
                return
            if path == "/api/pricing":
                self._send_json(200, {"ok": True, "config": {"models": {}, "harness_discounts": []}, "observed": [], "presets": {}})
                return
            if path == "/api/service":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "service": {
                            "running": True,
                            "pid": 1001,
                            "url": f"http://127.0.0.1:{self.server.server_address[1]}",
                            "uptime_sec": 60,
                            "windows_supported": True,
                            "tray_running": False,
                            "is_checkout": True,
                            "log_path": "synthetic/dashboard.log",
                            "config": {"auto_start": False, "tray_enabled": False, "port": self.server.server_address[1]},
                            "autostart": {"enabled": False, "matches_current": True},
                        },
                    },
                )
                return
            if path == "/api/storage":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "storage": {
                            "ledger_bytes": 1024,
                            "record_count": len(records),
                            "corrupt_lines": 0,
                            "receipts_on_disk": 0,
                            "earliest_ts": None,
                            "latest_ts": None,
                            "total_billing_bytes": 1024,
                            "billing_dir": "synthetic/billing",
                            "ledger_path": "synthetic/billing/usage_ledger.jsonl",
                            "pricing_path": "synthetic/billing/pricing.json",
                            "storage_policy_path": "synthetic/billing/storage.json",
                            "policy": {"max_bytes": 104857600, "max_age_days": 180, "auto_rotate": True},
                        },
                    },
                )
                return
            if path == "/api/summary":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "overview": {
                            "tasks": len(records),
                            "measured_tasks": len(records),
                            "priced_tasks": 0,
                            "unpriced_tasks": len(records),
                            "active_days": 1,
                            "total_tokens": 0,
                            "input_tokens": 0,
                            "uncached_input_tokens": 0,
                            "cache_read_tokens": 0,
                            "cache_write_tokens": 0,
                            "output_tokens": 0,
                            "reasoning_tokens": 0,
                            "cache_hit_rate": None,
                            "avg_tok_per_sec": None,
                            "tok_per_sec_samples": 0,
                            "list_cost_usd": None,
                            "effective_cost_usd": None,
                        },
                        "daily": [],
                        "by_model": [],
                        "by_agent": [],
                    },
                )
                return
            if path == "/api/records":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "total": len(records),
                        "offset": 0,
                        "limit": 50,
                        "scope_totals": {
                            "tasks": len(records),
                            "total_tokens": 0,
                            "effective_cost_usd": None,
                            "priced_tasks": 0,
                            "unpriced_tasks": len(records),
                            "unmeasured_tasks": 0,
                        },
                        "items": records,
                    },
                )
                return
            if path.startswith("/api/records/"):
                task_id = unquote(path.removeprefix("/api/records/"))
                rec = by_id.get(task_id)
                if rec is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"unknown task {task_id}"})
                    return
                self._send_json(200, {"ok": True, "record": rec})
                return
            if path == "/__test__/requests":
                with state["lock"]:
                    snap = list(state["requests"])
                self._send_json(200, {"ok": True, "requests": snap})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"not found: {path}"})

        def do_PUT(self) -> None:
            path = urlparse(self.path).path
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads((self.rfile.read(length) if length > 0 else b"{}").decode("utf-8"))
            if path == "/api/preferences":
                with state["lock"]:
                    state["locale"] = body.get("locale", "zh-CN")
                    loc = state["locale"]
                self._send_json(200, {"ok": True, "preferences": {"locale": loc}})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": f"not found: {path}"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, state


_NODE_SANDBOX_DOM_HARNESS = r"""
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const assert = require("assert");

const assetsDir = process.argv[2];
const mode = process.argv[3];
const baseUrl = process.argv[4] || "";

const catalogs = {
  "zh-CN": JSON.parse(fs.readFileSync(path.join(assetsDir, "locales", "zh-CN.json"), "utf8")),
  "en": JSON.parse(fs.readFileSync(path.join(assetsDir, "locales", "en.json"), "utf8")),
};

function makeClassList(initial = []) {
  const set = new Set(initial);
  return {
    add: (...c) => c.forEach((x) => set.add(x)),
    remove: (...c) => c.forEach((x) => set.delete(x)),
    toggle: (c, force) => {
      if (force === undefined) {
        if (set.has(c)) { set.delete(c); return false; }
        set.add(c); return true;
      }
      if (force) set.add(c); else set.delete(c);
      return Boolean(force);
    },
    contains: (c) => set.has(c),
  };
}

function makeEl(id = "") {
  const attrs = new Map();
  return {
    id,
    value: "",
    textContent: "",
    innerHTML: "",
    className: "",
    checked: false,
    disabled: false,
    style: {},
    classList: makeClassList(id === "detail-drawer" || id === "drawer-backdrop" ? ["hidden"] : []),
    listeners: new Map(),
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.has(k) ? attrs.get(k) : null; },
    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    },
    querySelector: () => null,
    querySelectorAll: () => [],
  };
}

const elements = new Map();
function getEl(id) {
  if (!elements.has(id)) elements.set(id, makeEl(id));
  return elements.get(id);
}

const metaTags = {
  'meta[name="ab-csrf"]': { getAttribute: () => "unit-csrf" },
  'meta[name="ab-locale"]': { getAttribute: () => "zh-CN" },
};

const apiCalls = [];
const syntheticRecords = {
  task_requested_example: {
    task_id: "task_requested_example",
    session_id: "sess_1",
    agent: "antigravity",
    cwd: "C:/Demo",
    title: "Example requested sandbox",
    effective_model: "gemini-4-neon-high",
    observed_permission_mode: "proceed-in-sandbox",
    agy_shell_sandbox: {
      state: "requested",
      actual: "unknown",
      requested_tool_permission: "proceed-in-sandbox",
      notices: [],
      detail: null,
    },
    status: "completed",
    stop_reason: "end_turn",
    error: null,
    warnings: [],
    files_changed_total: 1,
    files_outside_cwd_total: 0,
    started_at: "2026-12-20T01:00:00Z",
    finished_at: "2026-12-20T01:00:10Z",
    duration_ms: 10000,
    tok_per_sec: 40,
    cache_hit_rate: 0.5,
    usage_scope: "turn",
    tokens: { measured: true, total_tokens: 1000, input_tokens: 600, uncached_input_tokens: 300, cache_reported: true, cache_read_tokens: 300, cache_write_tokens: 0, output_tokens: 400, reasoning_tokens: 0 },
    cost: { priced: false, unavailable_reason: "price_unmatched", discount_multiplier: 1.0 },
    usage_raw: {},
  },
  task_flag_only_missing_init: {
    task_id: "task_flag_only_missing_init",
    session_id: "sess_2",
    agent: "antigravity",
    cwd: "C:/Demo",
    title: "Flag only + missing init",
    effective_model: "gemini-4-neon-high",
    observed_permission_mode: null,
    agy_shell_sandbox: {
      state: "requested",
      actual: "unknown",
      requested_tool_permission: null,
      notices: ["missing_init"],
      detail: null,
    },
    status: "completed",
    stop_reason: "end_turn",
    error: null,
    warnings: [],
    files_changed_total: 0,
    files_outside_cwd_total: 0,
    duration_ms: 5000,
    tok_per_sec: null,
    cache_hit_rate: null,
    usage_scope: "turn",
    tokens: { measured: false, total_tokens: null, input_tokens: null, uncached_input_tokens: null, cache_reported: false, cache_read_tokens: null, cache_write_tokens: null, output_tokens: null, reasoning_tokens: null },
    cost: { priced: false, unavailable_reason: "usage_missing", discount_multiplier: 1.0 },
    usage_raw: {},
  },
  task_unavailable_and_notices: {
    task_id: "task_unavailable_and_notices",
    session_id: "sess_3",
    agent: "antigravity",
    cwd: "C:/Demo",
    title: "Reported unavailable + all notices",
    effective_model: "gemini-4-neon-high",
    observed_permission_mode: "request-review",
    agy_shell_sandbox: {
      state: "requested",
      actual: "reported_unavailable",
      requested_tool_permission: "proceed-in-sandbox",
      notices: [
        "sandbox_unavailable",
        "auto_mode_unavailable",
        "permission_mode_changed",
        "tool_denied",
        "cwd_mismatch",
        "tool_failed",
      ],
      detail: null,
    },
    status: "completed",
    stop_reason: "end_turn",
    error: null,
    warnings: [],
    files_changed_total: 0,
    files_outside_cwd_total: 0,
    duration_ms: 5000,
    tok_per_sec: null,
    cache_hit_rate: null,
    usage_scope: "turn",
    tokens: { measured: false, total_tokens: null, input_tokens: null, uncached_input_tokens: null, cache_reported: false, cache_read_tokens: null, cache_write_tokens: null, output_tokens: null, reasoning_tokens: null },
    cost: { priced: false, unavailable_reason: "usage_missing", discount_multiplier: 1.0 },
    usage_raw: {},
  },
  task_off: {
    task_id: "task_off",
    session_id: "sess_4",
    agent: "antigravity",
    cwd: "C:/Demo",
    title: "Sandbox off",
    effective_model: "gemini-4-neon-high",
    observed_permission_mode: null,
    agy_shell_sandbox: {
      state: "off",
      actual: null,
      requested_tool_permission: null,
      notices: [],
      detail: null,
    },
    status: "completed",
    stop_reason: "end_turn",
    error: null,
    warnings: [],
    files_changed_total: 0,
    files_outside_cwd_total: 0,
    duration_ms: 2000,
    tok_per_sec: null,
    cache_hit_rate: null,
    usage_scope: "turn",
    tokens: { measured: false, total_tokens: null, input_tokens: null, uncached_input_tokens: null, cache_reported: false, cache_read_tokens: null, cache_write_tokens: null, output_tokens: null, reasoning_tokens: null },
    cost: { priced: false, unavailable_reason: "usage_missing", discount_multiplier: 1.0 },
    usage_raw: {},
  },
  task_conflict: {
    task_id: "task_conflict",
    session_id: "sess_5",
    agent: "antigravity",
    cwd: "C:/Demo",
    title: "Config conflict",
    effective_model: "gemini-4-neon-high",
    observed_permission_mode: null,
    agy_shell_sandbox: {
      state: "configuration_conflict",
      actual: null,
      requested_tool_permission: null,
      notices: [],
      detail: 'agy_shell_sandbox requires agy_mode = "accept-edits".',
    },
    status: "failed",
    stop_reason: "error",
    error: 'agy_shell_sandbox requires agy_mode = "accept-edits".',
    warnings: [],
    files_changed_total: 0,
    files_outside_cwd_total: 0,
    duration_ms: 100,
    tok_per_sec: null,
    cache_hit_rate: null,
    usage_scope: "turn",
    tokens: { measured: false, total_tokens: null, input_tokens: null, uncached_input_tokens: null, cache_reported: false, cache_read_tokens: null, cache_write_tokens: null, output_tokens: null, reasoning_tokens: null },
    cost: { priced: false, unavailable_reason: "usage_missing", discount_multiplier: 1.0 },
    usage_raw: {},
  },
  task_historical_agy: {
    task_id: "task_historical_agy",
    session_id: "sess_6",
    agent: "antigravity",
    cwd: "C:/Demo",
    title: "Historical AGY record without field",
    effective_model: "gemini-3.7-flash",
    observed_permission_mode: null,
    status: "completed",
    stop_reason: "end_turn",
    error: null,
    warnings: [],
    files_changed_total: 0,
    files_outside_cwd_total: 0,
    duration_ms: 2000,
    tok_per_sec: null,
    cache_hit_rate: null,
    usage_scope: "turn",
    tokens: { measured: false, total_tokens: null, input_tokens: null, uncached_input_tokens: null, cache_reported: false, cache_read_tokens: null, cache_write_tokens: null, output_tokens: null, reasoning_tokens: null },
    cost: { priced: false, unavailable_reason: "usage_missing", discount_multiplier: 1.0 },
    usage_raw: {},
  },
  task_other_agent: {
    task_id: "task_other_agent",
    session_id: "sess_7",
    agent: "codex",
    cwd: "C:/Demo",
    title: "Codex record",
    effective_model: "gpt-5.4",
    observed_permission_mode: null,
    status: "completed",
    stop_reason: "end_turn",
    error: null,
    warnings: [],
    files_changed_total: 1,
    files_outside_cwd_total: 0,
    duration_ms: 2000,
    tok_per_sec: null,
    cache_hit_rate: null,
    usage_scope: "turn",
    tokens: { measured: false, total_tokens: null, input_tokens: null, uncached_input_tokens: null, cache_reported: false, cache_read_tokens: null, cache_write_tokens: null, output_tokens: null, reasoning_tokens: null },
    cost: { priced: false, unavailable_reason: "usage_missing", discount_multiplier: 1.0 },
    usage_raw: {},
  },
  task_unknown_and_xss: {
    task_id: "task_unknown_and_xss",
    session_id: "sess_8",
    agent: "antigravity",
    cwd: "C:/Demo",
    title: "Unknown & XSS",
    effective_model: "gemini-4-neon-high",
    observed_permission_mode: "<img src=x onerror=alert(1)>",
    agy_shell_sandbox: {
      state: "future_state<script>x</script>",
      actual: "custom_actual",
      requested_tool_permission: "<b>custom-perm</b>",
      notices: ["future_notice<svg onload=1>"],
      detail: "<a href='javascript:alert(1)'>bad</a>",
    },
    status: "completed",
    stop_reason: "end_turn",
    error: null,
    warnings: [],
    files_changed_total: 0,
    files_outside_cwd_total: 0,
    duration_ms: 2000,
    tok_per_sec: null,
    cache_hit_rate: null,
    usage_scope: "turn",
    tokens: { measured: false, total_tokens: null, input_tokens: null, uncached_input_tokens: null, cache_reported: false, cache_read_tokens: null, cache_write_tokens: null, output_tokens: null, reasoning_tokens: null },
    cost: { priced: false, unavailable_reason: "usage_missing", discount_multiplier: 1.0 },
    usage_raw: {},
  },
  task_unknown_actual: {
    task_id: "task_unknown_actual",
    session_id: "sess_9",
    agent: "antigravity",
    cwd: "C:/Demo",
    title: "Requested with unknown actual",
    effective_model: "gemini-4-neon-high",
    observed_permission_mode: null,
    agy_shell_sandbox: {
      state: "requested",
      actual: "experimental_mode<script>1</script>",
      requested_tool_permission: "proceed-in-sandbox",
      notices: [],
      detail: null,
    },
    status: "completed",
    stop_reason: "end_turn",
    error: null,
    warnings: [],
    files_changed_total: 0,
    files_outside_cwd_total: 0,
    duration_ms: 2000,
    tok_per_sec: null,
    cache_hit_rate: null,
    usage_scope: "turn",
    tokens: { measured: false, total_tokens: null, input_tokens: null, uncached_input_tokens: null, cache_reported: false, cache_read_tokens: null, cache_write_tokens: null, output_tokens: null, reasoning_tokens: null },
    cost: { priced: false, unavailable_reason: "usage_missing", discount_multiplier: 1.0 },
    usage_raw: {},
  },
  task_malformed_sandbox: {
    task_id: "task_malformed_sandbox",
    session_id: "sess_10",
    agent: "antigravity",
    cwd: "C:/Demo",
    title: "Malformed sandbox",
    effective_model: "gemini-4-neon-high",
    observed_permission_mode: null,
    agy_shell_sandbox: "corrupt-string",
    status: "completed",
    stop_reason: "end_turn",
    error: null,
    warnings: [],
    files_changed_total: 0,
    files_outside_cwd_total: 0,
    duration_ms: 2000,
    tok_per_sec: null,
    cache_hit_rate: null,
    usage_scope: "turn",
    tokens: { measured: false, total_tokens: null, input_tokens: null, uncached_input_tokens: null, cache_reported: false, cache_read_tokens: null, cache_write_tokens: null, output_tokens: null, reasoning_tokens: null },
    cost: { priced: false, unavailable_reason: "usage_missing", discount_multiplier: 1.0 },
    usage_raw: {},
  },
};

const localStore = new Map();
const sandbox = {
  window: {},
  document: {
    documentElement: {
      lang: "zh-CN",
      attrs: new Map([["data-theme", "dark"]]),
      setAttribute(k, v) { this.attrs.set(k, String(v)); },
      getAttribute(k) { return this.attrs.get(k) || null; },
    },
    title: "",
    hidden: false,
    getElementById: (id) => getEl(id),
    querySelector: (sel) => metaTags[sel] || null,
    querySelectorAll: () => [],
    addEventListener: () => {},
  },
  localStorage: {
    getItem: (k) => (localStore.has(k) ? localStore.get(k) : null),
    setItem: (k, v) => localStore.set(k, String(v)),
  },
  navigator: { clipboard: { writeText: async () => {} } },
  URLSearchParams,
  setTimeout,
  clearTimeout,
  setInterval: () => 1,
  clearInterval: () => {},
  console,
  fetch: async (url) => {
    apiCalls.push(url);
    if (url.includes("/assets/locales/en.json")) {
      return { ok: true, status: 200, json: async () => catalogs["en"] };
    }
    if (url.includes("/assets/locales/zh-CN.json")) {
      return { ok: true, status: 200, json: async () => catalogs["zh-CN"] };
    }
    if (mode === "real_server") {
      const resp = await globalThis.fetch(`${baseUrl}${url}`);
      const data = await resp.json();
      return { ok: resp.ok, status: resp.status, json: async () => data };
    }
    if (url === "/api/meta") {
      return { ok: true, status: 200, json: async () => ({ ok: true, version: "0.1.6", locale: "zh-CN", ledger_records: 1, agents: [], default_agents: [], cwds: [] }) };
    }
    if (url.startsWith("/api/summary")) {
      return { ok: true, status: 200, json: async () => ({ ok: true, overview: { tasks: 0, active_days: 0, total_tokens: 0, effective_cost_usd: null }, daily: [], by_model: [], by_agent: [] }) };
    }
    if (url === "/api/version") {
      return { ok: true, status: 200, json: async () => ({ ok: true, revision: "rev-1", locale: "zh-CN", imported_receipts: 0 }) };
    }
    if (url === "/api/records" || url.startsWith("/api/records?")) {
      return { ok: true, status: 200, json: async () => ({ ok: true, total: 0, offset: 0, limit: 50, scope_totals: { tasks: 0, total_tokens: 0, effective_cost_usd: null, priced_tasks: 0, unpriced_tasks: 0, unmeasured_tasks: 0 }, items: [] }) };
    }
    if (url.startsWith("/api/records/")) {
      const id = decodeURIComponent(url.slice("/api/records/".length));
      const rec = syntheticRecords[id];
      if (!rec) return { ok: false, status: 404, json: async () => ({ ok: false, error: "not found" }) };
      return { ok: true, status: 200, json: async () => ({ ok: true, record: rec }) };
    }
    if (url === "/api/preferences") {
      return { ok: true, status: 200, json: async () => ({ ok: true, preferences: { locale: "en" } }) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  },
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;

// Expose openDrawer & applyLocaleAndRerender hooks inside app.js for deterministic offline assertions
const i18nSrc = fs.readFileSync(path.join(assetsDir, "i18n.js"), "utf8");
const appSrc = fs.readFileSync(path.join(assetsDir, "app.js"), "utf8").replace(
  "  function renderDrawer(r) {",
  "  window.__testOpenDrawer = openDrawer; window.__testApplyLocale = applyLocaleAndRerender; function renderDrawer(r) {"
);

vm.createContext(sandbox);
vm.runInContext(i18nSrc, sandbox);
vm.runInContext(appSrc, sandbox);

async function waitInit() {
  for (let i = 0; i < 60; i++) {
    if (sandbox.document.documentElement.getAttribute("data-i18n-ready") === "1") return;
    await new Promise((r) => setTimeout(r, 15));
  }
  throw new Error("i18n did not initialize");
}

async function run() {
  await waitInit();

  if (mode === "real_server") {
    // 1. Requested + unknown + proceed-in-sandbox from real DashboardHTTPServer
    apiCalls.length = 0;
    await sandbox.window.__testOpenDrawer("task_srv_req");
    assert.deepStrictEqual(apiCalls, ["/api/records/task_srv_req"]);
    const zhReq = getEl("drawer-body").innerHTML;
    assert.ok(zhReq.includes('data-agy-shell-sandbox="requested"'));
    assert.ok(zhReq.includes('data-agy-shell-actual="unknown"'));
    assert.ok(zhReq.includes("已请求\uff0c实际隔离未确认"));
    assert.ok(!zhReq.includes("badge-ok sandbox-status-badge"));
    assert.ok(zhReq.includes("proceed-in-sandbox"));
    assert.ok(zhReq.includes("仅限 Shell"));
    assert.ok(zhReq.includes("退出码、审批标签或任务成功均不证明实际隔离"));

    await sandbox.window.__testApplyLocale("en");
    const enReq = getEl("drawer-body").innerHTML;
    assert.ok(enReq.includes("Requested — actual isolation unverified"));
    assert.ok(enReq.includes("Shell only"));
    assert.ok(enReq.includes("Exit codes, approval labels, or task success do not prove isolation"));

    // 2. Historical AGY record missing field from real server
    await sandbox.window.__testApplyLocale("zh-CN");
    await sandbox.window.__testOpenDrawer("task_srv_hist");
    const zhHist = getEl("drawer-body").innerHTML;
    assert.ok(zhHist.includes('data-agy-shell-sandbox="missing"'));
    assert.ok(zhHist.includes("未记录"));
    assert.ok(!zhHist.includes("配置冲突"));

    // 3. Other agent (codex) has no sandbox section
    await sandbox.window.__testOpenDrawer("task_srv_codex");
    const zhCodex = getEl("drawer-body").innerHTML;
    assert.ok(!zhCodex.includes("data-agy-shell-sandbox"));

    process.stdout.write(JSON.stringify({ ok: true, mode }));
    return;
  }

  // Matrix assertions in zh-CN and en
  await sandbox.window.__testOpenDrawer("task_requested_example");
  let html = getEl("drawer-body").innerHTML;
  assert.ok(html.includes("已请求\uff0c实际隔离未确认"));
  assert.ok(html.includes("badge-accent sandbox-status-badge"));
  assert.ok(!html.includes("badge-ok sandbox-status-badge"));
  assert.ok(html.includes("proceed-in-sandbox"));
  assert.ok(html.includes("仅限 Shell"));
  assert.ok(html.includes("额外允许规则与可写目录受 AGY 配置影响"));

  await sandbox.window.__testOpenDrawer("task_flag_only_missing_init");
  html = getEl("drawer-body").innerHTML;
  assert.ok(html.includes("已请求\uff0c实际隔离未确认"));
  assert.ok(html.includes("badge-warn sandbox-status-badge"));
  assert.ok(html.includes("未上报"));
  assert.ok(html.includes('data-sandbox-notice="missing_init"'));

  await sandbox.window.__testOpenDrawer("task_unavailable_and_notices");
  html = getEl("drawer-body").innerHTML;
  assert.ok(html.includes('data-agy-shell-actual="reported_unavailable"'));
  assert.ok(html.includes("已请求 · 上游报告不可用"));
  for (const notice of [
    "sandbox_unavailable",
    "auto_mode_unavailable",
    "permission_mode_changed",
    "tool_denied",
    "cwd_mismatch",
    "tool_failed",
  ]) {
    assert.ok(html.includes(`data-sandbox-notice="${notice}"`), `missing notice ${notice}`);
  }
  assert.ok(html.includes("request-review"));

  await sandbox.window.__testOpenDrawer("task_off");
  html = getEl("drawer-body").innerHTML;
  assert.ok(html.includes('data-agy-shell-sandbox="off"'));
  assert.ok(html.includes("未请求"));
  assert.ok(html.includes("仅表示 Bridge 未为此任务请求 AGY Shell 沙箱"));

  await sandbox.window.__testOpenDrawer("task_conflict");
  html = getEl("drawer-body").innerHTML;
  assert.ok(html.includes('data-agy-shell-sandbox="configuration_conflict"'));
  assert.ok(html.includes("badge-danger sandbox-status-badge"));
  assert.ok(html.includes("配置冲突"));
  assert.ok(html.includes("agy_shell_sandbox requires agy_mode = &quot;accept-edits&quot;."));

  await sandbox.window.__testOpenDrawer("task_historical_agy");
  html = getEl("drawer-body").innerHTML;
  assert.ok(html.includes('data-agy-shell-sandbox="missing"'));
  assert.ok(html.includes("未记录"));

  await sandbox.window.__testOpenDrawer("task_other_agent");
  html = getEl("drawer-body").innerHTML;
  assert.ok(!html.includes("data-agy-shell-sandbox"));

  await sandbox.window.__testOpenDrawer("task_unknown_and_xss");
  html = getEl("drawer-body").innerHTML;
  assert.ok(html.includes('data-agy-shell-sandbox="unknown"'));
  assert.ok(!html.includes("<script>"));
  assert.ok(!html.includes("<img "));
  assert.ok(!html.includes("<svg "));
  assert.ok(!html.includes("<a href="));
  assert.ok(html.includes("&lt;script&gt;x&lt;/script&gt;"));
  assert.ok(html.includes("&lt;img src=x onerror=alert(1)&gt;"));

  await sandbox.window.__testOpenDrawer("task_unknown_actual");
  html = getEl("drawer-body").innerHTML;
  assert.ok(html.includes('data-agy-shell-actual="unknown_value"'));
  assert.ok(!html.includes("<script>1</script>"));
  assert.ok(html.includes("&lt;script&gt;1&lt;/script&gt;"));

  await sandbox.window.__testOpenDrawer("task_malformed_sandbox");
  html = getEl("drawer-body").innerHTML;
  assert.ok(html.includes('data-agy-shell-sandbox="invalid"'));
  assert.ok(html.includes("字段格式未知"));

  // Switch to English and re-verify key states
  await sandbox.window.__testApplyLocale("en");
  await sandbox.window.__testOpenDrawer("task_requested_example");
  html = getEl("drawer-body").innerHTML;
  assert.ok(html.includes("AGY Shell Sandbox"));
  assert.ok(html.includes("Requested — actual isolation unverified"));

  await sandbox.window.__testOpenDrawer("task_unavailable_and_notices");
  html = getEl("drawer-body").innerHTML;
  assert.ok(html.includes("Requested · Reported unavailable"));
  assert.ok(html.includes("Approval changed:"));
  assert.ok(html.includes("Tool denied:"));

  await sandbox.window.__testOpenDrawer("task_off");
  html = getEl("drawer-body").innerHTML;
  assert.ok(html.includes("Not requested"));
  assert.ok(html.includes("Only indicates that Bridge did not request the AGY Shell sandbox"));

  await sandbox.window.__testOpenDrawer("task_conflict");
  html = getEl("drawer-body").innerHTML;
  assert.ok(html.includes("Configuration conflict"));

  await sandbox.window.__testOpenDrawer("task_historical_agy");
  html = getEl("drawer-body").innerHTML;
  assert.ok(html.includes("Not recorded"));

  process.stdout.write(JSON.stringify({ ok: true, mode }));
}

run().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""


def test_agy_shell_sandbox_drawer_states_notices_compat_and_xss_offline():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to execute AGY shell sandbox DOM tests")
    with tempfile.TemporaryDirectory(prefix="ab-shell-dom-") as td:
        script_path = Path(td) / "harness.cjs"
        script_path.write_text(_NODE_SANDBOX_DOM_HARNESS, encoding="utf-8")
        completed = subprocess.run(
            [node, str(script_path), str(dashboard_assets_dir()), "matrix"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    assert completed.returncode == 0, f"STDOUT:\n{completed.stdout}\nSTDERR:\n{completed.stderr}"
    assert json.loads(completed.stdout)["ok"] is True


def test_agy_shell_sandbox_drawer_against_real_dashboard_server(tmp_path: Path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to execute AGY shell sandbox server-backed DOM test")

    append_receipt_record(
        tmp_path,
        {
            "task_id": "task_srv_req",
            "session_id": "sess_srv_1",
            "agent": "antigravity",
            "cwd": "C:/Synthetic/Repo",
            "title": "Requested AGY shell sandbox",
            "status": "completed",
            "model": "gemini-4-neon-high",
            "observed_permission_mode": "proceed-in-sandbox",
            "agy_shell_sandbox": {
                "state": "requested",
                "actual": "unknown",
                "requested_tool_permission": "proceed-in-sandbox",
                "notices": [],
                "detail": None,
            },
            "created_at": "2026-12-20T01:00:00+00:00",
            "started_at": "2026-12-20T01:00:00+00:00",
            "finished_at": "2026-12-20T01:00:05+00:00",
        },
    )
    append_receipt_record(
        tmp_path,
        {
            "task_id": "task_srv_hist",
            "session_id": "sess_srv_2",
            "agent": "antigravity",
            "cwd": "C:/Synthetic/Repo",
            "title": "Historical AGY record",
            "status": "completed",
            "model": "gemini-3.7-flash",
            "created_at": "2026-12-19T01:00:00+00:00",
            "started_at": "2026-12-19T01:00:00+00:00",
            "finished_at": "2026-12-19T01:00:05+00:00",
        },
    )
    append_receipt_record(
        tmp_path,
        {
            "task_id": "task_srv_codex",
            "session_id": "sess_srv_3",
            "agent": "codex",
            "cwd": "C:/Synthetic/Repo",
            "title": "Codex record",
            "status": "completed",
            "model": "gpt-5.4",
            "created_at": "2026-12-19T02:00:00+00:00",
            "started_at": "2026-12-19T02:00:00+00:00",
            "finished_at": "2026-12-19T02:00:05+00:00",
        },
    )

    server = create_dashboard_server(home=tmp_path, host="127.0.0.1", port=0, backfill=False)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.bound_port}"
        with tempfile.TemporaryDirectory(prefix="ab-shell-srv-") as td:
            script_path = Path(td) / "harness.cjs"
            script_path.write_text(_NODE_SANDBOX_DOM_HARNESS, encoding="utf-8")
            completed = subprocess.run(
                [node, str(script_path), str(dashboard_assets_dir()), "real_server", base_url],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
        assert completed.returncode == 0, f"STDOUT:\n{completed.stdout}\nSTDERR:\n{completed.stderr}"
        assert json.loads(completed.stdout)["ok"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


_NODE_SANDBOX_CDP_E2E = r"""
const assert = require("assert");
const fs = require("fs");
const path = require("path");

const wsUrl = process.argv[2];
const baseUrl = process.argv[3];
const evidenceDir = process.argv[4] || "";

async function main() {
  const ws = new WebSocket(wsUrl);
  await new Promise((resolve, reject) => {
    ws.addEventListener("open", resolve);
    ws.addEventListener("error", reject);
  });

  let nextId = 1;
  const pending = new Map();
  const pageErrors = [];
  ws.addEventListener("message", (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.method === "Runtime.exceptionThrown") {
      pageErrors.push(msg.params?.exceptionDetails?.text || "exception");
    }
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) reject(new Error(msg.error.message || JSON.stringify(msg.error)));
      else resolve(msg.result);
    }
  });

  const cdp = (method, params = {}) =>
    new Promise((resolve, reject) => {
      const id = nextId++;
      pending.set(id, { resolve, reject });
      ws.send(JSON.stringify({ id, method, params }));
    });

  const evalJs = async (expression) => {
    const res = await cdp("Runtime.evaluate", {
      expression,
      awaitPromise: true,
      returnByValue: true,
    });
    if (res.exceptionDetails) {
      throw new Error("Page JS error: " + JSON.stringify(res.exceptionDetails));
    }
    return res.result ? res.result.value : undefined;
  };

  const waitFor = async (expr, timeoutMs = 6000) => {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const val = await evalJs(expr);
      if (val) return val;
      await new Promise((r) => setTimeout(r, 40));
    }
    throw new Error(`Timed out waiting for: ${expr}`);
  };

  const snap = async (filename) => {
    if (!evidenceDir) return;
    const { data } = await cdp("Page.captureScreenshot", { format: "png", fromSurface: true });
    fs.writeFileSync(path.join(evidenceDir, filename), Buffer.from(data, "base64"));
  };

  const checkDrawerMetrics = async (label) => {
    const metrics = await evalJs(`(() => {
      const drawer = document.getElementById("detail-drawer");
      const sec = drawer.querySelector(".sandbox-sec");
      const kv = sec ? sec.querySelector(".kv-grid") : null;
      const dr = drawer.getBoundingClientRect();
      const outOfBounds = [];
      if (sec) {
        const nodes = sec.querySelectorAll(".sandbox-status-badge, .sandbox-status-desc, .sandbox-notice-item, .sandbox-detail-val, .sandbox-boundary-note");
        for (const el of nodes) {
          const r = el.getBoundingClientRect();
          if (r.width === 0 && r.height === 0) continue;
          if (r.left < dr.left - 1 || r.right > dr.right + 1 || r.right > window.innerWidth + 1) {
            outOfBounds.push({ cls: el.className, left: Math.round(r.left), right: Math.round(r.right), drawerRight: Math.round(dr.right) });
          }
        }
      }
      return {
        label: ${JSON.stringify(label)},
        innerWidth: window.innerWidth,
        rootOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
        drawerOverflow: drawer.scrollWidth - drawer.clientWidth,
        secOverflow: sec ? sec.scrollWidth - sec.clientWidth : 0,
        secHeight: sec ? Math.round(sec.getBoundingClientRect().height) : 0,
        kvColumns: kv ? getComputedStyle(kv).gridTemplateColumns.split(" ").length : 0,
        outOfBounds,
      };
    })()`);
    assert.ok(
      metrics.rootOverflow <= 1 && metrics.drawerOverflow <= 1 && metrics.secOverflow <= 1 && metrics.outOfBounds.length === 0,
      `Layout overflow in ${label}: ${JSON.stringify(metrics)}`
    );
    return metrics;
  };

  const openRow = async (taskId) => {
    await evalJs(`document.querySelector('#records-table-body tr[data-task-id="${taskId}"]').click()`);
    await waitFor(`!document.getElementById("detail-drawer").classList.contains("hidden") && document.getElementById("drawer-task-id").textContent === "${taskId}"`);
  };

  await cdp("Page.enable");
  await cdp("Runtime.enable");
  await cdp("Emulation.setDeviceMetricsOverride", { width: 1280, height: 900, deviceScaleFactor: 1, mobile: false });
  await cdp("Page.navigate", { url: baseUrl });
  await waitFor(`document.documentElement.getAttribute("data-i18n-ready") === "1"`);

  // Open Records tab
  await evalJs(`document.querySelector('.tab[data-tab="records"]').click()`);
  await waitFor(`document.querySelectorAll('#records-table-body tr[data-task-id]').length >= 6`);

  const report = { viewports: [] };

  // 1. Desktop ZH: example requested + unknown state
  await openRow("task_req_example");
  let secText = await evalJs(`document.querySelector('#detail-drawer .sandbox-sec')?.textContent || ""`);
  assert.ok(secText.includes("已请求\uff0c实际隔离未确认"));
  assert.ok(secText.includes("proceed-in-sandbox"));
  assert.ok(secText.includes("仅限 Shell"));
  assert.strictEqual(await evalJs(`Boolean(document.querySelector('#detail-drawer .sandbox-sec .badge-ok'))`), false);
  report.viewports.push(await checkDrawerMetrics("desktop-1280-zh-requested"));
  await snap("desktop-1280-zh-requested.png");

  // 2. Desktop ZH: reported_unavailable + multiple notices
  await openRow("task_unavail_notices");
  secText = await evalJs(`document.querySelector('#detail-drawer .sandbox-sec')?.textContent || ""`);
  assert.ok(secText.includes("已请求 · 上游报告不可用"));
  assert.ok(secText.includes("审批变化"));
  assert.ok(secText.includes("工具拒绝"));
  report.viewports.push(await checkDrawerMetrics("desktop-1280-zh-notices"));
  await snap("desktop-1280-zh-notices.png");

  // 3. Desktop ZH: configuration_conflict + off + historical + other agent + XSS
  await openRow("task_conflict");
  assert.ok((await evalJs(`document.querySelector('#detail-drawer .sandbox-sec')?.textContent || ""`)).includes("配置冲突"));
  await openRow("task_off");
  assert.ok((await evalJs(`document.querySelector('#detail-drawer .sandbox-sec')?.textContent || ""`)).includes("仅表示 Bridge 未为此任务请求 AGY Shell 沙箱"));
  await openRow("task_historical");
  assert.ok((await evalJs(`document.querySelector('#detail-drawer .sandbox-sec')?.textContent || ""`)).includes("未记录"));
  await openRow("task_codex");
  assert.strictEqual(await evalJs(`document.querySelectorAll('#detail-drawer .sandbox-sec').length`), 0);
  await openRow("task_xss");
  assert.strictEqual(await evalJs(`document.querySelectorAll('#detail-drawer .sandbox-sec script, #detail-drawer .sandbox-sec img, #detail-drawer .sandbox-sec svg, #detail-drawer .sandbox-sec a').length`), 0);

  // 4. Desktop EN: live locale switch while drawer is open on notices task
  await openRow("task_unavail_notices");
  await evalJs(`document.getElementById("btn-lang-en").click()`);
  await waitFor(`document.documentElement.lang === "en" && (document.querySelector('#detail-drawer .sandbox-sec')?.textContent || "").includes("Requested · Reported unavailable")`);
  secText = await evalJs(`document.querySelector('#detail-drawer .sandbox-sec')?.textContent || ""`);
  assert.ok(secText.includes("Approval changed:"));
  assert.ok(secText.includes("Tool denied:"));
  assert.ok(secText.includes("Shell only;"));
  report.viewports.push(await checkDrawerMetrics("desktop-1280-en-notices"));
  await snap("desktop-1280-en-notices.png");

  // 5. Narrow 375px viewport: EN + dark theme on notices task & ZH + light theme on requested example
  await cdp("Emulation.setDeviceMetricsOverride", { width: 375, height: 812, deviceScaleFactor: 2, mobile: true });
  await new Promise((r) => setTimeout(r, 80));
  await evalJs(`document.querySelector('#detail-drawer .sandbox-sec')?.scrollIntoView({ block: "center" })`);
  await new Promise((r) => setTimeout(r, 50));
  const m375En = await checkDrawerMetrics("mobile-375-en-notices");
  assert.strictEqual(m375En.kvColumns, 1, `Expected 1-column kv-grid at 375px, got ${JSON.stringify(m375En)}`);
  report.viewports.push(m375En);
  await snap("mobile-375-en-notices.png");

  await evalJs(`document.getElementById("btn-lang-zh").click()`);
  await waitFor(`document.documentElement.lang === "zh-CN" && (document.querySelector('#detail-drawer .sandbox-sec')?.textContent || "").includes("已请求 · 上游报告不可用")`);
  await evalJs(`document.getElementById("btn-theme").click()`);
  await evalJs(`document.getElementById("btn-drawer-close").click()`);
  await openRow("task_req_example");
  await evalJs(`document.querySelector('#detail-drawer .sandbox-sec')?.scrollIntoView({ block: "center" })`);
  await new Promise((r) => setTimeout(r, 50));
  const m375Zh = await checkDrawerMetrics("mobile-375-zh-light-requested");
  assert.strictEqual(m375Zh.kvColumns, 1, `Expected 1-column kv-grid at 375px, got ${JSON.stringify(m375Zh)}`);
  report.viewports.push(m375Zh);
  await snap("mobile-375-zh-light-requested.png");

  assert.strictEqual(pageErrors.length, 0, `Unexpected page errors: ${JSON.stringify(pageErrors)}`);
  const reqRes = await fetch(`${baseUrl}/__test__/requests`).then((r) => r.json());
  assert.strictEqual(reqRes.requests.filter((r) => r.path.startsWith("/api/agy/slots")).length, 0);

  if (evidenceDir) {
    fs.writeFileSync(path.join(evidenceDir, "layout-verification.json"), JSON.stringify({ ok: true, ...report }, null, 2));
  }

  ws.close();
  process.stdout.write(JSON.stringify({ ok: true, ...report }));
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""


def test_agy_shell_sandbox_real_browser_desktop_and_375px_bilingual():
    browser = _find_chromium_binary()
    node = shutil.which("node")
    if not browser or not node:
        pytest.skip("Chromium/Edge and Node are required for real browser layout E2E test")

    records = [
        _base_record(
            "task_req_example",
            title="Requested sandbox example",
            observed_permission_mode="proceed-in-sandbox",
            agy_shell_sandbox={
                "state": "requested",
                "actual": "unknown",
                "requested_tool_permission": "proceed-in-sandbox",
                "notices": [],
                "detail": None,
            },
        ),
        _base_record(
            "task_unavail_notices",
            title="Unavailable + approval changed + tool denied",
            observed_permission_mode="request-review",
            agy_shell_sandbox={
                "state": "requested",
                "actual": "reported_unavailable",
                "requested_tool_permission": "proceed-in-sandbox",
                "notices": ["sandbox_unavailable", "permission_mode_changed", "tool_denied"],
                "detail": None,
            },
        ),
        _base_record(
            "task_conflict",
            status="failed",
            title="Configuration conflict",
            agy_shell_sandbox={
                "state": "configuration_conflict",
                "actual": None,
                "requested_tool_permission": None,
                "notices": [],
                "detail": 'agy_shell_sandbox requires agy_mode = "accept-edits".',
            },
            error='agy_shell_sandbox requires agy_mode = "accept-edits".',
        ),
        _base_record(
            "task_off",
            title="Sandbox off",
            agy_shell_sandbox={
                "state": "off",
                "actual": None,
                "requested_tool_permission": None,
                "notices": [],
                "detail": None,
            },
        ),
        _base_record(
            "task_historical",
            title="Historical AGY record without sandbox field",
        ),
        _base_record(
            "task_codex",
            agent="codex",
            title="Other agent (Codex)",
        ),
        _base_record(
            "task_xss",
            title="Unknown values & XSS payload",
            observed_permission_mode="<img src=x onerror=alert(1)>",
            agy_shell_sandbox={
                "state": "unknown_state<script>alert(1)</script>",
                "actual": None,
                "requested_tool_permission": None,
                "notices": ["<svg onload=alert(1)>"],
                "detail": "<a href='javascript:alert(1)'>bad</a>",
            },
        ),
    ]

    server, thread, _state = _start_synthetic_records_server(records)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        cdp_port = s.getsockname()[1]

    evidence_dir = os.environ.get("AB_AGY_SHELL_SCREENSHOT_DIR", "")
    if evidence_dir:
        Path(evidence_dir).mkdir(parents=True, exist_ok=True)

    user_data_dir = tempfile.mkdtemp(prefix="ab-shell-cdp-")
    chrome_proc = subprocess.Popen(
        [
            browser,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={user_data_dir}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
    )
    try:
        ws_url = None
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1) as resp:
                    targets = json.loads(resp.read().decode("utf-8"))
                page_target = next(
                    (t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None
                )
                if page_target:
                    ws_url = page_target["webSocketDebuggerUrl"]
                    break
            except Exception:
                time.sleep(0.15)
        assert ws_url is not None, "Headless Chromium did not expose CDP page target in time"

        with tempfile.TemporaryDirectory(prefix="ab-shell-cdp-js-") as td:
            cdp_script = Path(td) / "cdp_shell_e2e.cjs"
            cdp_script.write_text(_NODE_SANDBOX_CDP_E2E, encoding="utf-8")
            completed = subprocess.run(
                [node, str(cdp_script), ws_url, base_url, evidence_dir],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=45,
                check=False,
            )
        assert completed.returncode == 0, f"Browser E2E failed:\nSTDOUT:\n{completed.stdout}\nSTDERR:\n{completed.stderr}"
        parsed = json.loads(completed.stdout)
        assert parsed["ok"] is True
        assert len(parsed["viewports"]) == 5
    finally:
        chrome_proc.terminate()
        try:
            chrome_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            chrome_proc.kill()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        shutil.rmtree(user_data_dir, ignore_errors=True)
