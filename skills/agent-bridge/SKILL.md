---
name: agent-bridge
description: Coordinate local worker agents (Grok Build, Kimi Code, Antigravity, DeepSeek Harness, OpenCode, Claude Code, Codex CLI, Devin CLI, ZCode, MiniMax Code) through the Agent Bridge MCP tools. Use when dispatching implementation, research, or test work to a worker; when the user mentions Agent Bridge, dispatch_task, or a worker by name; or when deciding whether to delegate a coding task instead of doing it yourself.
---

# Dispatching workers through Agent Bridge

You are the coordinator: users talk only to you, and you call the workers. Workers are reached **only** through the Agent Bridge MCP tools (`list_agents`, `set_preferences`, `dispatch_task`, `wait_task`, `check_task`, `get_result`, `get_transcript`, `cancel_task`, `list_sessions`, `end_session`). If those tools are missing from this session, stop and say so — never run `grok`, `kimi`, `agy`, `dsh`, `opencode`, `claude`, `claude-agent-acp`, `codex`, `devin`, `zcode-acp-server`, or `mcode` CLIs directly, and never drive their GUIs. The same product can be a coordinator and a worker; those are different processes.

## Choose the read-only boundary before dispatch

For both `dispatch_task` and `dispatch_ticket`, set the **top-level boolean** `readonly` explicitly. Never use `metadata.readonly`, even as a string.

| Protocol and contract | `readonly` | What to verify |
| --- | --- | --- |
| Codex, enforced read-only | `true` | Requests the OS read-only sandbox. Refuse launch if unsupported. Verify actual enforcement independently. |
| Codex, authorized writes | `false` | Stay within the ticket's write set. An MXC write launcher accepts only its exact approved workspaces. |
| Antigravity (agy) and every other non-Codex protocol | `true` | Registry rejects both routes before dispatch with `readonly requires the codex protocol`. Stop the rejected ticket. |
| Separately authorized contractual read-only review on another protocol | `false` | Only on a **new** ticket that explicitly accepts this contract and supports host verification. Apply the checks below. |

1. Freeze a disposable, independent copy at a fixed revision. Exclude `.git`, shared Git metadata, hard links, redirects and write-through paths. Record the source and disposable copy separately.
2. Require an empty write set inside and outside the copy. Deliver only in the final response. No file reports, build or test writes, or commits.
3. Require the host's complete before/after manifests and SHA-256 for every file, including ignored, added and deleted files. Bridge's `snapshot_workspace` is supplementary. An unavailable snapshot does not overturn a complete unchanged host manifest.
4. Stop acceptance and preserve evidence on a difference, an observed outside effect or missing host evidence. Do not submit a different form of the rejected ticket. A zero net difference shows only the observed end state. Temporary writes, effects outside the observed boundary and OS enforcement remain unproven. The full eight-point contract is in SETUP.md.

See [known platform noise](references/known-noise.md) for exact, outcome-bound diagnostic grades. They do not certify delivery.

Codex exec and resume can refresh the silence clock on turn-bound retry frames or measured growth of the matching native rollout. Only basic file metadata is sampled. A wholly silent step can still stall. Use a separate `turn_timeout_sec` to cap total time.

Use `wait_next_event` for the oldest unacknowledged completion (1–300 seconds, default 45). Keep 45 until the new server is active. Use 300 only if the effective host MCP call timeout exceeds 300 seconds with margin. The worker stall timeout does not extend host calls.

Bridge launches Antigravity (AGY) workers with `AGY_FAST_SWARM_RULES=off` on both fresh and resumed turns. This disables the agy-fast SessionStart rule generator that can write `GEMINI.md`. The launch stops if the environment policy blocks the switch. This precaution does not enforce read-only access.

## Before anything: read the policy

Call `list_agents` first. Its result carries:

