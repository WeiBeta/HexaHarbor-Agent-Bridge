# Coordinator setup for HexaHarbor Agent Bridge

Codex, Cursor, Kimi Code, ZCode, Grok Build, Claude Code, and Devin can all act as the coordinator. Register the same stdio server in whichever host you use. Devin Desktop needs no entry of its own: Devin imports `~/.cursor/mcp.json` and the Cursor / Claude skill directories (`read_config_from.cursor`, on by default; `devin mcp list` shows what it picked up), so a Cursor setup is enough. The same product can also be a worker (Grok Build, Claude Code, Codex CLI, and Devin CLI are); those are different processes and different session roles.

## Install

```powershell
uv tool install git+https://github.com/WeiBeta/HexaHarbor-Agent-Bridge.git
```

Then register the MCP server in the coordinator. Startup does not install skills by default. Set `[server] auto_install_skill = true` to opt in, or explicitly run `agent-bridge install-skill`. Opted-in startup skips nested workers and refreshes only when the bundle changes. `agent-bridge upgrade` still refreshes existing skill copies; back up local edits before upgrading. Need [uv](https://docs.astral.sh/uv/) first.

### Work tickets and local records

**Discover Antigravity models:** call `list_agents({"include_models": true})` and find the
Antigravity row. Its `model_catalog.models` contains exact `id` / display `label` pairs from
the selected CLI's current `agy models` output. On timeout, failure or unrecognized output
the catalog is `unknown`, not a fallback list. Ordinary `list_agents({})` skips this extra query.
To select an entry with `dispatch_task` or `dispatch_ticket`, pass its full ID as `model`;
omit **both** `effort` and `session_id` to start fresh without inheriting an old session's settings.
For example, if advertised, `gemini-4-neon-high`, `gemini-4-neon-xhigh` and
`gemini-pro-orchestrator-neon` are distinct. The unsuffixed `gemini-pro-orchestrator` is
the Carbon orchestrator, not a Neon alias. Catalog availability is not a completed model turn.

`dispatch_ticket` combines dispatch, bounded waiting (480 seconds by default), and result collection. Keep its wait below the host MCP timeout. A `timed_out` response does not cancel or restart the worker: use its `task_id` with `wait_task` and `get_result`. Until the terminal state is durably committed, public task reads show the turn in flight. A pending result has no deliverable text or complete artifact and cannot be acknowledged. A timeout can also mean finalization is still pending. Wait again on the original task ID, never redispatch merely because of that timeout. A peer can also wait for current-protocol tasks in the same Bridge home. Process control stays with the dispatcher. A retained UUID `request_id` deduplicates identical submissions, not different work tickets.

State settlement commits the outcome before the public receipt appears.
Read only the final `receipts/<task_id>.json`. A `.json.pending` file is a draft.
Recovery preserves contradictory drafts or older premature receipts under
`.uncommitted-<id>` for inspection. If a worker disappears before settlement,
check the last observed tool and its effects before deciding whether to retry.
An online inbox reader can detect confirmed writer exits in the same home.
An inaccessible process or partial owner identity alone cannot establish an exit.

Terminal receipts are written atomically to `$AGENT_BRIDGE_HOME/receipts/<task_id>.json` (default `~/.agent-bridge/receipts/`). A missing `receipt_path` is not evidence that the worker failed or never ran. Results, transcripts, and receipts are **plaintext local files**, not encrypted shadow storage; keep this runtime home outside Git and review any material before sharing it.

For Antigravity, `[agents.antigravity]` accepts `agy_mode` (default `"auto"`), `agy_sandbox` (default `false`), and `skip_permissions` (default `false`). These select CLI flags. `[server] enabled_agents = ["antigravity", "codex"]` can restrict available workers. An empty list exposes all configured workers.

### Result integrity

A new terminal receipt and `get_result` (also returned by `dispatch_ticket`)
carry `result_bytes` and lowercase `result_sha256` for the file committed to
that ticket. These describe the original UTF-8 bytes, including empty strings,
Unicode and original newline bytes. Pending tickets disclose no result. The
receipt records the expected values at settlement; `get_result` compares the
whole file with those values before returning a page. Use all pages from the
same task and fingerprint. Concatenate the text exactly, UTF-8 encode it, then
check the byte count and digest. Cursor offsets are Unicode character offsets.
`result_complete=true` attests to the stored artifact, so keep reading while
`has_more=true` to complete collection.

| `result_integrity` | What the caller received |
| --- | --- |
| `verified` | A slice of an intact original result. The recorded task status still determines success. |
| `legacy_unverified` | A slice of the historical file without a recorded fingerprint. Both fingerprint fields are null. |
| `missing` / `mismatch` / `unavailable` | The available state text only. Treat it as partial. If present, the fingerprint describes the original file, never this state text. |

Existing Codex final-answer range evidence remains separate. Older files with
a valid Codex range locator can still verify against the locator's original
full-result digest. Their generic fingerprint fields remain null.

### Read-only dispatch

1. Explicitly set the top-level Boolean `readonly` on `dispatch_task` or
   `dispatch_ticket`. On Windows MXC, Codex `true` requests OS-enforced write
   prevention through `--sandbox read-only` and disables approvals. An
   unsupported or rejected launch stops the ticket.
2. Antigravity and other non-Codex protocols refuse `true` before dispatch.
   Use `false` for a contractual review only on a new ticket that explicitly
   accepts this host-verified boundary. When the user requires OS enforcement,
   do not substitute a contractual review.
3. Freeze a fixed-revision disposable copy for the ticket. Keep the worker
   away from the original workspace.
4. Exclude `.git`, linked Git metadata, reparse points, hard links and any
   path that can write through to the original or another workspace.
5. Set an empty write set inside and outside the copy. No file reports,
   builds, commits or auxiliary writes are permitted by the ticket.
6. Require findings in the final response only.
7. At the host, compare complete before/after manifests and per-file SHA-256,
   including ignored, added and deleted files. Use Bridge's
   `snapshot_workspace` evidence as a supplementary check. An `unavailable`
   snapshot does not override a complete, unchanged host manifest.
8. Stop acceptance on a difference, an observed outside effect or missing
   host evidence. Keep the original result and evidence. Do not re-submit the
   rejected or uncertain request in another form. A zero net difference shows
   the observed end state only. Temporary writes and effects outside the
   observed boundaries remain unproven. OS enforcement requires separate proof.

### Antigravity terminal sandbox

Add this under the Antigravity worker configuration in `agents.toml` and
restart Bridge.

```toml
[agents.antigravity]
agy_shell_sandbox = true
agy_mode = "accept-edits"
```

Keep `skip_permissions = false`, the default. Bridge requests `--sandbox`
and the session-specific `proceed-in-sandbox` approval policy on both new
turns and continuations. R2 still uses its selected empty project and the
requested worktree. Ordinary file creation, editing, and deletion in a
writable workspace remain available. With `agy_shell_sandbox` omitted or
false, the existing `agy_sandbox` option still only supplies the CLI flag.

The effective AGY policy still applies. Bridge preserves existing deny,
ask, and allow rules. Explicit `command` or organization `unsandboxed`
allow rules can permit execution outside the terminal sandbox. Project
folders, `--add-dir`, and `write_file` grants can provide additional
writable roots alongside temporary directories and build caches. Built-in
editing, MCP, and plugins run under their own controls. [CLI sandbox](https://antigravity.google/docs/sandbox/?tab=cli) [CLI permissions](https://antigravity.google/docs/permissions/?tab=cli)

An inline `--settings` object keeps its other keys when Bridge adds the
tool permission. An existing `--settings` file can be used directly when
it declares `"toolPermission": "proceed-in-sandbox"`. Bridge leaves that
file in place. Conflicting settings, duplicate settings arguments, an
explicit permission bypass, or a CLI profile set to `request-review` or
`strict` produce an `agy_shell_sandbox_conflict` before the prompt is sent. [CLI settings](https://antigravity.google/docs/settings/?tab=cli)

`list_agents`, `check_task`, `get_result`, and completed task receipts expose
`agy_shell_sandbox`. The dashboard can read the same field from
`GET /api/records` and `GET /api/records/<task_id>`. Historical records may
omit it. Live task states are `off`, `requested`, and
`configuration_conflict`. If a saved status uses an unrecognized format,
the records API reports `state: "unknown"` and `actual: "unknown"` while
preserving the task and its usage totals.
`actual` is `unknown` for a request unless AGY reports unavailability
(`reported_unavailable`). `notices` records observations such as changed
approval mode, missing init, or a tool denial. Inspect
`observed_permission_mode` for the CLI's reported label. A successful
headless response can accompany a denied tool action, and the exit code or
init label alone leaves actual isolation unknown. [Headless CLI](https://antigravity.google/docs/cli/headless/)

### Explicit task workspaces

Give both dispatch tools the assigned existing workspace as an absolute `cwd`. For a follow-up, reuse the bound workspace and session ID.

On Windows, the local `agents.toml` overlay can opt in to managed workspace checks:

```toml
[server]
managed_work_root = "X:/Workspaces"
managed_volume_id = "01234567-89ab-4cde-8123-456789abcdef"
```

Replace both examples with the designated root and its actual Windows volume GUID. Omit both to keep the original path checks. On startup, Bridge reads the pair and reports it under `coordinator` in `list_agents`. A dispatch to a managed workspace requires a direct directory on the expected volume. Bridge rejects missing paths, an unreadable or mismatched volume, reparse points and indirect paths that enter or leave the managed root. It never creates a workspace or chooses a fallback. Explicit workspaces outside the managed root retain the original path contract. This checks workspace selection at admission. Worker filesystem permissions are unchanged.

For a fixed volume or an optional VHDX, see the [Windows deployment guide](docs/windows-managed-workspaces.md). It covers drive identity, verified boot attachment, and rollback.

Put the local policy pointer in `[coordinator].instructions`. Append it to existing instructions, or read the current value in `list_agents` and merge it before calling `set_preferences`, which replaces the text. Keep actual root and volume values in the local overlay.

### Observe dedicated Codex storage

In the local Bridge `agents.toml`, register only dedicated Codex homes, exact managed MXC workspaces and the volumes you want the dashboard to observe. This example uses placeholder paths. Names are short display identifiers containing ASCII letters, digits, underscores or hyphens.

```toml
[[storage_observation.codex_homes]]
name = "mxc_a"
path = "C:/Example/Codex-MXC-A"
# Set this in the ordinary dashboard when the worker uses a different Bridge Home.
bridge_home = "C:/Example/Bridge-MXC-A"

[[storage_observation.volumes]]
name = "buffer"
path = "E:/"
# Optional on Windows. Pin this to the known physical or mounted volume ID.
volume_id = "01234567-89ab-4cde-8123-456789abcdef"

[[storage_observation.mxc_workspaces]]
name = "audit"
path = "E:/Work/Example/Exact-Ticket-Workspace"
volume_id = "01234567-89ab-4cde-8123-456789abcdef"
```

For thread retention, register the same dedicated Codex Home in the worker's own Bridge configuration, with `bridge_home` omitted or set to that exact Bridge Home, then restart that worker's Bridge when appropriate. This setting observes a launch's effective `CODEX_HOME` selection. To configure the worker's actual home, continue to use the existing launcher or agent configuration. The personal default `~/.codex`, indirect paths and unhealthy or unverified volumes are excluded from observation.

The dashboard's `GET /api/storage/codex-home` accepts no parameters. It reports metadata totals, age buckets and up to 30 UTC daily samples. Across multiple registered homes it reports logical bytes, including SQLite companion files, and never reads rollout or database content. The single configuration inspection reports the presence or apparent conflict of `sqlite_home`; a known `--ignore-user-config` launch request does not establish where Codex opened its database. A changed metadata revision marks a prior sample stale. Comparison does not make the sample a cleanup authorization.

Registry saves the private `codex_thread_refs.json` before it drops a known Codex association from Bridge history. The index stores the verified native ID and hashed Home identity with minimum task and session evidence. If the binding, index or write cannot be verified, that association remains in history and unrelated work can continue. Retention is at least 30 days from the last observed association. Eligibility to expire an index entry also requires cleared holds, no active or unacknowledged work, and positive confirmation that the native object is gone or was independently confirmed archived. Version 0.2.1 has no source for the last confirmation, so it keeps entries past that date and treats untracked native objects as protected. The dashboard shows indexed threads only. Observation never moves, archives or deletes native data and storage errors never gate task admission.

### Antigravity empty-project slots

Slot rotation is off by default. When enabled through `[agents.antigravity.agy_slots]`, the first turn selects today's configured project in `rotation_tz`. Each slot needs its own UUID and a registration with the matching document ID. Bridge accepts the explicit empty resource forms `{}` and `{"resources": []}`. Resuming a native conversation keeps its existing identity. A retry after a confirmed pre-launch failure keeps the original project, including after midnight or a Bridge restart. If Bridge cannot verify the original binding, it refuses the retry. A marked binding without a saved native ID stays protected for review if an earlier turn may have launched or the available records cannot account for prior reuse. Before each AGY admission, a running Bridge checks agents.toml for changes to the slot settings. New conversations use the updated slot mapping. After a slot is reassigned or rotation is disabled, a previously bound conversation can resume by its stored native ID even if its former registration is gone. Its historical binding and the ownership and cleanup guards still apply.

`rotation_policy = "grace_hours"` is the default and retains the elapsed-hour slot cooldown. Opt in to `rotation_policy = "calendar_day"` with exactly three slots and your chosen `rotation_tz`, for example `"Asia/Shanghai"`. The local date determines today's active slot, yesterday's protected slot and the slot from two days ago that can be considered for cleanup. Bridge computes these roles when needed and starts no scheduled cleanup. Every native preview and live cleanup uses a UTC object cutoff at least 24 elapsed hours old, or older if `grace_hours` is greater. This applies across daylight-saving changes and when there are no idle bindings. Setting `cleaner_mode = "disabled"` keeps the roles visible and disables native preview and cleanup.

All participating Bridge processes must use this admission protocol. The first admission binds a project to one Bridge home and its state generation under the OS profile's `.agent-bridge/agy_slot_owners/`. Bridge saves the queued turn and then records the possibility of launch on disk before it starts the worker. A consistent native identity for a bound turn is saved as soon as the adapter verifies it. If identity persistence fails after launch, Bridge stops the accepted turn and keeps the transcript evidence for review. A verified saved identity stays available across a restart. Conflicting identities block automatic continuation and native cleanup. Unreadable state, a mismatched owner or an unconfirmed cleanup also blocks conflicting work. A new Bridge home needs a successful Registry startup to establish its initial state.

**Repairing a stopped slot.** Run `agent-bridge agy-slots doctor` to inspect the configured projects, ownership and outstanding operations. Close AGY CLI processes and finish or end the blocking Bridge sessions. `agent-bridge agy-slots reconcile --confirm` restores a missing state generation from matching owners, or releases an operation whose matching receipt confirms its outcome. Each repair target must be explicitly empty and owned by the current Bridge home. A fresh slot with no owner or prior usage stays unclaimed while other slots recover. A removed project with an unresolved operation stays protected; doctor lists its operation ID. To repair that project, restore its registration and configuration first.

For divergent generations or a crashed operation with an unknown outcome, run `agent-bridge agy-slots reconcile --force-reset --confirm`. It prints the outstanding operation summary before applying the reset and records the original ownership and reported outcomes in `agy_slots/cleanup_receipts.json`. This keeps the project UUIDs and conversation history. Edit agents.toml by atomic replacement when possible. To disable rotation, set enabled to false or remove the slot section. An empty file during an in-place edit blocks new AGY admissions while rotation is enabled. An interrupted delete still has an unknown outcome. Run doctor again after recovery.

**Windows residual quarantine.** The dashboard shows the bytes and file count in the local residual quarantine. `GET /api/agy/slots` exposes them as `quarantine_bytes` and `quarantine_entries`. `quarantine_complete: false` means the measured values are lower bounds. Set `quarantine_retention_days` under `[agents.antigravity.agy_slots]` to control automatic expiry (default 7 days, 0 disables it). The dashboard checks at startup and following a completed or partially completed live cleanup. Age is measured from the later of the operation receipt time and the operation directory's modification time.

To clear verified quarantine data immediately, send `POST /api/agy/slots/quarantine/clear` with `{"confirm":"CLEAR"}`, the dashboard's exact Origin and its `X-Bridge-CSRF` token. Inspect `result.kept` for directories the operation retained. Entries with missing attribution, unfinished cleanup or indirect paths stay on disk. The receipt counts the files and logical bytes removed.

**Dashboard API.** `GET /api/agy/slots` reports the daily schedule and guard state. Each slot has a date-based `slot_role`, a separate `cleanup_readiness` and machine-readable `cleanup_block_reasons`. A slot with `status: "unknown"` has a `guard_error`. A null `bound_sessions_count` means the count could not be established. `cleaner.live_cleanup_available` reports whether live cleanup is configured and the runner is available. For a live action, also require a `releasable` slot and handle any conflict at submission. `cleaner.conditional_delete_available` stays false. The official `DeleteConversation` request accepts a conversation ID after a separate inventory. Server behavior if the conversation resumes in between is unknown.

`POST /api/agy/slots/cleanup` requires the dashboard's exact HTTP origin, loopback Host and `X-Bridge-CSRF`. Preview with `{"slot":"blue","dry_run":true}`. The worker lists the target project and reports old, idle candidates in `eligible_ids`, `would_delete_ids` and `would_delete`. Each preview or cleanup that launches AGY attempts to create its own control conversation. The worker excludes itself. Repeated previews can accumulate control conversations. Older ones can qualify on a later live run.

After cooldown, an unloaded binding can enter `idle_sessions` when it has a native ID, no worker or pending task, and its last activity and task completions are older than both 24 hours and the configured grace period. Review `closing_sessions` in the preview for the bindings whose native conversations also qualify. Preview leaves them resumable.

A completed native preview can have zero eligible conversations or still be blocked. Its result is separate from whether live cleanup is available.

#### Release selected Bridge continuations

A bound continuation is eligible when it has no queued or running task and no live worker or spawning/ready/busy process state. Hourly mode requires an inactive slot that has cooled for at least 24 hours or the longer configured grace period. Calendar mode requires the cleanup-eligible role. In both modes, the binding's last activity and every associated task completion must be verifiably older than both 24 hours and the configured grace period. Hourly mode previously allowed earlier manual releases. Bindings with missing or unverified activity may remain protected indefinitely. Bridge-only release is available independently of the native cleaner. Review each binding’s last activity, native ID presence and last task status. In the dashboard, select individual rows and type the exact slot name. This releases only the selected Bridge continuations and retains the task history and AGY conversations. A successful release invalidates the previous preview. Request a fresh preview before any live cleanup.

History still present when a binding is manually released stays readable after restarts. Bridge retains its session index, task and request records, and existing transcript, result and receipt files outside the ordinary history limits. Storage can grow as more bindings are manually released. Earlier closure markers keep their original retention behavior, as do closures produced by native cleanup.

The CLI uses the same candidate calculation and verifies the same selected snapshots. List and review first, then supply one option per selected binding:

```text
agent-bridge agy-slots list-bindings blue
agent-bridge agy-slots release-bindings blue --project-id <project-id> --confirm blue --binding <session-id>=<snapshot>
```

The HTTP dashboard routes expose the same contract. `GET /api/agy/slots` returns each slot’s `binding_release.candidates` and reports unverifiable worker records separately. Send `POST /api/agy/slots/bindings/release` with the dashboard Origin and CSRF token, the `slot`, `project_id`, exact current slot name as `confirm`, and an explicit `bindings` array of selected `session_id` and `snapshot` pairs. The project UUID identifies its bindings after a slot rename. A stale or no longer eligible selection is rejected atomically. Refresh and review the new state before trying again. The previous separate interrupted/failed confirmation payloads no longer apply.

Reconnect older Bridge clients after upgrading and before releasing bindings or running live cleanup so all writers honor closed bindings. Live cleanup permanently deletes eligible conversations. Send `{"slot":"blue","dry_run":false,"confirm":"blue","preview_operation_id":"<operation_id from the latest preview>"}` after confirmation. The preview ID is required for idle bindings. Bridge rechecks the bindings and all preview targets before the first delete. A missing or newly ineligible target stops the run. New candidates wait for another preview. Only acknowledged deletes end the corresponding bindings, listed in `closed_session_ids`. Closed bindings follow normal history retention. A Windows residual can still require separate file recovery.

Under the project admission lock, Bridge checks the process list before launching the cleaner. Any exact case-insensitive `agy.exe` basename blocks launch. The desktop `Antigravity.exe` can stay open. Keep independent AGY CLI sessions closed throughout cleanup, typically 15–60 seconds. A new external CLI can start after the snapshot because it does not participate in the Bridge lock.

A process conflict returns HTTP 409 with the matching PIDs and basenames. This example uses fictional PIDs.

```json
{"outcome":"not_started","errors":["agy_cli_running"],"blocking_processes":[{"pid":4011,"name":"agy.exe"},{"pid":4077,"name":"AGY.EXE"}]}
```

`agy_cli_process_list_failed` means Bridge could not enumerate PIDs. `agy_cli_process_name_unavailable` means the scan could not read every remaining name. In that case, `blocking_processes` contains the matches it did observe. Neither case starts a cleaner. GET and preview omit the process check.

| Response | Consumer behavior |
| --- | --- |
| 200, `completed` or `partial` | Display the confirmed counts, IDs and structured errors. Partial previews can report candidates seen before a later page failed. For live cleanup, `deleted` and `deleted_ids` count only acknowledged deletes. `rejected_delete_ids` lists explicit service rejections. |
| 400 / 403 | Correct the input or supply a matching Origin and CSRF token. |
| 409, `not_started` | Display the guard or process conflict. |
| 502, `failed` | A known failure occurred with no confirmed progress in the requested operation. Display the safe cause. |
| 502, `unknown` | Completion is uncertain and the project stays held. A lost delete acknowledgement stops further deletes. A valid worker receipt lists that request in `unconfirmed_delete_ids` and preserves previously acknowledged deletions. With `counts_confirmed: true`, `deleted` is the confirmed count and actual deletions may be higher. With `counts_confirmed: false`, the counters are null. |

The server records an `operation_id` before launching. On reconnect, GET returns the latest operation across all projects in the top-level `last_cleanup`. A slot's own `last_cleanup` matches both its name and project UUID, and is null until that binding has a receipt. Reassigning the name preserves the previous project's most recent receipt. Check `unconfirmed_operation_id` for outstanding work. Concurrent receipt updates commit under a shared lock. An interrupted server leaves `outcome: "unconfirmed"` until reconciled. If a matching worker receipt arrives later, GET includes its confirmed counts and `late_worker_receipt: true` while keeping the project held. Closing a page does not cancel execution. If `receipt_saved` is false, keep the terminal response and surface `receipt_error`. For an unresolved hold, preserve the operation receipt and its workspace under `$AGENT_BRIDGE_HOME/agy_slots/runs/` for local inspection. Establish the worker outcome and process termination before releasing the hold. The server does not automatically retry or release it on age. A pre-upgrade cleanup receipt is displayed as `historical_unverified`.

## Resolve the Agent Bridge executable

Hosts must launch a real executable. A PowerShell function named `agent-bridge` is not resolved by ZCode or Grok child processes.

```powershell
Get-Command agent-bridge | Select-Object -ExpandProperty Source
```

If that prints nothing, install first (see above). Paste the printed path into the host config. Do not invent a home-directory path.

A clone is only for people changing Bridge itself. Pointing MCP at `uv --directory … run --no-sync agent-bridge` still works; `--no-sync` is required on Windows because a live instance locks `.venv\Scripts\agent-bridge.exe`.

## Register the MCP server (Codex)

From a trusted project, or edit `%USERPROFILE%\.codex\config.toml`:

```powershell
$bridge = Join-Path (uv tool dir --bin) 'agent-bridge.exe'
codex mcp add agent_bridge -- $bridge
```

Use the full path so Codex does not have to inherit `PATH`. Then add the tuning keys. Codex **clears** the MCP child environment, so list every variable workers need:

```toml
[mcp_servers.agent_bridge]
command = "C:\\Users\\YOU\\.local\\bin\\agent-bridge.exe"
startup_timeout_sec = 30
tool_timeout_sec = 600
supports_parallel_tool_calls = true
default_tools_approval_mode = "approve"
env_vars = [
  "HTTP_PROXY",
  "HTTPS_PROXY",
  "ALL_PROXY",
  "NO_PROXY",
  "AGENT_BRIDGE_HTTP_PROXY",
  "DSH_HOME",
  "SSL_CERT_FILE",
]
```

The `command` above is the `uv tool` shim. If `uv tool dir --bin` is not `%USERPROFILE%\.local\bin`, use that directory instead.

DSH does **not** require `DEEPSEEK_API_KEY`. It uses whatever provider the user already configured in DSH (`%USERPROFILE%\.dsh\settings.yaml` and `.credentials.yaml`). Add extra key names to `env_vars` / `[env.inherit]` only if that user's DSH `apiKeyEnv` points at a process environment variable instead of the credentials file.

Current `dsh` releases serve ACP through the built-in `dsh --profile acp` profile. Bridge prefers that profile when `@deepseek-ai/dsh-acp-app` is present in the installed dsh package. Older dsh releases can use the published `@deepseek-ai/dsh-acp-demo` package. Discovery order: `DSH_ACP_BIN`, native dsh ACP, PATH `dsh-acp-demo`, the user's npm global prefix, `$AGENT_BRIDGE_HOME/dsh-acp`, then a *built* `$DSH_HARNESS` checkout.

```powershell
npm install -g @deepseek-ai/dsh-acp-demo
# or, without writing the global prefix:
.\.venv\Scripts\python.exe scripts\install_dsh_acp.py
```

The helper writes `$AGENT_BRIDGE_HOME/dsh-acp` (default `~/.agent-bridge/dsh-acp`) and installs the ACP peers the cordis file imports. Bridge copies that cordis file next to the chosen `node_modules` so ESM can resolve plugins. An unbuilt checkout `src/bin.ts` is ignored unless `tsx` is installed. DSH persistence is `$AGENT_BRIDGE_HOME/dsh-sessions/<session_id>` so a user project does not get `./.sessions`. `get_result.files_changed` is a turn-scoped workspace diff, not only ACP tool_call events (DSH often sends none). It is capped at 200 paths; `files_changed_total` / `files_changed_truncated` tell you when to fall back to `git status`. `files_changed_state` is `pending` until that diff runs, `collected` when an empty list is a confirmed zero, and `unavailable` if collection could not run. `files_changed` lists only paths inside the task `cwd`; worker-reported paths outside it land in `files_outside_cwd` (absolute, capped the same way, `files_outside_cwd_total`). `.agent-bridge` and Windows junctions are not scanned.

Restart Codex after editing `config.toml`.

Inspect what Bridge reconstructed:

```powershell
agent-bridge --env
```

## Register the MCP server (Cursor)

`%USERPROFILE%\.cursor\mcp.json` applies to every project; `<repo>\.cursor\mcp.json` applies to one repo:

```json
{
  "mcpServers": {
    "agent-bridge": {
      "command": "C:/Users/YOU/.local/bin/agent-bridge.exe"
    }
  }
}
```

- Use the same full path `uv tool` installed. If you still launch from a checkout, keep `--no-sync` (see Install).
- Cursor usually picks up `mcp.json` edits without a restart, though the docs still recommend restarting after changes. If the server gets stuck in an error state after a failed spawn, rename the server key — a new identity forces a fresh connection; a full Cursor restart also works.
- Cursor forwards more of the desktop environment than Codex, but Bridge rebuilds proxy/env itself either way; `agents.toml [env]` still applies.
- Cursor's MCP tool timeout is around one minute (not configurable like Codex `tool_timeout_sec`). From Cursor, call `wait_task` with `timeout_sec` ≈ 45 and loop; the default 180 gets killed by the host first.

## Register the MCP server (Kimi Code)

`%USERPROFILE%\.kimi-code\mcp.json` applies to every project; `<repo>\.kimi-code\mcp.json` applies to one repo:

```json
{
  "mcpServers": {
    "agent-bridge": {
      "command": "C:/Users/YOU/.local/bin/agent-bridge.exe",
      "toolTimeoutMs": 600000,
      "startupTimeoutMs": 60000
    }
  }
}
```

- Kimi Code's default single-tool-call timeout is 60 s, so a default `wait_task(timeout_sec=180)` gets killed by the host. `toolTimeoutMs` is the per-server override; `[mcp] tool_timeout_ms` in `config.toml` or `KIMI_MCP_TOOL_TIMEOUT_MS` moves the global default. With the value above, `wait_task` behaves like it does under Codex; without it, pass ≈ 45 and loop.
- Kimi asks for approval per MCP tool call unless the run is in YOLO mode. To pre-approve Bridge only, add to `%USERPROFILE%\.kimi-code\config.toml`:

```toml
[[permission.rules]]
decision = "allow"
pattern = "mcp__agent-bridge__*"
```

- A project-level `.kimi-code/mcp.json` only activates after you trust the folder at the workspace trust prompt.
- Servers added mid-session do not join open sessions. Restart `kimi` after editing `mcp.json`.

## Register the MCP server (ZCode)

ZCode has **three** JSON shapes. Do not mix them.

1. Settings → MCP → 新建 → **完整配置** accepts a bare server map:

```json
{
  "agent_bridge": {
    "type": "stdio",
    "command": "C:\\ABSOLUTE\\PATH\\agent-bridge.exe",
    "args": [],
    "timeoutMs": 600000
  }
}
```

2. The same dialog also accepts an `mcpServers` wrapper:

```json
{
  "mcpServers": {
    "agent_bridge": {
      "type": "stdio",
      "command": "C:\\ABSOLUTE\\PATH\\agent-bridge.exe",
      "args": [],
      "timeoutMs": 600000
    }
  }
}
```

3. The on-disk native file is a different object. Do **not** paste the dialog JSON into this file unchanged:

```json
{
  "mcp": {
    "servers": {
      "agent_bridge": {
        "type": "stdio",
        "command": "C:\\ABSOLUTE\\PATH\\agent-bridge.exe",
        "args": [],
        "timeoutMs": 600000
      }
    }
  }
}
```

- User file: `%USERPROFILE%\.zcode\cli\config.json` (`mcp.servers`).
- Workspace file: `<project>\.zcode\config.json` (`mcp.servers`).
- `timeoutMs` is milliseconds. 600000 leaves room for `wait_task` default 180 s. Without it, poll about 15–20 s.
- If a `.zcode` file in the **same scope** already lists any MCP server, ZCode skips that scope's `.agents/mcp.json` entirely. The two sources are not merged.
- After saving, confirm the server is enabled under **Settings → MCP 服务器** (configured-MCP group). Agent Bridge is a hand-added stdio server, not a marketplace plugin — it will not appear under 设置 → 插件 / 插件市场. Official: [MCP](https://zcode.z.ai/cn/docs/mcp-services), [Plugin](https://zcode.z.ai/cn/docs/plugin), [Skill](https://zcode.z.ai/en/docs/skill).
- Native user skills live in `%USERPROFILE%\.zcode\skills`. Bridge writes `agent-bridge` there only when skill installation is requested or opted in.

## Register the MCP server (Grok Build)

Project file `<project>\.grok\config.toml` or user file `%USERPROFILE%\.grok\config.toml`:

```toml
[mcp_servers.agent_bridge]
command = 'C:\ABSOLUTE\PATH\agent-bridge.exe'
args = []
enabled = true
startup_timeout_sec = 30
tool_timeout_sec = 600

[[permission.rules]]
action = "allow"
tool = "mcp"
pattern = "agent_bridge__*"
```

- `startup_timeout_sec` / `tool_timeout_sec` are seconds. Official Grok default for tools is 6000; 600 is the Agent Bridge recommendation so `wait_task` default 180 s has headroom. If the host still kills the call, poll about 30–45 s.
- Permission rules use the official verbose `[[permission.rules]]` form. MCP tools are named `{server}__{tool}` (for example `agent_bridge__dispatch_task`).
- Project files may contain MCP servers and permission rules. `[ui] permission_mode` is a user-level setting — do not put it in a project example.
- Grok also discovers the coordinator skill from `%USERPROFILE%\.agents\skills` if installed. It reads `~/.grok/skills` too; Bridge does not need a second copy. Official: [MCP](https://docs.x.ai/build/features/mcp-servers), [permissions](https://docs.x.ai/build/features/permissions), [skills](https://docs.x.ai/build/features/skills-plugins-marketplaces).
- Grok also merges `~/.cursor/mcp.json` and project `.cursor/mcp.json` below `config.toml` ([compat](https://docs.x.ai/build/features/mcp-servers)). That second server is usually named `agent-bridge` (hyphen). To test the native `[mcp_servers.agent_bridge]` block only, set `[compat.cursor] mcps = false` (and `[compat.claude] mcps = false` if needed). `grok inspect` shows each server's origin.
- Grok as a **worker** is a different process. If that worker inherits this MCP config, the nested Bridge has dispatch, preference updates, cancel, and session shutdown disabled: `dispatch_enabled=false`, and nested `dispatch_task` / `set_preferences` / `cancel_task` / `end_session` are rejected. It also uses a `nested/` subdirectory of `AGENT_BRIDGE_HOME` so it cannot share the coordinator's `state.json`. A host that env-clears the MCP child drops both the worker-context mark and that home override; Grok's stdio MCP does not env-clear.

CLI checks:

```powershell
grok mcp list
grok mcp doctor agent_bridge
grok inspect
```

CLI add (still use the resolved absolute exe):

```powershell
grok mcp add agent_bridge -- "C:\ABSOLUTE\PATH\agent-bridge.exe"
```

## Register the MCP server (Claude Code)

Claude Code has **two** on-disk files. Do not put `mcpServers` in `settings.json`.

1. Project file `<project>\.mcp.json` (shared with the repo; this is what `scripts/setup_lab.py` writes):

```json
{
  "mcpServers": {
    "agent-bridge": {
      "type": "stdio",
      "command": "C:/ABSOLUTE/PATH/agent-bridge.exe",
      "args": [],
      "timeout": 600000
    }
  }
}
```

2. User file `%USERPROFILE%\.claude.json` top-level `mcpServers` (all projects). Local scope (the `claude mcp add` default) nests the same object under that project's path in `~/.claude.json` — it is not the project file above.

CLI add, still with the resolved absolute exe:

```powershell
claude mcp add --scope project --transport stdio agent-bridge -- "C:\ABSOLUTE\PATH\agent-bridge.exe"
```

Use `--scope user` for every project. After adding, put `"timeout": 600000` on the server entry (milliseconds). Official: [MCP](https://code.claude.com/docs/en/mcp), [MCP servers](https://code.claude.com/docs/en/mcp-servers).

- `timeout` is milliseconds. 600000 leaves room for `wait_task` default 180 s. The CLI default for an unset `MCP_TOOL_TIMEOUT` is about 28 hours, so 180 s usually survives without the field; set it anyway so the budget is explicit. If the host still kills the call (the desktop app has historically ignored this and died around 60 s), poll about 45 s.
- Startup wait is `MCP_TIMEOUT` (milliseconds, default 30 s). 30 s is enough for Bridge.
- To pre-approve Bridge tools only, add to `<project>\.claude\settings.json` or `%USERPROFILE%\.claude\settings.json`:

```json
{
  "permissions": {
    "allow": ["mcp__agent-bridge__*"]
  }
}
```

MCP tools are named `mcp__{server}__{tool}` (for example `mcp__agent-bridge__dispatch_task`). Do not put `permissions.defaultMode` in a project example — that is a user-scoped preference.
- Native user skills live in `%USERPROFILE%\.claude\skills`. Bridge writes `agent-bridge` there only when skill installation is requested or opted in. Claude Code does **not** read `~/.agents/skills`.
- Rules file: copy [ORCHESTRATION.md](ORCHESTRATION.md) as `CLAUDE.md` at the project root (native). Claude Code may also read `AGENTS.md`; CLAUDE.md is the one to use when you have a choice.
- Claude Code stdio MCP inherits the process environment (no Codex-style env-clear). Still use the resolved absolute `command`.
- Claude Code as a **worker** is a different process (`claude-agent-acp`, not the product TUI). If that worker inherits this MCP config from the project `.mcp.json`, the nested Bridge has dispatch, preference updates, cancel, and session shutdown disabled.

CLI checks:

```powershell
claude mcp list
```

Live coordinator loop (product `claude` as host, OpenCode as worker): `uv run python scripts/smoke_claude_coordinator.py`. That script uses `lab/`, `--mcp-config`, and denies Write/Edit/Bash so a pass cannot be the coordinator writing the file.

## Environment and proxy

Worker CLIs (Grok, Kimi, DSH, agy, OpenCode, Claude Code, Codex, Devin, ZCode, MiniMax Code) read API keys — and, on machines that need one, `HTTPS_PROXY` — from **their** process environment. Two things strip that:

1. Codex env-clears the MCP server.
2. Bridge launches `grok.exe` / `kimi` / `agy` / `opencode` / `claude-agent-acp` directly, so PowerShell functions that wrap those CLIs never run.

Bridge rebuilds the environment **once at startup** (and again for each worker spawn) in this order, later wins:

| Layer | Source |
| --- | --- |
| Discovery | PowerShell `grok` / `opencode` wrappers, Windows system proxy (`discover_proxy`) |
| Inherit | Windows user then machine env, keys in `[env.inherit]` |
| Process | Whatever Codex still forwarded |
| `[env.proxy]` | `url` / `no_proxy` in `agents.toml` |
| `[env.set]` | Explicit key/value map |
| `[agents.<name>.env]` | Per-worker overlay |

`[env] deny = ["GLOB", ...]` removes worker env keys matching those globs. Keys set explicitly via `[env] set` or the agent's `env` always survive, and Bridge's own `AGENT_BRIDGE_HOME` and worker-context marker are never removed. There is no built-in denylist.

Do **not** put secrets in the repo `agents.toml`. Pin machine-local values in `%USERPROFILE%\.agent-bridge\agents.toml` (see [agents.toml.example](agents.toml.example)):

```toml
[env.proxy]
url = "http://127.0.0.1:7897"
no_proxy = "localhost,127.0.0.1,::1"
```

`list_agents` returns an `env` object (`proxy`, `proxy_source`, `present`, `missing`, `warnings`). A null `env.proxy` is normal on a direct network. Behind a firewall, configure `[env.proxy]`; Grok talking to `cli-chat-proxy.grok.com` is usually the first casualty.

## Update

Reloaded (0.2.0) is standalone. The optional Skill Forge 1.2.0 · Reloaded
integration requires HexaHarbor `>=0.2.0,<0.3.0`. Skill Forge standalone has no
HexaHarbor dependency. Bridge has no dependency on Skill Forge.

Before moving a live coordinator, let current tickets settle and back up its
configuration, Home, result files, receipts and transcripts without editing
them. Keep the old runtime and its rollback pointer until the new runtime
and its tool list are verified. Avoid concurrent writers of different
versions in one Home. An MXC session cannot migrate to another process or
workspace for continuation; keep its history and make a separate authorized
dispatch if further work is needed. Older result files can stay in place.
Bridge does not generate new integrity evidence for them.

Before restarting a controlled MXC write launcher, verify that its final
worker environment permits both `CODEX_HOME` and the new `CODEX_SQLITE_HOME`,
and that both resolve to the same dedicated Codex directory configured at
startup. An existing strict deny filter may remove the new variable.
A missing or mismatched value for either variable stops launch. Keep the
filter in force and check the dedicated launcher policy explicitly. This
check confirms Bridge's launch inputs. The native SQLite storage path still
requires runtime verification.

One command, after you close every coordinator that is holding a Bridge instance (Windows will lock the tool exe while one is running):

```powershell
agent-bridge upgrade
```

- `uv tool` install → `uv tool upgrade agent-bridge`, then refresh skill copies that already exist.
- git checkout → `git pull` and `uv sync --extra dev` in that checkout, then the same skill refresh.
- Anything else → the command tells you to `uv tool install git+https://github.com/WeiBeta/HexaHarbor-Agent-Bridge.git`.

Restart Codex / Cursor / Kimi Code / ZCode / Grok Build / Claude Code so they reconnect and pick up new tools and the MCP handshake instructions.

What you do **not** redo: `codex mcp add` / `mcp.json`, `%USERPROFILE%\.agent-bridge\agents.toml` (proxy, `[coordinator]`, `set_preferences`), or worker CLIs and their logins. If you copied `ORCHESTRATION.md` into another repo as `AGENTS.md`, that copy is still yours to refresh.

Already on a clone and want the tool install instead: `uv tool install git+https://github.com/WeiBeta/HexaHarbor-Agent-Bridge.git`, point each host `command` at `agent-bridge`, then delete the clone. The overlay in `~/.agent-bridge` stays.

## Multiple coordinators on one machine

Running Codex, Cursor, Kimi Code, ZCode, Grok Build, and Claude Code coordinators at the same time is supported: each host spawns its own Bridge process, and `list_agents` merely counts independent siblings (not a nested Bridge inside a worker this instance started). A `uv tool` install is shared and does not sync on spawn.

What must not run twice is the **installer** of a git checkout. A plain `uv run` syncs the project before executing, and that sync rewrites `.venv\Scripts\agent-bridge.exe` — on Windows a file every running instance holds open. The second host's spawn then dies before the MCP handshake with:

```text
error: failed to remove file `...\.venv\Lib\site-packages\../../Scripts/agent-bridge.exe` (os error 32)
```

If you still launch from a checkout, use `uv --directory … run --no-sync agent-bridge` or `.venv/Scripts/python.exe -m agent_bridge`. POSIX hosts can replace a running binary, so this failure is Windows-only. `agent-bridge upgrade` / `uv tool upgrade` also need the coordinators closed first — same lock.

Instances share the `~/.agent-bridge` state directory but not sessions: every session and task record carries the identity of the Bridge instance that owns it. `list_sessions` shows only the calling instance's records, saves leave a live sibling's records untouched on disk, and records whose owning instance has exited are adopted at the next boot — their in-flight tasks surface as `failed` / `bridge_restarted`. A session started from one host is continued from that host; it does not appear in another host's `list_sessions` while its owner is alive. `check_task` / `get_result` on a task owned by another instance answer from `state.json` (`from_state: true`, `silent_for_sec: null`); `wait_task` / `cancel_task` still require the owning instance.

## Server lifecycle

Bridge stays available while its host keeps the stdio connection open. `server.idle_exit_sec` defaults to `0` (disabled); EOF ends the connection and runs the normal worker and state cleanup. Worker idle unloading remains controlled separately by each agent's `idle_unload_sec`.

A positive `idle_exit_sec` opts into server shutdown after that many seconds with no MCP tool calls and no queued or running tasks. Configure it in `[server]` (repo `agents.toml` or `%USERPROFILE%\.agent-bridge\agents.toml`) only when the host can reliably reconnect; explicit existing values remain effective. Idle time cannot distinguish an abandoned thread from one the user will continue later. `list_agents` reports other Bridge instances, but multiple coordinator threads may legitimately own separate instances.

## ACP failure diagnostics

`wait_task`, `check_task`, and `get_result` retain the string `error` and include an optional `failure` object for ACP failures:

- `operation`: the failed operation, such as `process_start`, `initialize`, `model_discovery`, `session/new`, `session/load`, `session/resume`, `session/configure`, `session/set_config_option model`, or `session/prompt`.
- `kind`: `auth_required`, `unsupported_model`, `timeout`, `connection_closed`, `worker_exit`, `protocol_error`, or `unknown`. Classification uses protocol codes and observed facts, not guesses from stderr.
- `exit_code`: the observed exit code of the failing process, or `null`. During model discovery this belongs to the discovery command. An exit caused by Bridge's timeout cleanup is not substituted for the original failure.
- `prompt_may_have_been_sent`: `false` only when this turn has not entered the prompt send operation; `true` means delivery or execution may already have occurred, not that delivery was acknowledged.
- `stderr_summary`: recognized generic diagnostic phrases only, at most 2048 characters, or `null`. Raw stderr, arbitrary lines, credentials, URLs and local paths are not included. The human-readable `error` is also bounded and common credential fields are redacted.

`failure = null` means no structured evidence is available (including old records, other adapters and interrupted tasks restored after a Bridge restart), not that retrying is safe. Bridge does not automatically replay failed prompts. Even `false` does not prove initialization was side-effect-free. An uncertain dispatch response can be retried with its original `request_id`; replaying that ID retrieves the same retained task, not a fresh execution of a failed task. `available` still describes command resolution, not authentication or session health.

### Manual recovery after 429

Decide on a recovery only when all five gates are supported for the exact
failed ticket. An MCP wait timeout, a tool error, free-text `429` or a quota
warning establishes none of these gates.

| Gate | Evidence and owner |
| --- | --- |
| Transient upstream rate limit | The trusted host correlates a structured upstream HTTP 429 with this attempt and verifies a transient limit. Exhausted quota, authentication, policy, approvals, ordinary tool failures and unknown causes stop recovery. |
| Durable failed turn and worker exit | Bridge supplies `get_result.retry_evidence` only after it observed an exact empty Codex exec failure stream, a nonzero worker exit and the durable failed result and receipt. The live local session must still be idle. |
| No side effects | The Bridge result must certify an empty artifact and have no observed task file changes. The host independently checks complete activity records for tools, deliveries and writes inside and outside the workspace. A caller assertion, empty text, or a net workspace snapshot alone is insufficient. |
| Same resumable identity | Bridge checks the latest local ticket and live session binding. The host independently verifies the original executable/account, project/workspace, requested and actual permission boundaries, native thread and live coordinator. A missing native ID, a changed or inaccessible binding, or a process-restarted MXC route stops recovery. |
| Budget and timing | The host records the original-to-new correlation and reserves one attempt durably before dispatch, then verifies remaining attempts and time, the absolute deadline and the upstream cooldown. An unknown reservation or outcome is not another attempt. |

Python hosts can call
`agent_bridge.empty_turn_recovery.empty_turn_recovery_blocks(result, host, now=...)`
using the genuine `get_result` and records verified by their own trusted
systems. It returns failed gate names, with an empty tuple allowing a manual
decision. It does not fetch or authenticate external records. Do not feed it
unverified model output or hand-entered statements. Each of the four `host`
records carries the same `task_id`, `session_id` and `native_session_id` from
the correlated record and an `evidence_ref` to its independent evidence:

- `provider` has `source=upstream_response`, numeric `http_status=429`,
  `classification=transient_rate_limit` and timezone-aware ISO `retry_not_before`.
- `activity` has `source=complete_host_activity_audit` and integer counts
  `tool_starts`, `deliveries`, `writes`, each verified as zero over the complete
  attempt. Unknown counts or incomplete observation stop recovery.
- `route` has `source=live_host_binding`,
  `owner_and_native_thread=same_and_resumable` and fields that match Bridge
  `retry_evidence` for `agent`, `cwd`, `requested_permission_mode`, `readonly`,
  `model` and `effort`. Only use this source after independently verifying the
  binding, including effective launcher and permissions.
- `debit` has `state=durably_reserved`, integer `attempts_before`,
  `attempts_after`, `attempt_limit`, ISO `deadline` with offset, positive
  `minimum_window_sec` and the different canonical UUID `new_request_id`.

Revalidate at dispatch time. A retained identical UUID and original arguments
retrieve the same task. An authorized recovery is a separate request with its
own pre-debited UUID and the original session, and the host records the
original task ID. Bridge does not schedule, reserve, claim, acknowledge or
dispatch a retry. The checks provide neither distributed atomicity nor an
exactly-once execution guarantee.

## Remaining quota in `list_agents`

Every `list_agents` row carries a `quota` block so the coordinator can weigh how much plan a worker has left before dispatching — and so a worker that has run dry does not silently turn into "the coordinator does it itself" on a budget you never meant to spend:

```json
"quota": {
  "status": "ok",
  "windows": [
    {"name": "5h", "remaining_percent": 82.0, "resets_at": "2026-09-07T05:00:00+00:00", "resets_in_sec": 9120},
    {"name": "weekly", "remaining_percent": 61.5, "resets_at": "2026-09-11T00:00:00+00:00", "resets_in_sec": 331200}
  ],
  "balance": null,
  "plan": "plus",
  "source": "codex app-server account/rateLimits/read",
  "fetched_at": "2026-09-07T02:28:00+00:00",
  "cached": false,
  "stale": false,
  "detail": null
}
```

- `status` is `ok`, `exhausted` (an applicable window is fully used, or the account is blocked), or `unknown`. `unknown` means Bridge could not read the number — the reason is in `detail` — and never that the quota is empty. Quota does not change `available`, and Bridge does not route on it: the rulebook tells the coordinator to treat it as information next to your `[coordinator] instructions`.
- `windows[]` are the CLI's rolling limits; `balance` is optional provider-reported credit; `cached` means the reading was reused from the last lookup, `stale` that a fresh lookup failed and the last good reading is shown instead.
- Claude's `status` summarizes only its shared `5h` and `weekly` limits because `list_agents` has no target model. The `weekly:opus` and `weekly:sonnet` windows retain their values, including zero: the coordinator must check the requested model's window before dispatch. A depleted model alone does not exhaust the shared status; without a usable shared reading, status is `unknown`. An `ok` shared status does not guarantee that a particular model has quota.

Where each number comes from:

| Worker | Source | Needs |
| --- | --- | --- |
| Codex CLI | `codex app-server` → `account/rateLimits/read` (5h + weekly, plan, credits) | ChatGPT sign-in (`codex login`); API-key logins have no plan quota |
| Kimi Code | `GET https://api.kimi.com/coding/v1/usages` — the same call the interactive `/usage` makes | `kimi login` (OAuth); Moonshot API-key sessions answer `unknown` |
| DeepSeek Harness | `unknown` — balance lookup is not supported | DSH can use different providers and accounts; a DeepSeek key does not identify the active account |
| Grok Build | `GET cli-chat-proxy.grok.com/v1/billing` — what `/usage` calls; **experimental** | Default first-party xAI OAuth scope in `~/.grok/auth.json` (or `GROK_AUTH_PATH`); `[quota] experimental = true` |
| Claude Code | `GET api.anthropic.com/api/oauth/usage` — what `/usage` calls; **experimental** | `claude auth login` OAuth; `[quota] experimental = true` |
| Antigravity, Cursor, OpenCode, Devin, ZCode, MiniMax Code, others | — | always `unknown` with the reason in `detail` |

Custom API or OAuth endpoints are unsupported for quota lookup. Bridge checks each supported CLI's environment, selected provider/configuration and supported startup selectors before using either credentials or cached quota. Unreadable or unverified configuration returns `unknown`; ordinary HTTP(S)/ALL_PROXY transport proxies are supported. Kimi reads only the default `kimi-code.json` slot. Grok verifies the exact default OAuth scope, issuer, expiry and user ID, and sends the CLI's version and authentication headers. DSH balance remains unsupported.

Bridge reads credential files the CLIs already wrote; it never refreshes or rewrites them. Tune it in `[quota]` (repo `agents.toml` or `%USERPROFILE%\.agent-bridge\agents.toml`):

```toml
[quota]
enabled = true        # false: every row answers unknown, nothing is spawned
timeout_sec = 4       # one worker's lookup is cut off after this
cache_sec = 300       # maximum lifetime, capped at the earliest window reset
experimental = false  # also read Grok Build / Claude Code private endpoints
```

At a window reset, the next lookup re-reads the provider. If that refresh fails, the expired reading is not reused, even as stale data; the result is `unknown`.

A task that fails with a quota-looking error (`quota`, `rate limit`, `insufficient balance`, …) drops that worker's cached reading so the next `list_agents` re-reads it. `agent-bridge --quota` prints a fresh reading for every worker without the cache — use it when a row says `unknown` and you want to see why.

## Orchestration rules

The coordinator learns how to drive the Bridge through three channels; [ORCHESTRATION.md](ORCHESTRATION.md) is the source of truth for all of them ([ORCHESTRATION.zh-CN.md](ORCHESTRATION.zh-CN.md) is the human-readable translation):

1. **MCP instructions — automatic.** The server sends its hard rules (tools-only access, `cwd` semantics, timeout-is-not-failure, verify-yourself) in the MCP handshake. Nothing to install, but hosts vary in how prominently they surface it, so don't rely on it alone.
2. **Skill — optional.** Explicit installation or `[server] auto_install_skill = true` installs [skills/agent-bridge/SKILL.md](skills/agent-bridge/SKILL.md). `agent-bridge upgrade` refreshes existing copies. Review its routing guidance against your own policy before enabling it. It loads on demand when the coordinator is about to dispatch.
3. **Rules file — fallback for hosts without skills.** Copy [ORCHESTRATION.md](ORCHESTRATION.md) to the target repository root as `AGENTS.md` (Codex, Cursor, Kimi Code, ZCode, and Grok Build all read it there) or as `CLAUDE.md` for Claude Code, or to `%USERPROFILE%\.codex\AGENTS.md` / `%USERPROFILE%\.kimi-code\AGENTS.md` / `%USERPROFILE%\.claude\CLAUDE.md` for a host-global default; the Cursor-global equivalent is User Rules in Cursor settings. Keep the English file under 9500 characters (Grok may copy it as `AGENTS.md`) and under 32 KiB — Codex concatenates the home file with per-directory `AGENTS.md` files from the git root down to cwd; Kimi Code does the same and warns past 32 KiB.

Your own project's `AGENTS.md` stays yours: if you use the skill or the MCP instructions, the rulebook takes no `AGENTS.md` slot at all.

## Coordinator mode and routing preferences

`[coordinator]` in `agents.toml` (repo or `%USERPROFILE%\.agent-bridge\agents.toml`) sets how eagerly the coordinator dispatches and carries your persistent routing preferences:

```toml
[coordinator]
mode = "auto"   # manual | auto | eager  (aliases: safe -> manual, yolo -> eager)
instructions = """Research goes to antigravity. Coding goes to grok.
Never dispatch test runs; run them yourself."""
```

- `manual` — the Bridge rejects `dispatch_task` unless the coordinator passes `user_requested=true`, which it may only do when you explicitly asked for a worker. Enforced server-side, not just prompted.
- `auto` (default) — the coordinator weighs dispatch overhead against doing the work itself.
- `eager` — the coordinator is told to prefer dispatching multi-step work; advisory, not enforced.

`instructions` is free text relayed verbatim through `list_agents`; the rulebook tells the coordinator these preferences override its default worker split. Per-host override: set `AGENT_BRIDGE_MODE=manual|auto|eager` in that host's MCP entry `env` block to give, say, Codex a different mode than Cursor.

You don't have to edit the file yourself: tell the coordinator in chat ("以后调研都给 antigravity" / "from now on, research goes to antigravity") and it calls the `set_preferences` tool. The Bridge rewrites only the `[coordinator]` section of `%USERPROFILE%\.agent-bridge\agents.toml` (the rest of the file, including comments, is preserved), applies the change to the running instance immediately, and other Bridge instances pick it up at their next start. A config file edited by hand is picked up at the next start too — `AGENT_BRIDGE_MODE` still outranks the file where it is set.

## End-to-end drill

The live workspace is a local `lab/` folder created by `scripts/setup_lab.py`. It is not in git, not `tests/` (pytest), and not a Temp folder.

```powershell
uv run --no-sync python scripts/setup_lab.py
```

1. Open the coordinator (Codex, Cursor, Kimi Code, ZCode, Grok Build, or Claude Code) on the `lab/` folder — not the Agent Bridge repo root.
2. Ask: `用 grok 在当前目录写一个 smoke.txt，内容 hello-bridge，做完后你自己 git diff 验收。` The coordinator must pass that folder as `dispatch_task.cwd` (not the Agent Bridge install path).
3. Confirm it calls `dispatch_task` → loops `wait_task` → `get_result` → inspects the diff. `wait_task` defaults to 180 seconds; a timeout is not failure.
4. Ask it to find a nit and send a follow-up on the same `session_id`.
5. Confirm the second turn does not start a new Grok session.

If a worker is missing, `list_agents` reports `available: false` and the coordinator should pick another worker or do the work itself.

The coordinator can pin a worker model and thinking intensity on `dispatch_task`:

```text
dispatch_task(agent="antigravity", model="gemini-3.7-flash", effort="low", readonly=False, ...)
```

`agy models` lists slugs such as `gemini-3.7-flash-low`. Either pass that full slug, or pass the family plus `effort=off|low|medium|high|xhigh|max` (`off` maps to `low`; `xhigh` is independent of `max` and supported on `antigravity` and `codex`). New agy sessions reuse the existing Antigravity project whose folder is the cwd via `--project <id>` (creating one with `--new-project` only if none exists), plus `--add-dir <cwd>`, so work stays in the requested repo, not `~\.gemini\antigravity-cli\scratch`. Grok accepts a `grok models` slug plus `effort=off|low|medium|high|max` (`off` maps to Grok `none`, `max` to Grok `xhigh`). Grok `/new` still starts on the campaign default (currently grok-4.6 xhigh); Bridge calls `session/setModel` after the session exists. Accept Grok model selection from `get_result.observed_model` (Grok `turn_started.model_id`), not from the worker quoting `You are Grok 4.6`. Kimi accepts one of the slugs its own session advertises (`kimi-code/k3`, `kimi-code/k3-256k`, `kimi-code/kimi-for-coding`, ...) plus `effort=off|low|medium|high|max`. OpenCode accepts a `provider/model` slug the session advertises plus the same five effort tokens mapped onto that model's variants. DSH accepts `model="deepseek-official/deepseek-v4-flash"` and `effort=low|high|max`. Changing DSH model/effort on an existing session respawns the process. Claude Code accepts a slug the session advertises (`sonnet`, `opus`, `haiku`, or a full id) plus `effort=off|low|medium|high|max` mapped onto that model's levels (`off` → `default`, `max` → `xhigh` unless the session lists `max`). Codex CLI accepts a Codex slug plus `effort=off|low|medium|high|max` (`off` → `none`). Bridge runs `codex exec --json` with the prompt on stdin and `--approve-for-me` by default. Devin CLI accepts a model id the session advertises (`swe-1-7-medium`, `claude-opus-5-high`, …); the level is part of the id and `effort` is ignored with a warning.

## Worker: Kimi Code

`kimi acp` is a first-class ACP server, so Bridge drives it exactly like Grok — no extra shim to install:

```powershell
npm install -g @moonshot-ai/kimi-code
kimi login
```

`kimi login` is not optional. Kimi's ACP host gates every `session/new` on auth and answers `auth_required` when no token is on disk; `list_agents` cannot see that, so it will still report `available: true`. On Windows Kimi's Bash tool needs Git Bash — set `KIMI_SHELL_PATH` if it is not in a standard location, and Bridge will pass it through.

Two behaviors worth knowing before you read a Kimi result:

- **Thinking levels are declared per model, not global.** Bridge maps `effort` onto whatever the selected model advertises. `kimi-code/k3-256k` only advertises `low` / `high` / `max`, so `medium` lands on `high` and `off` on `low`; a boolean model gets `off` / `on` instead. When nothing maps, `get_result.warnings` says so and the turn still runs on the model's own default.
- **A failed Kimi turn does not look failed.** Its ACP host maps a failed turn to `stopReason: end_turn` with empty text, so a quota or provider error is indistinguishable on the wire from a clean no-op. Bridge reads Kimi's `wire.jsonl` after every turn and puts the real reason in `get_result.warnings`, alongside `observed_model` / `observed_effort`. Never read an empty Kimi turn as success without checking there.

Bridge also forces the session into Kimi's `yolo` mode after creating it (Kimi starts in manual-approval `default` mode), and revives sessions with `session/resume` rather than `session/load`, because `load` replays the entire persisted history before it answers.

## Worker: OpenCode

`opencode acp` is a first-class ACP server:

```powershell
npm i -g opencode-ai@latest
opencode auth
```

OpenCode has **no product login**. You connect providers by storing API keys (or that provider's own oauth) with `opencode auth`. Official routes are OpenCode Zen and OpenCode Go; anything else is just another connected provider. `list_agents` reports the CLI as available when `opencode` is on PATH — a missing provider key only shows up when a turn actually talks to the model.

`dispatch_task.model` is a `provider/model` slug the live session advertises (`opencode/...`, `xai/...`, …). `effort` maps onto that model's variants (`default|low|medium|high` is common; Bridge `max` usually becomes `high`). An unknown slug fails the turn and lists the real options; a model with no variants, or an effort that will not map, comes back as a warning. `get_result.observed_model` / `observed_effort` are the last values Bridge successfully set on the session after that mapping, not a live sampler dump. Switching model on a live session re-applies effort: OpenCode resets the variant to the new model's default. Bridge revives with `session/resume` rather than `session/load`. Permissions are ACP `requestPermission`; Bridge answers per `[agents.<name>] permission_policy` — `allow_once` (default), `allow_always`, or `deny`. Under `allow_once` a prompt that offers only allow-always is denied.

If OpenCode's configured default model is disabled, the first prompt fails with `Model is disabled`. Pass a slug from `opencode models` for a provider that still has a working key.

## Worker: Codex CLI

Use `effort="xhigh"` to pass `model_reasoning_effort="xhigh"` to the selected model.
On each new or resumed turn, `readonly=true` forces `--sandbox read-only`, suppresses
`--yolo`, rejects conflicting overrides and skips both workspace scans. The CLI
must advertise sandbox support. Unsupported worker protocols reject this request.
On Windows these turns request MXC with approval disabled. If MXC cannot run,
Bridge does not retry with a different backend. Run native PowerShell, Git or
Python commands in the foreground, wait for required children and propagate
their exit codes. A background child may be reclaimed when its parent exits.

Check status, stop reason and warnings before accepting a result. The command
summary reports counts and the most recent exit code. A nonzero command can be
expected, such as a search with no match. A failed turn can include partial
messages in order. Verify deliverables independently: a well-formed zero exit
cannot prove that every expected output byte arrived.
The worker keeps `--ignore-user-config`. When the CLI advertises `--no-subagents`,
Bridge uses it on fresh turns and sets `-c agents.enabled=false` on resume, where
the flag is invalid. Both turns also set `-c features.multi_agent_v2=false` because
V2 takes precedence over that preference. Older CLIs without the flag still log
a warning that subagent disablement is unconfirmed.

To opt into a local Codex gateway, set `codex_gateway_passthrough = true` under
`[agents.codex]`. Bridge reads only `openai_base_url`, `model_catalog_json` and
`service_tier` from `$CODEX_HOME/opencodex.config.toml` (or the absolute file in
`codex_gateway_path`). The catalog path resolves relative to the file. Keep
authentication in the CLI's credential store. Bridge rejects gateway URLs with
embedded credentials or query strings.

Bridge drives Desktop-bundled or PATH `codex` through `codex exec --json`. It does not open ChatGPT.exe. Discovery order: `CODEX_CLI_PATH` (env or `$CODEX_HOME/config.toml` / `~/.codex/config.toml`), then `%LOCALAPPDATA%\\OpenAI\\Codex\\bin\\<hash>\\codex.exe` (newest mtime among binaries that pass `exec --help` capability checks), then PATH `codex`.

Login stays in `$CODEX_HOME` when set, otherwise `~/.codex`. `--ignore-user-config` skips Desktop `config.toml` (MCP / Computer Use), and Bridge adds `-c cli_auth_credentials_store="auto"` so ChatGPT login still resolves from keyring or `auth.json`. Project `.codex/config.toml` and project hooks/rules normally do not load, because Codex reads project trust from the user config this flag skips; `AGENTS.md` and rules under `$CODEX_HOME/rules` still apply. Ordinary launches inherit `CODEX_HOME`. Controlled MXC writes set it and `CODEX_SQLITE_HOME` to the dedicated startup Codex home in the final worker environment. If a deny policy removes either variable, launch stops.

`[agents.codex] config_overrides` adds raw `codex exec -c <item>` pairs — for settings `--ignore-user-config` would skip, e.g. a custom model provider. The block below merges field-wise into the bundled codex entry, so only `config_overrides` is needed:

```toml
[agents.codex]
config_overrides = [
  'model_provider="my-gateway"',
  'model_providers.my-gateway.name="My Gateway"',
  'model_providers.my-gateway.base_url="https://example.com/v1"',
  'model_providers.my-gateway.env_key="MY_GATEWAY_API_KEY"',
]
```

Keep secrets out of overrides: a key can only be referenced via `env_key` (command-line arguments are visible in the process list). Since Codex clears the MCP child environment, a variable named by `env_key` must also be listed in the host's `env_vars` / `[env.inherit]` like any other worker credential. Task-level `model`/`effort` are appended after overrides, so they keep priority.

Default approval is `--approve-for-me` (auto review + workspace-write). `--yolo` is only used when `[agents.codex] session_meta = { yolo = true }`. Prompt is UTF-8 stdin (`-`), never an argv string.

`dispatch_task.model` is a Codex slug (`gpt-5.6-sol`, …). `effort` maps `off` → `none`; `low|medium|high|max` pass through. Follow-ups reuse `exec resume <thread_id>`.

Config, login, or execpolicy failures that happen before JSONL starts return a bounded stderr tail in `get_result.error`. `get_transcript` keeps the upstream `turn.completed` payload as `raw` and records one normalized `turn_end` per completed turn.

### Optional Windows Store binding for Codex

Discovery above is the default. To track Microsoft Store updates at cold start,
add the Boolean below to the existing Codex table in each opted-in Bridge
home. Keep the gateway, proxy, gateway file, worker homes and launch roots
as configured. Example for two separate `agents.toml` overlays:

```toml
# .agent-bridge-mxc-example/agents.toml (controlled coordinator, four exact write roots)
[agents.codex]
codex_windows_store = true
# Keep the dedicated absolute codex_gateway_path and codex_gateway_passthrough = true.
```

```toml
# .agent-bridge-agy-client/agents.toml (ordinary dispatch and probes)
[agents.codex]
codex_windows_store = true
```

Use the bundled single command or an existing single executable without
arguments. The enabled profile replaces that executable in memory and rejects
fallback commands. Only the current user's one registered x64 main package
`OpenAI.Codex_2p2nqsd0c76g0` and its fixed `app\resources\codex.exe` qualify.
Bridge checks Store origin, direct local paths and the file's own trusted
OpenAI signature offline. Invalid registration or missing cached trust
material prevents startup for that profile.
It rechecks registration, file identity, content and signature before spawning,
including resume, version/help and quota. A Store update or failed verification
blocks new launches. Let existing turns finish, then reload that instance.
There is no PATH, Desktop cache or `CODEX_CLI_PATH` fallback.
To return to normal discovery, remove the option and reload that instance;
restore a valid absolute command first for a controlled MXC launcher.

## Worker: Claude Code

Product `claude` has **no** ACP profile. Bridge drives the published adapter:

```powershell
npm install -g @agentclientprotocol/claude-agent-acp @anthropic-ai/claude-code
claude auth login
```

`claude-agent-acp` is the worker binary (`@zed-industries/claude-agent-acp` / `claude-code-acp` is the older name; Bridge lists it as a fallback). `list_agents` reports available when that binary is on PATH — a missing login only fails on the first prompt. Auth is `claude auth login` on disk, `ANTHROPIC_API_KEY`, or a gateway:

```powershell
$env:ANTHROPIC_BASE_URL = "https://openrouter.ai/api"
$env:ANTHROPIC_AUTH_TOKEN = $env:OPENROUTER_API_KEY
$env:ANTHROPIC_API_KEY = ""
$env:CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY = "1"
```

If `OPENROUTER_API_KEY` is set and `ANTHROPIC_AUTH_TOKEN` is not, Bridge copies it and defaults the base URL to OpenRouter **only when** `ANTHROPIC_API_KEY` is also unset. A machine that uses OpenRouter for OpenCode and a direct Anthropic key for Claude keeps the Anthropic key. Set `ANTHROPIC_BASE_URL` yourself if you want that Anthropic key treated as a gateway conflict (Bridge then blanks it once a token and base URL are both present).

`dispatch_task.model` is a slug the live session advertises (`sonnet`, `opus`, `haiku`, or a full id). `effort` maps onto that model's levels (`default|low|medium|high|xhigh` is common; Bridge `off` → `default`, `max` → `xhigh` unless the session lists `max`). An unknown slug fails the turn and lists the real options; a model with no effort option, or an effort that will not map, comes back as a warning. `get_result.observed_model` / `observed_effort` are the last values Bridge successfully set after that mapping. Switching model on a live session re-applies effort. Bridge forces `bypassPermissions` after `session/new` (a fresh session starts in manual `default` mode); if that mode is not advertised — for example when the process is root — ACP `requestPermission` is still answered per `[agents.<name>] permission_policy` (`allow_once` default; a prompt offering only allow-always is denied). Revive uses `session/resume`: `session/load` replays the whole history.

## Worker: Devin CLI

`devin acp` is the Devin CLI's own ACP server — the same binary Devin Desktop, Zed and JetBrains launch. Install the standalone CLI (it puts `devin` on PATH; the copy bundled inside Devin Desktop is not) and log in once:

```powershell
irm https://static.devin.ai/cli/setup.ps1 | iex
devin auth login
```

Auth is `devin auth login` on disk or `WINDSURF_API_KEY`. `list_agents` runs `devin auth status` and reports its first line as `auth=`. Bridge drops `ACP_BACKEND` from the worker environment: Devin Desktop stamps that variable on every child process, and with it set the CLI trusts only credentials the ACP host passes in and refuses `session/new` — so a Devin Desktop coordinator can still dispatch to a `devin` worker.

`dispatch_task.model` is a model id the live session advertises (`devin models list`): the level is part of the id (`swe-1-7`, `swe-1-7-medium`, `claude-opus-5-high`), so there is no `effort` option — a Bridge `effort` is ignored with a warning. An unknown id fails the turn and lists the real options. Bridge forces `bypass` after `session/new` (a fresh session starts in `accept-edits`; `DEVIN_PERMISSION_MODE` is parsed but not applied to ACP sessions). Revive uses `session/load` — Devin has no `session/resume` — and Devin ignores `noReplay`, so the persisted history is replayed as `session/update` notifications before `load` answers. Bridge resets its turn state before prompting, so `get_result` and `files_changed` for the new turn are clean, but `get_transcript` will show the replayed history again after a revive; that is a side effect, not the way to fetch history. Mode and model survive the reload. A long session may take longer than the 60 s handshake timeout to replay; if that bites, lower `idle_unload_sec` for devin or open a new session.

## Worker: ZCode

Product `zcode` is not an ACP server. Bridge drives `zcode-acp-server` from npm package `zcode-acp-server` (the `zcode-acp server` subcommand is the fallback; bare `zcode-acp` is a terminal UI). The adapter launches `zcode app-server` itself. Install the adapter, install ZCode, and sign in once in the ZCode app:

```powershell
npm install -g zcode-acp-server
```

Login lives in `~/.zcode/v2` (`config.json` / `credentials.json`), or in `ZCODE_HOME`. If the ZCode CLI is not on `PATH`, set `ZCODE_BIN` to the bundled `zcode` or `zcode.cjs`. `list_agents` reports that login state in `auth=` and does not hide the worker when the login is missing.

`dispatch_task.model` is an advertised `provider\model` value, or a bare model id such as `GLM-5.3` when only one option has that id. A slash form `provider/model` is accepted too. An unknown or ambiguous id fails the turn and lists the real options. `effort` maps onto that model's thought levels (`low|high|max` is common; Bridge `off` → `low`, `medium` → `high` unless the session lists a closer value). A model with no thought option, or an effort that will not map, comes back as a warning. `get_result.observed_model` is the slug that matched; `observed_effort` is the thought level Bridge set. Switching model on a live session re-applies effort. Bridge forces mode `yolo` after `session/new` (the adapter default is already `yolo` unless `ZCODE_ACP_MODE` or the saved session mode says otherwise). Revive uses `session/resume`: `session/load` replays the whole history.

## Worker: MiniMax Code

`mcode acp` is MiniMax Code's own ACP server (npm `@minimax-ai/code`). Install it and log in once:

```powershell
npm install -g @minimax-ai/code
mcode login
```

Auth is `mcode login` under `~/.minimax` (`auth/<build>/<region>/auth.json`), or `MINIMAX_DATA_DIR` / `MAVIS_DATA_DIR`. `list_agents` reports `auth=` and still lists the worker when the login is missing — the probe only checks that `mcode` is on `PATH`.

`dispatch_task.model` is `provider/model` or `provider/model#variant`, the same shape as `mcode exec --model`. Bridge encodes that into the ACP value the session actually advertises. An unknown slug fails the turn and lists the real `provider/model` options. `effort` maps onto that model's `thinkingEffort` (`default|low|medium|high|xhigh|max` is common; Bridge `off` → `default`). A model with no effort option, or an effort that will not map, comes back as a warning. `get_result.observed_model` / `observed_effort` are the last values Bridge successfully set after that mapping. Switching model on a live session re-applies effort. Bridge forces `permissionMode=bypassPermissions` after `session/new` (a fresh process starts in `default`, which asks). That option is not the session mode — `session/set_mode` is only `default` / `plan`, and Bridge leaves it on `default`. Revive uses `session/resume`: `session/load` replays the whole history.

## Permissions

Most worker CLIs run in always-approve / skip-permissions mode. Codex CLI defaults to `--approve-for-me` (auto review + workspace-write); `--yolo` is opt-in via `[agents.codex] session_meta = { yolo = true }`. Review is the coordinator's job: `git diff`, build, tests. Cap follow-up turns at three, then the coordinator patches the rest.

## Usage and billing dashboard

HexaHarbor Agent Bridge includes an optional local usage & billing module and background service that stay completely out of the MCP tool list (zero context overhead for coordinators):

```powershell
agent-bridge dashboard                 # binds 127.0.0.1:8765 (or service.json port) and opens browser
agent-bridge dashboard --port 9000 --no-open
agent-bridge dashboard start --tray    # start detached background service + Windows system tray
agent-bridge dashboard stop            # stop the background service
agent-bridge dashboard restart         # restart the background service
agent-bridge dashboard status          # print JSON service status
agent-bridge dashboard tray            # launch Windows system tray control (--stop to close)
agent-bridge dashboard update          # compatibility notice only
```

- The dashboard binds to IPv4 loopback. Use `127.0.0.1` or `localhost`. The `Host` allowlist and per-process CSRF token protect browser requests. Local processes and users who can reach the port can read dashboard data.
- Backfill parses receipt and state JSON, which can contain a result preview. Metering uses those files as its task inputs and selects only metadata and token counters. The same projection applies to dashboard records and exports. See the formal task receipt for complete diagnostics.
- **Live auto-refresh**: the dashboard polls a lightweight stat-based `/api/version` fingerprint (default 10 s, configurable in the top bar: `关 / 5s / 10s / 30s`) and automatically backfills newly written `receipts/*.json` files on disk.
- The dashboard supports a background service and an optional Windows WinForms tray (`share/dashboard-tray.ps1`). On Windows, the first explicit dashboard start with no saved settings enables both autostart and the tray for that Bridge home; later saves preserve each switch independently. Use the [standard update command](#update) to upgrade Bridge.
- **Independent storage (`~/.agent-bridge/billing/`)**:
  - `usage_ledger.jsonl` — task usage ledger independent of `state.json` and `receipts/` pruning. Bridge records usage in the background after saving each receipt, even with the dashboard closed. `wait_task` can return before billing catches up. Starting the dashboard or polling `/api/version` backfills missing terminal receipts by `task_id` and corrects affected cumulative deltas when it recovers a missing turn.
  - `pricing.json` — optional manual USD/1M token overrides (`input`, `output`, `cache_read`, `cache_write`; supports exact `model` or `agent::model` keys) plus `harness_discounts` rules (either `quota_boost` %, e.g. ZCode GLM 150% quota -> `0.6667x` effective cost, or direct `cost_multiplier`). Built-in reference prices are adapted from `@bitkyc08/opencodex` (MIT); unpriced models are explicitly excluded rather than counted as `$0`.
  - `storage.json` — rolling retention limits (`max_bytes` default 100 MiB, `max_age_days` default 180 days, `auto_rotate` default `true`). Automatic rotation checks both limits on writes and removes the oldest usage first. Manage rotation, manual backfill, JSONL export, or double-confirmed ledger reset from the **Management (管理)** tab.
  - `service.json` — background service host/port, autostart flag, and system tray flag (`auto_start` and `tray_enabled` default to `true` on Windows first use; saved `false` values stay off).
  - `preferences.json` — shared UI locale preference (`zh-CN` default or `en`) for the web dashboard and Windows system tray; stored independently of `service.json` so switching language never alters first-use defaults or service lifecycle.
