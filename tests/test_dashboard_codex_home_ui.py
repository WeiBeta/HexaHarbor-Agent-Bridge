from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from test_dashboard_agy_slots_ui import _start_synthetic_server

_BROWSER = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const [socket, base, output] = process.argv.slice(2);
const storagePath = "/api/storage/codex-home";
const panel = "#codex-home-storage-panel";
const slotRoot = "#agy-slots-root";
const waitMs = 6000;

async function control(payload = {}) {
  const response = await fetch(base + "/__test__/control", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  assert.equal(response.status, 200);
  return response.json();
}

function sample() {
  const zero = {state: "ok", files: 0, bytes: 0,
    age_buckets: {under_1d: 0, days_1_to_7: 0, days_7_to_30: 0, at_least_30d: 0}};
  const missing = {state: "unknown", files: null, bytes: null, age_buckets: null};
  const sqlite = {config_state: "conflict", ignore_user_config: "requested", effective_location: "unknown"};
  const hot = {state: "ok", known_threads: 0, untracked_threads: "unknown_protected"};
  return {
    ok: true, state: "partial", sampled_at: "2027-01-04T12:00:00Z", warnings: [],
    homes: [
      {name: "blank_home", state: "ok", total_bytes: 0, categories: {sessions: zero},
        trend: [], sqlite_home: {...sqlite, config_state: "not_set"}, hot_protection: hot},
      {name: "mixed_home", state: "partial", total_bytes: null, categories: {sessions: zero, state_sqlite: missing},
        trend: [
          {date: "2027-01-01", total_bytes: 0, categories: {sessions: 0}},
          {date: "2027-01-02", total_bytes: null, categories: {sessions: null}},
          {date: "2027-01-04", total_bytes: 4096, categories: {sessions: 4096}},
        ], sqlite_home: sqlite, hot_protection: {...hot, state: "unknown", known_threads: null}},
    ],
    volumes: [
      {name: "buffer", state: "ok", total_bytes: 1000000, used_bytes: 980000, free_bytes: 20000},
      {name: "offline", state: "unknown", total_bytes: null, used_bytes: null, free_bytes: null},
    ],
    mxc_workspaces: [{name: "sample", state: "ok", nonempty_temp_dirs: 2, total_bytes: 4096}],
  };
}

function agy(policy, variant) {
  const common = {
    guard_error: null, blocked_sessions: [], idle_sessions: [],
    project_file_exists: true, project_is_empty: true, bound_sessions_count: 0, last_cleanup: null,
  };
  const sessionReasons = ["worker_active", "worker_unverified", "native_identity_conflict"];
  const states = {
    blocked: {
      status: "blocked", cleanup_readiness: "blocked",
      cleanup_block_reasons: ["object_protected", ...sessionReasons],
      blocked_sessions: sessionReasons.map((reason, index) => ({
        reason, session_id: "sess_fixture_" + index, proc_state: "idle_unloaded",
      })),
    },
    unknown: {status: "unknown", cleanup_readiness: "unknown", cleanup_block_reasons: ["state_unverified"]},
    disabled: {status: "releasable", cleanup_readiness: "disabled", cleanup_block_reasons: ["cleaner_disabled"]},
  };
  const calendar = policy === "calendar_day";
  const enabled = variant !== "disabled";
  return {
    ok: true, enabled: true, rotation_policy: policy, rotation_tz: "Asia/Shanghai", grace_hours: 0,
    now: "2027-01-01T12:00:00+08:00", active_slot: "today",
    cleaner: {conditional_delete_available: false, live_cleanup_available: enabled,
      mode: enabled ? "cli_run_command" : "disabled", available: enabled},
    slots: [
      {...common, name: "today", project_id: "one", status: "active", is_active: true, days_since_active: 0,
        slot_role: "active_today", cleanup_readiness: "blocked", cleanup_block_reasons: ["active_slot"]},
      {...common, name: "yesterday", project_id: "two", days_since_active: 1, slot_role: "protected_yesterday",
        status: calendar ? "cooling" : "releasable", cleanup_readiness: calendar ? "blocked" : "ready",
        cleanup_block_reasons: calendar ? ["slot_cooling"] : []},
      {...common, name: "earlier", project_id: "three", days_since_active: 2, slot_role: "cleanup_eligible",
        ...states[variant]},
    ],
  };
}

async function main() {
  const ws = new WebSocket(socket);
  await new Promise((resolve, reject) => {
    ws.addEventListener("open", resolve);
    ws.addEventListener("error", reject);
  });
  let nextId = 1;
  const pending = new Map();
  ws.addEventListener("message", e => {
    const message = JSON.parse(e.data);
    const item = pending.get(message.id);
    if (!item) return;
    pending.delete(message.id);
    if (message.error) item.reject(new Error(message.error.message));
    else item.resolve(message.result);
  });
  const cdp = (method, params = {}) => new Promise((resolve, reject) => {
    const id = nextId++;
    pending.set(id, {resolve, reject});
    ws.send(JSON.stringify({id, method, params}));
  });
  const evaluate = async expression => {
    const response = await cdp("Runtime.evaluate", {expression, awaitPromise: true, returnByValue: true});
    if (response.exceptionDetails) throw new Error(JSON.stringify(response.exceptionDetails));
    return response.result.value;
  };
  const waitFor = async expression => {
    const deadline = Date.now() + waitMs;
    while (Date.now() < deadline) {
      if (await evaluate(expression)) return;
      await new Promise(resolve => setTimeout(resolve, 40));
    }
    throw new Error("UI did not reach " + expression);
  };
  const click = selector => evaluate("document.querySelector(" + JSON.stringify(selector) + ").click()");
  const exists = selector => "Boolean(document.querySelector(" + JSON.stringify(selector) + "))";
  const width = async value => cdp("Emulation.setDeviceMetricsOverride", {
    width: value, height: 900, deviceScaleFactor: 1, mobile: false,
  });
  const screenshot = async (selector, name) => {
    await evaluate("(() => { const bar = document.querySelector('.topbar');" +
      " document.querySelector(" + JSON.stringify(selector) + ").scrollIntoView({block: 'start'});" +
      " scrollBy(0, -(bar?.getBoundingClientRect().bottom || 0) - 12); })()");
    const {data} = await cdp("Page.captureScreenshot", {format: "png", fromSurface: true});
    fs.writeFileSync(output + "/" + name + ".png", Buffer.from(data, "base64"));
  };
  const geometry = async (which, viewport) => {
    const dim = await evaluate("(() => {" +
      " const el = document.querySelector(" + JSON.stringify(which) + ");" +
      " return { inner: innerWidth, overflow: el.scrollWidth - el.clientWidth," +
      " page: document.documentElement.scrollWidth - document.documentElement.clientWidth, w: el.clientWidth }; })()");
    assert.equal(dim.inner, viewport);
    assert.ok(dim.w > 250 && dim.overflow <= 1 && dim.page <= 1, JSON.stringify(dim));
    return dim;
  };
  const blockCard = '.agy-slot-card[data-slot-name="earlier"]';
  const emptyHome = '[data-ch-home="blank_home"]';
  const mixedHome = '[data-ch-home="mixed_home"]';
  const emptyDetails = emptyHome + " details[data-ch-home-details]";
  const mixedDetails = mixedHome + " details[data-ch-home-details]";
  const scopeDetails = panel + " details[data-ch-scope-details]";
  const stateBadge = mixedHome + ' [data-cat-key="state_sqlite"] .ch-cat-state .badge';
  const workerRows = slotRoot + " [data-agy-blocked-sessions]";
  const hotField = ' [data-ch-hot-protection] [data-hot-field="known_threads"]';
  const copy = {
    zh: {
      workers: ["已登记的 AGY 工作进程运行中", "已登记的 AGY 工作进程状态未核验", "原生会话身份冲突"],
      index: "仅已裁账索引", caution: "0 不推定活动线程或真实库为空\uFF0C不授清理资格",
      scope: "仅统计已裁账索引", missing: "缺样",
    },
    en: {
      workers: ["Registered AGY worker process active", "Registered AGY worker process unverified", "Native identity conflict"],
      index: "Pruned index only", caution: "0 does not imply no active threads or empty DB, nor grant cleanup",
      scope: "counts the pruned index only", missing: "No sample",
    },
  };
  const text = selector => evaluate("document.querySelector(" + JSON.stringify(selector) + ").textContent.trim()");
  const height = () => evaluate("document.querySelector('" + panel + "').getBoundingClientRect().height");
  const fold = async (selector, open) => {
    const details = "document.querySelector(" + JSON.stringify(selector) + ")";
    if (await evaluate(details + ".open") !== open) await click(selector + " > summary");
    await waitFor(details + ".open === " + open);
  };
  await control({slots_payload: agy("calendar_day", "blocked"), codex_home_status: 200, codex_home_payload: sample()});
  await cdp("Page.enable");
  await cdp("Runtime.enable");
  await width(1280);
  await cdp("Page.navigate", {url: base});
  await waitFor('document.documentElement?.getAttribute("data-i18n-ready") === "1"');
  await control({clear_requests: true});
  await click('.tab[data-tab="storage"]');
  await waitFor(exists(panel + '[data-ch-state="partial"]'));
  await waitFor(exists(blockCard + " [data-agy-eligible-protected]"));
  await click(blockCard);
  await waitFor(exists(slotRoot + " [data-agy-eligible-protected-banner]"));
  assert.equal(await evaluate("document.getElementById('btn-agy-live-open')?.disabled"), true);
  await click('.agy-slot-card[data-slot-name="yesterday"]');
  assert.equal(await evaluate("document.getElementById('btn-agy-preview')?.disabled"), true);

  const detailStates = await evaluate(
    "Array.from(document.querySelectorAll('" + panel + " details[data-ch-home-details], " +
    panel + " details[data-ch-scope-details]'), el => el.open)"
  );
  assert.deepEqual(detailStates, [false, false, false]);
  assert.ok(await evaluate(exists(emptyHome + ' [data-trend-delta="empty"]')));
  const compactHeight = await height();
  await fold(emptyDetails, true);
  assert.ok(await evaluate(exists(emptyDetails + '[open] [data-cat-key="sessions"][data-cat-state="zero"]')));
  const noTrend = await evaluate("document.querySelector(" + JSON.stringify(emptyDetails + " [data-ch-trend]") +
    ").textContent");
  assert.ok(noTrend.includes("暂无趋势样本"));
  assert.ok(await evaluate(exists(emptyDetails + ' [data-trend-points="0"]')));
  assert.equal(await evaluate("document.querySelector(" + JSON.stringify(emptyDetails + ' [data-trend-bars]') + ") !== null"), false);
  await fold(emptyDetails, false);
  await fold(mixedDetails, true);
  const expandedHeight = await height();
  assert.ok(expandedHeight > compactHeight + 60, JSON.stringify({compactHeight, expandedHeight}));
  assert.ok(await evaluate(exists(mixedDetails + '[open] [data-cat-key="state_sqlite"][data-cat-state="unknown"]')));
  assert.ok(await evaluate(exists('[data-trend-date="2027-01-01"][data-value-kind="zero"]')));
  assert.ok(await evaluate(exists('[data-trend-date="2027-01-02"][data-value-kind="missing"]')));
  await fold(mixedDetails, false);
  await fold(scopeDetails, true);
  assert.ok(await evaluate(exists(scopeDetails + "[open]")));
  await fold(scopeDetails, false);
  assert.ok(await evaluate(exists('[data-ch-volume="offline"][data-ch-volume-state="unknown"]')));
  assert.ok(await evaluate(exists('[data-ch-mxc-ws="sample"] [data-value-kind="numeric"]')));
  assert.ok(await evaluate(exists('[data-ch-sqlite-home="conflict"]')));
  const buttons = await evaluate("Array.from(document.querySelectorAll('" + panel + " button'), x => x.id)");
  assert.deepEqual(buttons, ["btn-codex-home-refresh"]);
  assert.strictEqual(await evaluate("document.querySelector('" + panel + "').getAttribute('data-readonly')"), "1");

  const dims = {};
  let unavailable;
  for (const [locale, label] of [["zh", "Codex Home 存储观测"], ["en", "Codex Home Storage"]]) {
    if (locale === "en") {
      await click("#btn-lang-en");
      await waitFor('document.documentElement.lang === "en"');
    }
    for (const viewport of [1280, 375]) {
      await width(viewport);
      await waitFor("innerWidth === " + viewport);
      const body = await evaluate("document.querySelector('" + panel + "').textContent");
      assert.ok(body.toLowerCase().includes(label.toLowerCase()), body.slice(0, 140));
      dims[locale + viewport] = [await geometry(panel, viewport), await geometry("#agy-slots-panel", viewport)];
      await screenshot(panel, locale + "-" + viewport + "-storage");
      await click(blockCard);
      await waitFor(exists(workerRows));
      const reasonText = await text(workerRows);
      for (const reason of copy[locale].workers) assert.ok(reasonText.includes(reason), reasonText);
      for (const code of ["worker_active", "worker_unverified", "native_identity_conflict"]) {
        assert.ok(!reasonText.includes(code), reasonText);
      }
      assert.equal(await evaluate("document.getElementById('btn-agy-preview')?.disabled"), true);
      assert.equal(await evaluate("document.getElementById('btn-agy-live-open')?.disabled"), true);
      await geometry("#agy-slots-panel", viewport);
      await screenshot("#agy-slots-panel", locale + "-" + viewport + "-agy");
      assert.ok((await text(emptyHome + hotField)).includes(copy[locale].index));
      assert.equal(await text(emptyHome + hotField + ' [data-value-kind="numeric"]'), "0");
      assert.ok((await text(emptyHome + " [data-ch-hot-protection] .ch-micro-note")).includes(copy[locale].caution));
      await geometry(panel, viewport);
      await screenshot(emptyHome + " [data-ch-hot-protection]", locale + "-" + viewport + "-hot-protection");
      assert.equal(await text(mixedHome + hotField + ' [data-value-kind="missing"]'), copy[locale].missing);
      await fold(mixedDetails, true);
      await fold(scopeDetails, true);
      const scope = await text(scopeDetails);
      assert.ok(scope.includes(copy[locale].scope) && /known_threads/.test(scope), scope);
      await fold(scopeDetails, false);
      await geometry(panel, viewport);
      if (locale === "en" && viewport === 1280) {
        unavailable = await evaluate("(() => {" +
          " const badge = document.querySelector(" + JSON.stringify(stateBadge) + ");" +
          " const label = document.createRange(); label.selectNodeContents(badge);" +
          " const text = label.getBoundingClientRect(); const cell = badge.parentElement.getBoundingClientRect();" +
          " return { text: badge.textContent.trim(), lines: label.getClientRects().length," +
          "   visible: text.height > 0 && text.left >= cell.left && text.right <= cell.right + 1 }; })()");
        assert.deepEqual(unavailable, {text: "Unavailable", lines: 1, visible: true});
        await screenshot(mixedDetails + " [data-ch-categories]", "en-1280-storage-expanded-unavailable");
      }
      await fold(mixedDetails, false);
    }
  }
  await click("#btn-theme");
  await waitFor('document.documentElement.getAttribute("data-theme") === "light"');
  dims.en375light = [await geometry(panel, 375), await geometry("#agy-slots-panel", 375)];
  await screenshot(panel, "en-375-storage-light");
  await fold(emptyDetails, true);
  await geometry(panel, 375);
  await fold(emptyDetails, false);
  await width(1280);
  dims.en1280light = [await geometry(panel, 1280), await geometry("#agy-slots-panel", 1280)];
  await click("#btn-lang-zh");
  await waitFor('document.documentElement.lang === "zh-CN"');
  dims.zh1280light = [await geometry(panel, 1280), await geometry("#agy-slots-panel", 1280)];
  await screenshot(panel, "zh-1280-storage-light");
  await width(375);
  dims.zh375light = [await geometry(panel, 375), await geometry("#agy-slots-panel", 375)];

  await control({slots_payload: agy("grace_hours", "unknown"), clear_requests: true});
  await click("#btn-agy-slots-refresh");
  await waitFor(exists('[data-agy-rotation-policy="grace_hours"]'));
  await click('.agy-slot-card[data-slot-name="yesterday"]');
  assert.equal(await evaluate("document.getElementById('btn-agy-preview')?.disabled"), false);
  await click(blockCard);
  assert.equal(await evaluate("document.getElementById('btn-agy-preview')?.disabled"), true);
  assert.equal(await evaluate("document.getElementById('btn-agy-live-open')?.disabled"), true);

  await control({slots_payload: agy("calendar_day", "disabled")});
  await click("#btn-agy-slots-refresh");
  await waitFor(exists(slotRoot + " [data-agy-cleanup-disabled-banner]"));
  assert.equal(await evaluate("document.getElementById('btn-agy-preview')?.disabled"), true);

  const legacy = agy("grace_hours", "blocked");
  delete legacy.rotation_policy;
  for (const slot of legacy.slots) {
    delete slot.slot_role;
    delete slot.cleanup_readiness;
    delete slot.cleanup_block_reasons;
  }
  await control({slots_payload: legacy});
  await click("#btn-agy-slots-refresh");
  await waitFor("!document.querySelector('" + slotRoot + " [data-agy-slot-contract]')");
  await click('.agy-slot-card[data-slot-name="yesterday"]');
  assert.equal(await evaluate("document.getElementById('btn-agy-preview')?.disabled"), false);
  assert.equal(await evaluate("document.getElementById('btn-agy-live-open')?.disabled"), true);

  await control({codex_home_status: 503, codex_home_payload: {ok: false, error: "placeholder"}});
  await click("#btn-codex-home-refresh");
  await waitFor(exists(panel + '[data-ch-state="error"]'));
  assert.ok(await evaluate(exists("#agy-slots-panel .agy-slot-card")));

  await control({codex_home_status: 404});
  await click("#btn-codex-home-refresh");
  await waitFor(exists(panel + '.hidden[data-ch-state="not_found"]'));
  assert.ok(await evaluate(exists("#agy-slots-panel .agy-slot-card")));
  const observed = (await control()).requests;
  assert.ok(observed.some(call => call.path === storagePath && call.method === "GET"));
  assert.ok(observed.filter(call => call.path === storagePath).every(call => call.method === "GET"));
  assert.ok(observed.every(call => call.method === "GET"), JSON.stringify(observed));
  console.log(JSON.stringify({dims, compactHeight, expandedHeight, unavailable,
    checks: ["dual-language", "themes", "collapsed-details", "zero/missing", "empty-trend",
      "pruned-index-only", "worker-and-identity-reasons", "read-only", "hourly", "guarded", "legacy-fields", "legacy-404", "503"]}));
  ws.close();
}

main().catch(error => {
  console.error(error);
  process.exit(1);
});
"""


def test_codex_home_and_slot_readiness_in_isolated_browser(tmp_path, chromium_layout):
    node, socket = chromium_layout
    output = Path(os.environ.get("AB_V021_SCREENSHOT_DIR", str(tmp_path / "screenshots")))
    output.mkdir(parents=True, exist_ok=True)
    server, thread, _shared = _start_synthetic_server()
    try:
        script = tmp_path / "v021-layout.cjs"
        script.write_text(_BROWSER, encoding="utf-8")
        base = f"http://127.0.0.1:{server.server_address[1]}"
        run = subprocess.run(
            [node, str(script), socket, base, str(output)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=40,
            check=False,
        )
        assert run.returncode == 0, f"Isolated browser checks failed:\n{run.stdout}\n{run.stderr}"
        result = json.loads(run.stdout)
        assert len(result["dims"]) == 8
        (output / "layout.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()