- `coordinator.mode` — `manual`: dispatch only what the user explicitly asked for (`dispatch_task` requires `user_requested=true`); `auto`: your judgment via Step 1; `eager`: prefer dispatching multi-step work.
- `coordinator.instructions` — the user's persistent routing preferences. They override Step 2 below. When the user states a lasting preference in chat, persist it with `set_preferences` (its `instructions` argument replaces the stored text — read the current value first and write the merged result; effective immediately in this instance, elsewhere at next start). One-off wishes are not preferences; follow them without persisting.
- `coordinator.managed_work_root` / `coordinator.managed_volume_id` — when configured, the local managed workspace root and expected volume identity. Follow the local workspace policy in `coordinator.instructions`. Stop if the assigned workspace is unavailable.
- `coordinator.runtime_context` / `coordinator.dispatch_enabled` — a top-level host is `coordinator` / `true`. If `dispatch_enabled` is false, this Bridge was inherited inside a worker: stop dispatching immediately. Do not call `dispatch_task`, `set_preferences`, `cancel_task`, or `end_session`. `user_requested=true` does not bypass that. Nested instances write under a `nested/` data directory so they cannot share the coordinator's `state.json`.
- `env.proxy` / `env.warnings` — a null proxy on a direct network is normal; on a machine that needs one, fix `[env.proxy]` in `agents.toml` instead of retrying a failed dispatch.
- `agents[].quota` — remaining plan per worker: `status` ok / exhausted / unknown, `windows[]` with `remaining_percent` and `resets_at` / `resets_in_sec` (Codex 5h + weekly, Kimi Code limits, Claude 5h + weekly, Grok weekly), optional `balance` when reported by the provider, `plan`, `cached` / `stale`, `detail`. Information, not a routing rule: `exhausted` means the turn will most likely fail — prefer another worker or tell the user when it resets; `unknown` means Bridge could not read it (unsupported CLI, API-key login, timeout — the reason is in `detail`), never that it is empty. Quota does not change `available`. Custom API/auth endpoints are unsupported and return `unknown` before credentials or cached quota are read. Cached readings expire at the earliest window reset. DSH balance lookup is unsupported.

Claude `status`: shared `5h`/`weekly` only. Before dispatch, even if `ok`, check the target model's `weekly:opus`/`weekly:sonnet`: 0% is exhausted; missing/null unknown. Report reset time or a user-permitted alternative. Model-only data leaves shared status unknown.

## Step 1 — dispatch, or do it yourself?

A cost question, not a category question; "it is implementation work" is never by itself a reason to dispatch.

Do it yourself when: after reading 1–2 files you already know the exact edit; the whole job is reading a little code and answering; or writing the dispatch message would cost more than making the change.

Dispatch when: the change spans several files or needs exploration you have not done; tests must be written or a build/test loop iterated; breadth research across many sources; or not dispatching would eat many turns of mechanical work.

Examples: "fix the README typo" → yourself. "Add a None check at line 120" → yourself, even though it is implementation. "Add retry logic to the ACP adapter with tests" → Grok. "Port this 4000-line module" → Kimi (`kimi-code/k3-256k`). "Survey how other CLIs handle session resume" → Antigravity.

## Step 2 — which worker (user instructions override this)

- **Antigravity (Gemini):** research, surveys, breadth-heavy or lightweight tasks.
- **Grok Build:** default implementer — features, refactors, tests, multi-file code.
- **Kimi Code:** second implementer — Grok busy or wrong, independent second take, or big single-context jobs.
- **OpenCode:** optional third implementer — user asked for it, wants a connected provider/model, or Grok and Kimi are busy.
- **Claude Code:** optional implementer — user asked, or Grok and Kimi are busy. Worker binary is `claude-agent-acp`.
- **Codex CLI:** optional implementer — user asked, or others are busy. Desktop-bundled `codex exec`, not the Desktop GUI; startup failures before JSONL are returned in `get_result.error`.
- **Devin CLI:** optional implementer — user asked, or others are busy. `devin acp`, not Devin Desktop; model ids carry the level (`swe-1-7-medium`), `effort` is ignored with a warning.
- **ZCode:** optional implementer — user asked, or others are busy. Worker is `zcode-acp-server`, not the ZCode app. Mode is forced to `yolo`.
- **MiniMax Code:** optional implementer — user asked, or others are busy. `mcode acp`. Permission is forced to `bypassPermissions`.
- **DeepSeek Harness:** only when others are unavailable or the user asks.

## The dispatch loop

