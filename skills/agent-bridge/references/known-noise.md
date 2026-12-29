# Known platform noise

Hard limit: **10 entries**. Remove an entry as soon as its root cause is fixed. Never infer success from text. Look for counts in `benign_platform_noise` in the settled receipt or `get_result`. Older results have no grade.

| Exact line body | Evidence required |
| --- | --- |
| `Attempting to perform the InitializeDefaultDrives operation on the 'FileSystem' provider failed.` | `mxc_default_drives` — the same MXC pwsh command reports completed and integer exit 0. Keep the command output. The launch must request MXC explicitly (Windows read-only or the dedicated write launcher). A request is not proof of OS enforcement. |
| `ERROR codex_api::endpoint::responses_websocket: failed to connect to Responses WebSocket stage=Unknown` | `responses_websocket` — Observe the complete record on this invocation’s stderr before `turn.completed`. Require a successful turn and process exit 0. |

Match the entire body, including case, punctuation and spaces. These conservative gates require an isolated body (the full aggregated output or a single stderr record) and unambiguous completion. Keep mixed streams for review. Failed tool calls and uncertain cross-stream order prevent grading. LF/CRLF or end of input is allowed. The tracing line may have the standard UTC timestamp (e.g. `2026-01-02T03:04:05.123456Z `). No other prefix, suffix or normalization qualifies. Never grade clipped, ambiguous, mixed-error, pending, failed or cancelled evidence. Other diagnostics retain their normal treatment and redaction. A grade cannot override a failed command or certify a business result.
