"""Bound streamed tool loops without recording command bodies or arguments."""

from __future__ import annotations

import hashlib
import json
import re
from collections import deque
from typing import Any

from agent_bridge.diagnostics import redact_diagnostic
from agent_bridge.models import TERMINAL_STATUSES, Task

_CODEX_TOOL_TYPES = {
    "command_execution",
    "mcp_tool_call",
    "file_change",
    "dynamic_tool_call",
    "web_search",
    "collab_tool_call",
    "tool_call",
}

_DURATION = re.compile(
    r"\b(?:resets?\s+in|retry[- ]after\s*:?)\s*(?:(\d{1,6})\s*h(?:ours?)?\s*)?"
    r"(?:(\d{1,6})\s*m(?:in(?:ute)?s?)?\s*)?(?:(\d{1,6})\s*s(?:ec(?:ond)?s?)?)?(?!\w)",
    re.I,
)


def retry_after_seconds(text: str) -> int | None:
    if not re.search(r"\b429\b|quota|resource_exhausted|rate[ _-]?limit", text, re.I):
        return None
    for match in _DURATION.finditer(text):
        if any(match.groups()):
            hours, minutes, seconds = (int(value or 0) for value in match.groups())
            return hours * 3600 + minutes * 60 + seconds
    return None


def _safe_tool_name(name: str) -> str:
    if re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", name) and redact_diagnostic(name) == name:
        return name
    return "tool"


class ToolLoopAborted(Exception):
    """Only ordinal numbers and stable loop labels cross this boundary."""


class ToolWatch:
    def __init__(self, task: Task) -> None:
        self.task = task
        self.calls: deque[tuple[bytes, str]] = deque(maxlen=12)
        self.failures = 0
        self.count = 0
        self.seen: set[str] = set()

    def started(self, name: str) -> None:
        if self.task.status in TERMINAL_STATUSES:
            return
        self.task.last_tool = _safe_tool_name(name)
        self.task.last_active_step = f"tool {self.count + 1} started"
        if self.task._progress is not None:
            self.task._progress()

    def truncated_tool(self, raw: str) -> bool:
        """Recognise a broken tool frame without logging its partial arguments."""
        if not raw.lstrip().startswith("{"):
            return False
        # Bound the search to the header. Ignore names and values embedded
        # in a partially written command or argument object.
        header = re.split(r'"(?:parameters|arguments|command|input)"\s*:', raw[:4096], maxsplit=1)[0]
        tags = re.findall(r'"(?:type|event|step_type)"\s*:\s*"([\w.]+)"', header)
        kind = next((tag for tag in tags if tag in _CODEX_TOOL_TYPES), None)
        if not (
            (kind and ("item.started" in tags or "item.completed" in tags))
            or "tool" in tags
            or "tool_call" in tags
            or ("step_update" in tags and '"tool_info"' in header)
        ):
            return False
        name = re.search(r'"(?:tool|name)"\s*:\s*"([\w.-]{1,64})"', header)
        self.started(name[1] if name else kind or "tool")
        return True

    def completed(self, name: str, args: Any, failed: bool, call_id: Any = None, *, server: str | None = None) -> None:
        if self.task.status in TERMINAL_STATUSES:
            return
        if isinstance(call_id, str) and call_id:
            if call_id in self.seen:
                return
            self.seen.add(call_id)
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = args.strip()
        signature = json.dumps([server, name, args], sort_keys=True, ensure_ascii=True, separators=(",", ":"))
        digest = hashlib.sha256(signature.encode()).digest()
        self.count += 1
        self.failures = self.failures + 1 if failed else 0
        self.task.last_tool = _safe_tool_name(name)
        self.task.last_active_step = f"tool {self.count}"
        if self.task._progress is not None:
            self.task._progress()
        summary = f"step {self.count} {self.task.last_tool}: {'failed' if failed else 'completed'}"
        self.calls.append((digest, summary))
        cause = ""
        if self.failures >= 8:
            cause = "8 consecutive tool errors"
        elif len(self.calls) == 12:
            keys = [key for key, _ in self.calls]
            if len(set(keys)) == 1:
                cause = "12 identical tool calls"
            elif keys[:2] * 6 == keys:
                cause = "6 alternating tool pairs"
        if cause:
            self.task.warnings.extend(summary for _, summary in list(self.calls)[-3:])
            raise ToolLoopAborted(cause)

    def codex(self, obj: dict[str, Any]) -> None:
        if obj.get("type") not in {"item.started", "item.completed"}:
            return
        item = obj.get("item")
        if not isinstance(item, dict):
            return
        kind = str(item.get("type") or "")
        if kind not in _CODEX_TOOL_TYPES:
            return
        if obj["type"] == "item.started":
            self.started(str(item.get("tool") or item.get("name") or kind))
            return
        args = next((item[k] for k in ("arguments", "input", "command", "changes", "query") if k in item), None)
        result = item.get("result")
        failed = bool(
            item.get("error")
            or item.get("status") in ("failed", "error", "declined")
            or item.get("exit_code") not in (None, 0)
            or (isinstance(result, dict) and (result.get("isError") or result.get("is_error")))
        )
        server = item.get("server") if kind == "mcp_tool_call" else None
        self.completed(str(item.get("tool") or item.get("name") or kind), args, failed, item.get("id"), server=server)

    def agy(self, step: dict[str, Any]) -> None:
        info = step.get("tool_info")
        if not isinstance(info, dict):
            # An early frame can identify the tool step before its details.
            self.started(str(step.get("tool_name") or "tool"))
            return
        status = str(step.get("status") or info.get("status") or "").lower()
        if status in {"running", "pending", "in_progress", "started", "streaming"} and not info.get("error"):
            self.started(str(info.get("name") or step.get("tool_name") or "tool"))
            return
        self.completed(
            str(info.get("name") or step.get("tool_name") or "tool"),
            info.get("parameters", info.get("arguments")),
            bool(info.get("error") or status in {"error", "failed", "denied"}),
            info.get("call_id") or step.get("step_id"),
        )
