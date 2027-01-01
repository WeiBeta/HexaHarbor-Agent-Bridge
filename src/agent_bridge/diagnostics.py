"""Sanitization for worker-derived diagnostic text before it crosses into
trusted surfaces (state.json, transcripts, MCP responses, logs).

Worker output is untrusted: a worker can print anything, including secrets
it read from its environment. Anything persisted or returned to the
coordinator must pass through ``redact_diagnostic`` first. Only diagnostic
channels (error text, warnings, stderr tails) are sanitized — result bodies
and structured event payloads are the product's output and are left alone.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import threading
from datetime import datetime
from typing import BinaryIO, Literal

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


class BoundedOutput:
    """Drain diagnostics while retaining only a fixed-size prefix and tail."""

    def __init__(self, limit: int = 4096) -> None:
        if limit < 2:
            raise ValueError("bounded output requires at least two bytes")
        self._first_limit = limit // 2
        self._tail_limit = limit - self._first_limit
        self._first = b""
        self._tail = b""
        self._clipped = False
        self._lock = threading.Lock()

    def feed(self, block: bytes) -> None:
        with self._lock:
            first = min(self._first_limit - len(self._first), len(block))
            self._first += block[:first]
            remaining = block[first:]
            self._clipped |= len(self._tail) + len(remaining) > self._tail_limit
            self._tail = (self._tail + remaining)[-self._tail_limit :]

    def read(self, stream: BinaryIO) -> None:
        while block := stream.read(4096):
            self.feed(block)

    async def aread(self, stream: asyncio.StreamReader) -> None:
        while block := await stream.read(4096):
            self.feed(block)

    def snapshot(self) -> tuple[bytes, bytes, bool]:
        with self._lock:
            return self._first, self._tail, self._clipped

    @property
    def data(self) -> bytes:
        first, tail, _ = self.snapshot()
        return first + tail

    @property
    def clipped(self) -> bool:
        return self.snapshot()[2]

    def log_stderr(self, logger: logging.Logger, label: str, *, failed: bool = False) -> None:
        first, tail, clipped = self.snapshot()
        if not first and not tail:
            return
        # A clipped line can sever the field name from a secret value.
        raw = first.rpartition(b"\n")[0] + b"\n...\n" + tail.partition(b"\n")[2] if clipped else first + tail
        text = redact_diagnostic(raw.decode("utf-8", errors="replace"))
        # Shell diagnostics can embed paths and control sequences even after
        # URI/credential redaction.
        text = re.sub(r'(?i)(?:[a-z]:[\\/]|\\\\)[^\r\n"<>|]+', "[redacted path]", text)
        text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text).strip()
        logger.log(logging.WARNING if failed else logging.DEBUG, "%s stderr (truncated=%s): %s", label, clipped, text)


async def capture_probe(proc: asyncio.subprocess.Process, stdout: BoundedOutput, stderr: BoundedOutput) -> None:
    assert proc.stdout is not None and proc.stderr is not None
    readers = (
        asyncio.create_task(stdout.aread(proc.stdout)),
        asyncio.create_task(stderr.aread(proc.stderr)),
        asyncio.create_task(proc.wait()),
    )
    try:
        await asyncio.gather(*readers)
    finally:
        for reader in readers:
            if not reader.done():
                reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