1. `dispatch_task` returns immediately and suits fan-out: dispatch independent tasks up front instead of waiting serially one by one, and keep the original `task_id` only to wait on and collect that existing run (never re-dispatch on `wait_task` timeout). An approved follow-up execution is a new `dispatch_task` (gets a new `task_id`, may reuse the same `session_id`, and must record correlation and budget separately) — do not bind an entire work item to one `task_id` or treat a follow-up turn as retrieving the original task. Set `cwd` to the explicitly assigned existing task workspace (absolute). Reuse the bound path on follow-up. Do not infer the workspace from the Bridge install path or coordinator directory. The `message` must be self-contained: background, absolute paths, acceptance criteria, things not to do. Leave `model`/`effort` unset unless you have a reason (`xhigh` is available for agy and codex and stays distinct from `max`; other workers reject it); slugs and effort mappings per worker are documented in ORCHESTRATION.md in the Agent-Bridge repo.
2. Poll `wait_task` under an adjustable overall deadline (e.g. a tunable 15–30 min budget), never an unbounded loop. A timeout (`timed_out=true`) is **not** failure — call `wait_task` again on the same `task_id` with no three-call limit; per-call `timeout_sec` is only a host poll window, separate from your overall deadline and worker `turn_timeout_sec`. On-disk receipts and `state.json` are not push events — an idle parent turn is not guaranteed to wake automatically, so keep an active receiving turn. Return to the coordinator after each wait round. Handle queued stops or new orders before waiting again; never loop rounds inside one script. There is no batch wait: if ready results can be delivered individually, keep at most one short wait per task and handle errors separately; otherwise rotate fairly. On wind-down, stop dispatching and collect only as authorized. On strict pause, issue no more waits, checks, or result reads. At deadline, hand off live `task_id` / `session_id`; stopping reception neither resets budgets nor authorizes `cancel_task` or `end_session` on active sessions. `silent_for_sec` in the payload is the time since the last observed worker activity (including verified Codex retries and native rollout growth); a turn silent past `stall_timeout_sec` (default 600) ends `failed` / `stop_reason="stalled"` — inspect `get_transcript` and workspace state first, raise that worker's limit in `agents.toml` if the step was legitimately long, or continue on the same `session_id` once safe. `turn_timeout_sec` (default 0 = off) instead caps a turn's wall-clock and ends `failed` / `timed_out`. `dispatch_task` and every terminal task answer (`wait_task` / `check_task` / `get_result` / `cancel_task`) carry `persisted`; `false` means `state.json` could not be written — the answer is still valid but may not survive a restart. `files_changed` lists only paths inside the task `cwd`; outside-cwd paths land in `files_outside_cwd` (absolute, capped the same way, `files_outside_cwd_total`). A warning that `session/load` failed and prior context is lost means a fresh native session — re-supply context next message. Size `timeout_sec` under the host MCP tool timeout:
   - Codex: `tool_timeout_sec` 600; default 180 is fine.
   - Cursor: host ~45–60 s; pass ~30 and loop.
   - Kimi Code: configure `toolTimeoutMs` 600000; otherwise ~45 s polls.
   - ZCode: configure `timeoutMs` 600000; otherwise ~15–20 s polls.
   - Grok Build: official default `tool_timeout_sec` is 6000; set 600. If unsure or the host kills the call, ~30–45 s polls.
   - Claude Code: per-server `timeout` 600000 (ms) in `.mcp.json`. CLI default is long; if unsure, ~45 s polls.
3. Collect and report each task as soon as it reaches terminal status without waiting on slower tasks: call `get_result` (while `has_more` is true, call again with `cursor=next_cursor` and concatenate pages), then verify the assembled UTF-8 result against the ticket’s `result_bytes` and `result_sha256` when available, and verify the work separately via `git status` / `git diff` and the relevant build and tests. Never trust the worker's self-report. Grok's real model is `observed_model` (its "I am Grok X" banner is baked at `/new` and does not track model switches). OpenCode, Claude Code, ZCode, and MiniMax Code `observed_model` / `observed_effort` are the last values Bridge set after mapping, not a live sampler. An empty Kimi result with non-empty `warnings` is a failed turn, not a no-op.
4. If review fails on a finished turn, `dispatch_task` again on the same `session_id` (creates a new `task_id` with separate correlation and budget tracking) with a concrete problem list — at most three follow-ups, then fix it yourself and tell the user.
5. Summarize the diff, leftover risk, and worker usage. Call `end_session` only when a finished session is no longer needed, never on active or handed-off sessions.

ACP failures retain string `error` plus optional `failure`. If `failure.prompt_may_have_been_sent` is true or evidence is missing, do not blindly replay; false is not proof of safe retry. Bridge never auto-retries prompts. An empty failed turn can qualify for a manual 429 recovery decision only with a verified transient upstream response, durable failure and worker exit, independent no-effect evidence, the same live resumable binding, and an external durable attempt reservation within deadline and cooldown. See SETUP.md for the exact gates.

For optional retry deduplication, send a UUID `request_id` on the first `dispatch_task` call, then retry with the same ID and original arguments; keep `session_id` omitted if it was originally omitted. Adding an ID only on retry cannot deduplicate the first call. Identical retries reuse the task (`reused=true`) while the task/request binding is retained; different arguments are rejected, and normal dispatch validation still applies. Across a single-instance restart, `request_id` deduplication can recover if the retained task and request binding were successfully persisted to `state.json` and restored on startup, but recovery is not guaranteed if storage is lost, corrupted, failed to persist (`persisted=false`), or was pruned. Another concurrently active Bridge instance does not share deduplication (no cross-instance idempotency), and worker side effects are still not guaranteed exactly-once.

Task and session ownership stays with the creating Bridge instance (`list_sessions` covers `current_instance` only). Another instance can read `check_task` / `get_result` snapshots from `state.json` (`from_state: true`, `silent_for_sec: null`), but cannot take over `wait_task`, `cancel_task`, `end_session`, or `session_id` follow-ups.
