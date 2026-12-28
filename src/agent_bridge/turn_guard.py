"""Bound streamed tool loops without recording command bodies or arguments."""

from __future__ import annotations

import hashlib
import json
import re
from collections import deque
from typing import Any

from agent_bridge.diagnostics import redact_diagnostic
from agent_bridge.models import TERMINAL_STATUSES, Task

_OPAQUE_CODEX_CALL = object()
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


def _call_digest(server: str | None, name: str, args: Any) -> bytes:
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            args = args.strip()
    signature = json.dumps([server, name, args], sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(signature.encode()).digest()


def _patch_evidence(change: dict[str, Any]) -> dict[str, str]:
    keys = ("content", "diff", "patch", "sha256", "hash", "content_hash", "patch_hash", "diff_hash", "digest")
    return {key: change[key] for key in keys if isinstance(change.get(key), str) and change[key]}


def _codex_arguments(kind: str, item: dict[str, Any]) -> Any:
    # An explicit {} is a real input. Missing inputs cannot establish a repeat.
    for key in ("arguments", "input", "command"):
        if item.get(key) is not None:
            return item[key]

    if kind == "file_change" or "changes" in item:
        # Exec normally emits only path/kind. Without a whole-patch identity,
        # every target needs evidence: a partially projected batch can also repeat.
        patch = _patch_evidence(item)
        changes = item.get("changes", [item])
        if not isinstance(changes, list) or not changes:
            return _OPAQUE_CODEX_CALL
        inputs = []
        for change in changes:
            if not isinstance(change, dict):
                return _OPAQUE_CODEX_CALL
            evidence = _patch_evidence(change)
            if not (patch or evidence):
                return _OPAQUE_CODEX_CALL
            inputs.append((change.get("path"), change.get("kind"), evidence))
        return patch, inputs

    if kind == "collab_tool_call" and item.get("prompt"):
        return item["prompt"]
    if item.get("query"):
        return item["query"]
    return _OPAQUE_CODEX_CALL


class ToolLoopAborted(Exception):
    """Only ordinal numbers and stable loop labels cross this boundary."""


def _frame_prefix(raw: str) -> dict[str, Any]:
    """Read complete header fields of an incomplete JSON object.

    Consume arguments as opaque JSON values. Only protocol containers are
    traversed, so a type tag in a string or a nested argument cannot count.
    """
    decoder = json.JSONDecoder()
    containers = {"": {"item", "step_update", "tool_info"}, "step_update": {"tool_info"}}

    def space(pos: int) -> int:
        while pos < len(raw) and raw[pos] in " \r\n\t":
            pos += 1
        return pos

    def header(pos: int, section: str) -> tuple[dict[str, Any], int]:
        fields: dict[str, Any] = {}
        pos = space(pos)
        if not raw.startswith("{", pos):
            return fields, pos
        pos = space(pos + 1)
        while raw.startswith('"', pos):
            try:
                key, pos = decoder.raw_decode(raw, pos)
                pos = space(pos)
                if not raw.startswith(":", pos):
                    break
                pos = space(pos + 1)
                if key in containers.get(section, set()) and raw.startswith("{", pos):
                    fields[key], pos = header(pos, key)
                else:
                    value, pos = decoder.raw_decode(raw, pos)
                    if isinstance(value, str) and key in {"type", "event", "step_type", "tool", "name"}:
                        fields[key] = value
            except (ValueError, RecursionError):
                break
            pos = space(pos)
            if not raw.startswith(",", pos):
                break
            pos = space(pos + 1)
        return fields, pos + int(raw.startswith("}", pos))

    return header(0, "")[0]


class ToolWatch:
    def __init__(self, task: Task) -> None:
        self.task = task
        self.calls: deque[tuple[bytes, str]] = deque(maxlen=12)
        self._recent_failures: deque[str] = deque(maxlen=3)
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

    def truncated_tool(self, raw: str, *, agy: bool = False) -> bool:
        """Recognise an interrupted tool frame without exporting partial arguments."""
        obj = _frame_prefix(raw)
        if agy:
            event = obj.get("event") or obj.get("type")
            step = obj.get("step_update", obj)
            if event not in {"tool", "tool_call"} and not (
                event == "step_update" and (step.get("step_type") == "tool" or "tool_info" in step)
            ):
                return False
            name = step.get("tool_info", {}).get("name") or "tool"
        else:
            item = obj.get("item", {})
            kind = item.get("type")
            if obj.get("type") not in {"item.started", "item.completed"} or kind not in _CODEX_TOOL_TYPES:
                return False
            name = item.get("tool") or item.get("name") or kind
        self.started(name)
        return True

    def completed(self, name: str, args: Any, failed: bool, call_id: Any = None, *, server: str | None = None) -> None:
        if self.task.status in TERMINAL_STATUSES:
            return
        if isinstance(call_id, str) and call_id:
            if call_id in self.seen:
                return
            self.seen.add(call_id)
        digest = None if args is _OPAQUE_CODEX_CALL else _call_digest(server, name, args)
        self.count += 1
        self.failures = self.failures + 1 if failed else 0
        self.task.last_tool = _safe_tool_name(name)
        self.task.last_active_step = f"tool {self.count}"
        if self.task._progress is not None:
            self.task._progress()
        summary = f"step {self.count} {self.task.last_tool}: {'failed' if failed else 'completed'}"
        if digest is not None:
            self.calls.append((digest, summary))
        if failed:
            self._recent_failures.append(summary)
        if self.failures >= 8:
            self.task.warnings.extend(self._recent_failures)
            raise ToolLoopAborted("8 consecutive tool errors")
        cause = ""
        if digest is not None and len(self.calls) == 12:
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
        args = _codex_arguments(kind, item)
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
