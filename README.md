# HexaHarbor · 六库仙贼

**English** · [简体中文](README.zh-CN.md)　|　[Setup](SETUP.md) · [Releases](https://github.com/WeiBeta/HexaHarbor-Agent-Bridge/releases) · [AGPL-3.0-only](LICENSE)

![At night, two pilot boats pass through the entrance of a six-sided harbor.](assets/hexaharbor-night-harbor.jpg)

**Give another coding agent a job without leaving yours.** From a Codex chat, for example, you can ask Antigravity to review a change. HexaHarbor hands the task to its native CLI and brings the result back into the same conversation. You keep working in the host you chose; the worker keeps its own tools, login, and permissions.

**v0.2.0 · Reloaded.** Bridge runs standalone without Skill Forge. The optional
Skill Forge 1.2.0 · Reloaded integration requires HexaHarbor `>=0.2.0,<0.3.0`.
Skill Forge standalone has no HexaHarbor dependency.

## Your first ticket

You need [uv](https://docs.astral.sh/uv/), a coordinator such as Codex, and at least one worker CLI already installed and signed in. This example uses **Windows PowerShell + Codex**:

```powershell
uv tool install git+https://github.com/WeiBeta/HexaHarbor-Agent-Bridge.git
$bridge = Join-Path (uv tool dir --bin) 'agent-bridge.exe'
codex mcp add agent_bridge -- $bridge
```

Restart Codex and open a Git project with a small change to review. Try asking:

> List the available Bridge workers. If Codex is available, ask it to review the current Git diff in OS read-only mode. Bring back one concrete finding, or say it found none.

First check `list_agents` for Codex and `coordinator.dispatch_enabled=true`. Dispatch the selected project directory as `cwd` and set the top-level `readonly=true` explicitly. If the worker cannot request the OS sandbox, stop the ticket. Inspect the receipt and changes separately. If the wait times out, keep the returned `task_id` — **continue with `wait_task` and `get_result` on that ticket; do not submit a second one**.

Not using Codex? [Setup by host](SETUP.md) includes registration examples for Cursor, Kimi Code, ZCode, Grok Build, and Claude Code, plus how Devin Desktop reads Cursor's configuration.

On Windows, you can use a fixed volume or an optional VHDX for managed task workspaces. See [Windows workspace deployment](docs/windows-managed-workspaces.md).

## Which side does what?

| Role | What it does |
| --- | --- |
| **Coordinator** | The chat where you give instructions and verify the result. Codex, Cursor, Kimi Code, ZCode, Grok Build, Claude Code, and Devin can take this role. |
| **Bridge** | A local MCP server. It starts or resumes a worker turn, tracks the task, and returns results. No GUI automation or model API proxy. |
| **Worker** | A separate CLI process. Bundled configurations cover Antigravity, Claude Code, Codex CLI, Cursor, DeepSeek Harness, Devin CLI, Grok Build, Kimi Code, MiniMax Code, OpenCode, and ZCode. Run `list_agents` to see what is available on *your* machine. |

"Local" means the **bridge** runs on your machine, not that prompts never leave it. Each worker still talks to its own provider with its own account. The task `cwd` is a working directory, not a sandbox. Results, transcripts, and receipts under `$AGENT_BRIDGE_HOME` (default `~/.agent-bridge`) are **plaintext** local files — keep them outside Git and review them before sharing.

## Working with tickets

| When you want to… | Use |
| --- | --- |
| Discover workers or save a routing preference | `list_agents` · `set_preferences` |
| Send one ticket and collect its receipt | `dispatch_ticket` (default `agent="antigravity"`, default wait 480 s; keep it below your host's MCP timeout) |
| Run independent tasks in parallel or resume a session | `dispatch_task`; keep each `task_id`, then `wait_task` (default 180 s) and `get_result` |
| Check on a quiet worker or inspect what it did | `check_task` · `get_transcript` |
| Stop a turn, inspect sessions, or shut down a worker | `cancel_task` · `list_sessions` · `end_session` |

A wait timeout is not a worker failure. A separate `stall_timeout_sec` watchdog (default 600 s) detects a worker that stops producing output; `check_task` reports `silent_for_sec`. To read long results, follow `next_cursor` while `has_more` is `true`. Bridge never automatically replays a failed prompt. See [work tickets and local records](SETUP.md#work-tickets-and-local-records), [failure diagnostics](SETUP.md#acp-failure-diagnostics), and [quota reporting](SETUP.md#remaining-quota-in-list_agents).

For Codex JSONL, Bridge credits specific reconnect signals and growth of the
active native thread's rollout. It checks file identity and size only, never
rollout contents. Discovery is bounded and can miss older legacy sessions,
redirected storage or nonstandard filenames. Existing bytes, timestamps,
unrelated sessions and a live PID do not buy time. A completely silent model
step with no observable growth can still stall. The independent `turn_timeout_sec`
cap applies even to continuous retries.

For multiple workers, dispatch with a small routing envelope such as
`metadata={"ticket_id": "work-29", "reply_to": "reviewer"}` (up to 16 string
pairs, 512 characters each). Use `wait_next_event(timeout_sec=45)` to get the
oldest unacknowledged completion in this home, or a timeout with the active count.
The inbox accepts 1–300 seconds (default 45). Keep 45 until the new server is active.
Before using 300, verify the host's effective MCP call timeout exceeds 300 seconds
with headroom for transport and settlement. Worker silence limits do not extend host calls.
Pass `exclude_task_ids=[...]` to skip completions already delivered for a decision
on that call. On each call, a coordinator should pass every task ID already delivered
to its seat. After a reconnect, reconcile with an unfiltered
`list_active_tasks(include_unacked=true)` and the seat's delivery ledger, deduplicating
by task ID. The list applies only to that call and never reserves, acknowledges,
closes, or re-dispatches a task. Only the original seat calls `ack_task` after the
decision is made.
Call `get_result` as needed and `ack_task(task_id)` **after** handling the result.
A timeout and an unacknowledged replay both refer to the original dispatch.
`list_active_tasks()` includes queued, running and unacknowledged tasks. After
restart, this inbox retains recent tagged completions for up to 14 days.
The ordinary history limits also protect unacknowledged, untagged turns in
the instance that dispatched them during that window. An online reader can
report a lost writer in the same home when the recorded process identity
is confirmed gone. The 14-day window for newly recovered turns starts at
recovery. An interruption marked `needs_verification` requires checking the worker's last step
and actual changes before considering a retry. `ack_task(..., end_session=True)`
also closes a locally owned idle session when possible. Check `session_ended`
in the response. Explicitly set the top-level `readonly` boolean on both dispatch
tools. Codex `true` requests an OS read-only sandbox and refuses an unsupported
launch. Antigravity and other protocols reject `true` before launch. For an
explicitly accepted contractual review on those protocols, use `false` and the
[contractual read-only checklist](SETUP.md#read-only-dispatch).

**Optional Windows MXC trial.** A trusted coordinator can start stdio with
`agent-bridge --codex-mxc-write-root "X:\Workspaces\Example\slot-1" --codex-mxc-write-root "X:\Workspaces\Example\slot-2"`.
Repeat the flag once per trusted workspace, or supply just one pair. Provision
existing, absolute, mutually disjoint directories for every workspace and the
two dedicated homes, `AGENT_BRIDGE_HOME` and `CODEX_HOME`. Use a private process
environment and exclusive homes. Verify the executable and configuration before
launch. In the dedicated Bridge home's
`agents.toml`, set `[agents.codex]` to one absolute `.exe` in `command`,
`codex_gateway_passthrough=true` and an absolute `codex_gateway_path` with a
numeric loopback `openai_base_url`. Keep the executable and settings outside
all write workspaces. In the same `agents.toml`, set `enabled=false` under `[quota]`
to skip quota probes. Under `[server]`, `managed_work_root` can be a common parent
such as `X:/Workspaces/Example` when paired with `managed_volume_id`. The MXC write list still
requires an exact `cwd` match. It excludes parents, children and unlisted siblings.
Omit launcher fallbacks, extra arguments, environment overrides and yolo. The
flag applies to Codex writes only, on existing local drive paths without
junctions. Each write requests MXC at its own exact directory, with
per-turn temporary storage inside it. Controlled writes pin `CODEX_HOME` and
`CODEX_SQLITE_HOME` to the chosen dedicated Codex home before spawning. Prefer
separate homes for independent launchers. A single launcher with four exact
roots can share one dedicated Codex home; concurrent database writes may contend.
Bridge removes only its own empty leaf
on launch refusal or confirmed exit. Files and uncertain directories stay in
the workspace. Start a fresh session after a restart or when changing mode or
workspace. Read-only turns keep their read-only sandbox. The receipt records the
requested launch mode separately from any independently observed permissions.

**Result integrity.** New settled success and failure artifacts carry
`result_bytes` and `result_sha256` for the original UTF-8 bytes. Join all pages,
then compare both values with the final receipt. The first page can report
`result_complete=true` while `has_more=true` because the artifact was verified
but the caller has only received a page. Older artifacts can still paginate
with `result_integrity=legacy_unverified`. For a missing or damaged file, the
remaining state text is partial evidence. [Result states and recovery](SETUP.md#result-integrity).

**Codex failure receipts.** On abnormal turns, `get_result` keeps the original
aggregate and outcome. An optional `final_answer` points to a unique explicit
`item.completed` agent message with phase `final_answer`. Match its task and
session IDs, then call `get_result` with `cursor=result_offset` and collect exactly
`chars` Unicode characters using `next_cursor` (limit each page to the remaining
length). Require `result_complete`, the same locator on every page, and verify
the UTF-8 `sha256` of the assembled range. `final_answer.result_sha256` covers the full
aggregate. The 1-based `event_index` identifies the worker frame within this
task, alongside the original `item_id`. Only the frame is complete. An answer
cannot authorize a retry, acknowledge a ticket or change a failed outcome.
Legacy tickets or ambiguous, incomplete or unverifiable sources have no locator.
The locator requires a single observed thread and turn start, uniquely identified
messages with explicit phases, and an intact result artifact. The first 4,096
items bound identity tracking. A large message may be clipped in the transcript
while its complete frame remains addressable in the result.
Contradictory identity, role or completion markers on a message or its envelope
withhold the locator. An explicit turn binding lasts for one exec process.
Only a separate ticket may follow up on that thread with a different turn.

`command_summary` reports observed counts in stream order. `first_failure` can
be `unknown`. `first_identified` points to the earliest structured observation
of a `nonzero_exit`, `reported_denial` or `inconsistent` outcome. Both locators
use the task-local event index. Counts keep the original worker-stream semantics.
When `incomplete` is true, counts may include observations outside the turn or
with conflicting evidence. Such completions cannot prove a nonzero exit or
refusal for this turn. Within a ticket, an item ID collision also withdraws
earlier command evidence for that ID. Only the first 4,096 distinct tracked
items can supply command locators or a verified `last_exit`. The legacy
warning still counts later observations and reports the raw last exit.
`output_truncated` concerns command output independently
of answer completeness. A reported denial names no authority.
A nonzero exit alone identifies neither a refusal nor its cause. Pending commands
and incomplete streams leave outcomes uncertain. To distinguish host approval
from provider or tool failure, correlate the ticket and event with a redacted
host decision, service request outcome or worker launch record. Verify side
effects independently. Bridge observes completions after worker actions and
cannot prevent a later action already undertaken by the native worker.

**Who decides when to delegate?** The default, `auto`, leaves that judgment to the coordinator. First connect does not ask you to pick a mode. Choose `manual` to require explicit requests (enforced server-side unless `user_requested=true`), or `eager` to prefer delegating multi-step work. Configure `[coordinator] mode` in `~/.agent-bridge/agents.toml`, or override a single host with `AGENT_BRIDGE_MODE`. The [coordinator rulebook](ORCHESTRATION.md) is optional; `[server] auto_install_skill` is off by default.

## Using the dashboard

HexaHarbor includes an optional local usage & billing dashboard that stays completely out of the MCP tool list (zero extra tool context for coordinators). It binds strictly to IPv4 loopback (`127.0.0.1` or `localhost`, default `127.0.0.1:8765`, or the host/port saved in `service.json`) and is accessible to local processes on the machine.

```powershell
agent-bridge dashboard                 # foreground; binds 127.0.0.1:8765 (or service.json) and opens browser
agent-bridge dashboard --port 9000 --no-open
agent-bridge dashboard start           # detached background service (add --open or --tray as needed)
agent-bridge dashboard stop            # stop the background service
agent-bridge dashboard restart         # restart the background service
agent-bridge dashboard status          # print service status JSON only
agent-bridge dashboard tray            # Windows system tray (--stop to close)
```

- **Foreground vs. background mode**: `agent-bridge dashboard` (alias `dashboard serve`, with `--host`, `--port`, `--no-open`) runs interactively in your terminal until you press `Ctrl+C`, opening the browser automatically unless `--no-open` is passed. `agent-bridge dashboard start` (with `--host`, `--port`, `--open`, `--tray`) runs as a detached background service (without a console window on Windows, writing logs to `~/.agent-bridge/billing/dashboard.log`, and only opening the browser if `--open` is passed). When Windows sign-in autostart is enabled, Windows launches `dashboard start` silently after you sign in so the dashboard stays running in the background.
- **Windows sign-in and tray settings**: On the first explicit dashboard start for a Bridge home with no saved settings, both sign-in startup and the tray icon are enabled. If another Bridge home already owns the Windows sign-in entry, it keeps it. To change either switch, use the dashboard’s **Management (管理)** tab and save. Later starts respect your choices.
- **Chinese / English UI switch**: Use the **CN / EN** switch in the top-right corner of the dashboard header (Simplified Chinese by default). The choice is saved in `~/.agent-bridge/billing/preferences.json` (independent of `service.json` first-use defaults) and syncs with the Windows system tray for the same Bridge home.
- **Status queries are read-only**: `agent-bridge dashboard status` only prints the service status JSON. It does **not** start the background service, initialize first-use settings, register autostart, or launch the tray.
- **Local statistics & estimates only**: Metering reads task receipts and saved state JSON (which may include a result preview) and writes only task metadata and token counters into `~/.agent-bridge/billing/usage_ledger.jsonl` (prompts and output bodies are never stored in the ledger or exported). Token totals, cache hit rates, USD API list-price conversions (from built-in public reference snapshots or your `pricing.json` overrides), and harness discount rules are **local reference statistics and estimates only — not an official provider bill and not a billing basis**. Models without a matched price or tasks without token breakdowns are explicitly excluded rather than counted as `$0`.
- **Update notice is informational only**: The update notice in the web UI (as well as the Windows tray menu and `agent-bridge dashboard update`) is only a notice and does **not** automatically check for releases or upgrade Bridge. When you want to upgrade, follow [Updates](SETUP.md#update) manually.

For storage retention (`100 MiB` / `180 days` defaults), pricing overrides, and file formats, see [Usage and billing dashboard](SETUP.md#usage-and-billing-dashboard).

## Extend or contribute

- [Add a worker](skills/add-worker/SKILL.md) or [connect another coordinator](skills/add-coordinator/SKILL.md). A standard ACP CLI can often be added through configuration alone.
- [Development guide](CONTRIBUTING.md): run `uv run --extra dev pytest` from a clone. `tests/` is for pytest; live drills use `lab/`, generated by `scripts/setup_lab.py` and not in git.
- [Updates](SETUP.md#update): close coordinators using Bridge (and stop the background dashboard service if running), run `agent-bridge upgrade`, then restart them. Install this fork from Git; the command is `agent-bridge` and the Codex MCP server name in the example is `agent_bridge`.

Derived from **Agent-Bridge** by FeiZhuLulu. This fork is [AGPL-3.0-only](LICENSE); the [upstream MIT notice](LICENSES/Agent-Bridge-MIT.txt) is preserved. See [NOTICE](NOTICE.md) for full licensing and third-party attributions.
