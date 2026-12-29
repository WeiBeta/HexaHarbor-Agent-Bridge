"""Sanitization for worker-derived diagnostic text before it crosses into
trusted surfaces (state.json, transcripts, MCP responses, logs).

Worker output is untrusted: a worker can print anything, including secrets
it read from its environment. Anything persisted or returned to the
coordinator must pass through ``redact_diagnostic`` first. Only diagnostic
channels (error text, warnings, stderr tails) are sanitized — result bodies
and structured event payloads are the product's output and are left alone.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from typing import Literal

_REDACT_LIMIT = 4096

# Whole, unredacted protocol bodies, never substrings of redacted text.
# Hard limit: ten exact bodies. Remove each one with the root cause.
# Keep these gates and skills/agent-bridge/references/known-noise.md in sync.
_DRIVES = "Attempting to perform the InitializeDefaultDrives operation on the 'FileSystem' provider failed."
_WEBSOCKET = "ERROR codex_api::endpoint::responses_websocket: failed to connect to Responses WebSocket stage=Unknown"
_TRACING_UTC = r"(?:([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z) )?"
_WEBSOCKET_LINE = re.compile(_TRACING_UTC + re.escape(_WEBSOCKET))
# Native shlex_join can quote the executable when Program Files contains spaces.
_PWSH = re.compile(
    r"""(?:(["'])(?:[a-z]:[\\/][^"'\r\n]*[\\/])?pwsh(?:\.exe)?\1"""
    r"""|(?:[a-z]:[\\/][^\s"'<>|&;]*[\\/])?pwsh(?:\.exe)?)(?=[ \t]|\Z)""",
    re.IGNORECASE | re.ASCII,
)
PlatformNoise = dict[Literal["mxc_default_drives", "responses_websocket"], int]


def _line_body(text: str) -> str:
    return text.removesuffix("\r\n") if text.endswith("\r\n") else text.removesuffix("\n")


def is_pwsh(command: object) -> bool:
    return isinstance(command, str) and "\n" not in command and "\r" not in command and _PWSH.match(command) is not None


def pwsh_launch(command: object) -> bytes | None:
    # Only used for start/completion consistency within one turn. Long
    # commands cannot amplify memory or leave a second copy in diagnostics.
    if not isinstance(command, str) or not is_pwsh(command):
        return None
    return hashlib.sha256(command.encode("utf-8", errors="surrogatepass")).digest()


def mxc_drives_candidate(command: object, output: object) -> bool:
    """An output candidate only. The caller must certify this exact command and launch."""
    return (
        is_pwsh(command)
        and isinstance(output, str)
        and len(output) <= len(_DRIVES) + 2
        and _line_body(output) == _DRIVES
    )


def websocket_connect_failure(line: str) -> bool:
    match = _WEBSOCKET_LINE.fullmatch(_line_body(line))
    if match is None:
        return False
    if match[1] is not None:
        try:
            datetime.fromisoformat(match[1])
        except ValueError:
            return False
    return True


def benign_platform_noise(*, mxc_commands: int, stderr: str, confirmed: bool) -> PlatformNoise:
    """Only count fixed identifiers after settlement. Never copy worker text or infer the outcome."""
    if not confirmed or (stderr and not websocket_connect_failure(stderr)):
        return {}
    counts: PlatformNoise = {}
    if mxc_commands:
        counts["mxc_default_drives"] = mxc_commands
    if stderr:
        counts["responses_websocket"] = 1
    return counts


def redact_diagnostic(text: str) -> str:
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    text = re.sub(r"(?im)^.*(?:authorization|(?:set-)?cookie)\s*[:=].*$", "[redacted]", text)
    text = re.sub(
        r"""(?i)(\b(?:[\w-]*(?:token|secret|password|api[_-]?key)|authorization|cookie)\b["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;]+)""",
        r"\1[redacted]",
        text,
    )
    text = re.sub(r"(?i)\b(?:bearer|basic)\s+\S+", "[redacted]", text)
    text = re.sub(r"""(?i)\b(?:https?|wss?)://[^\s<>"']+""", "[redacted URL]", text)
    text = re.sub(r"\b(?:sk-[\w-]+|gh[pousr]_\w+|tp-[A-Za-z0-9_-]{16,})\b", "[redacted]", text)
    return text[:_REDACT_LIMIT]
