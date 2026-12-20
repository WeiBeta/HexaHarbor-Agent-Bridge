from __future__ import annotations

import json
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from agent_bridge.config import AgentConfig
from agent_bridge.models import AgyShellSandboxStatus, TaskFailure

_TERMINAL_POLICY: Final = "proceed-in-sandbox"
_MAX_SETTINGS_CHARS = 2 * 1024 * 1024
_BRIDGE_ROUTING_FLAGS = {
    "--project",
    "--new-project",
    "--conversation",
    "--continue",
    "--resume",
    "-c",
    "-r",
    "--print",
    "--prompt",
    "-p",
    "--input-format",
    "--output-format",
    "--remote-agent",
}


class AgyShellConfigError(RuntimeError):
    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.failure = TaskFailure(
            operation="agy_shell_sandbox_admission",
            kind="agy_shell_sandbox_conflict",
            prompt_may_have_been_sent=False,
        )


def agy_shell_config_issue(agent: AgentConfig) -> str | None:
    if not agent.agy_shell_sandbox:
        return None
    if agent.agy_mode != "accept-edits":
        return 'agy_shell_sandbox requires agy_mode = "accept-edits".'
    if agent.skip_permissions:
        return "agy_shell_sandbox requires skip_permissions = false."
    return None


def agy_shell_config_status(agent: AgentConfig) -> AgyShellSandboxStatus:
    if issue := agy_shell_config_issue(agent):
        return AgyShellSandboxStatus(state="configuration_conflict", detail=issue)
    if agent.agy_shell_sandbox or agent.agy_sandbox:
        return AgyShellSandboxStatus(
            state="requested",
            actual="unknown",
            requested_tool_permission=_TERMINAL_POLICY if agent.agy_shell_sandbox else None,
        )
    return AgyShellSandboxStatus(state="off")


def _distinct_settings(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("duplicate settings key")
        fields[key] = value
    return fields


def _json_settings(text: str) -> dict[str, Any]:
    reply = json.loads(text, object_pairs_hook=_distinct_settings)
    if not isinstance(reply, dict):
        raise ValueError("settings must be a JSON object")
    return reply


def _settings_file(path: Path) -> dict[str, Any]:
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("settings must be a regular file")
    with path.open(encoding="utf-8-sig") as stream:
        text = stream.read(_MAX_SETTINGS_CHARS + 1)
    if len(text) > _MAX_SETTINGS_CHARS:
        raise ValueError("settings exceed the supported size")
    return _json_settings(text)


def _check_session_settings(settings: dict[str, Any]) -> None:
    if "toolPermission" in settings and settings["toolPermission"] != _TERMINAL_POLICY:
        raise AgyShellConfigError('AGY --settings conflicts with toolPermission = "proceed-in-sandbox".')
    if "agentMode" in settings and settings["agentMode"] != "accept-edits":
        raise AgyShellConfigError('AGY --settings conflicts with agentMode = "accept-edits".')
    if "enableTerminalSandbox" in settings and settings["enableTerminalSandbox"] is not True:
        raise AgyShellConfigError("AGY --settings disables the requested terminal sandbox.")


def _shell_settings_arg(argument: str | None, cwd: Path) -> str:
    if argument is None:
        return json.dumps({"toolPermission": _TERMINAL_POLICY})
    inline = argument.lstrip().startswith("{")
    try:
        settings = _json_settings(argument) if inline else _settings_file(cwd / argument)
    except (OSError, ValueError, RecursionError):
        raise AgyShellConfigError("AGY --settings must be a readable JSON object with unique keys.") from None
    _check_session_settings(settings)
    if not inline:
        # Keep file-based settings on the original file channel. Its other keys
        # may contain credentials and should never be copied into argv or logs.
        if settings.get("toolPermission") != _TERMINAL_POLICY:
            raise AgyShellConfigError('Set toolPermission = "proceed-in-sandbox" in the supplied AGY --settings file.')
        return argument
    try:
        return json.dumps({**settings, "toolPermission": _TERMINAL_POLICY}, allow_nan=False)
    except (ValueError, RecursionError):
        raise AgyShellConfigError("AGY inline --settings must contain valid JSON values.") from None


def agy_shell_command(agent: AgentConfig, command: list[str], cwd: Path) -> list[str]:
    if issue := agy_shell_config_issue(agent):
        raise AgyShellConfigError(issue)
    # Inspect the selected executable's arguments. Unused fallback commands
    # should not prevent an otherwise compatible worker from running.
    settings_argument: str | None = None
    result = [command[0]]
    options = iter(command[1:])
    for arg in options:
        flag, equals, value = arg.partition("=")
        if flag == "--":
            raise AgyShellConfigError("AGY command arguments must allow Bridge to supply terminal options.")
        if flag in _BRIDGE_ROUTING_FLAGS:
            raise AgyShellConfigError(
                "AGY Shell sandbox requires Bridge to select the local project, conversation, and print transport."
            )
        if flag in {"--settings", "--mode"}:
            option = value if equals else next(options, "")
            if flag == "--mode":
                if option != "accept-edits":
                    raise AgyShellConfigError('AGY command --mode conflicts with agy_mode = "accept-edits".')
            else:
                if settings_argument is not None:
                    raise AgyShellConfigError("AGY Shell sandbox accepts a single --settings argument.")
                if not option or option.startswith("--"):
                    raise AgyShellConfigError("AGY --settings is missing its JSON object or file path.")
                settings_argument = option
        elif flag == "--sandbox":
            if equals and value.casefold() not in {"true", "t", "1"}:
                raise AgyShellConfigError("AGY command --sandbox conflicts with the requested terminal sandbox.")
        elif flag == "--dangerously-skip-permissions":
            if not equals or value.casefold() not in {"false", "f", "0"}:
                raise AgyShellConfigError("AGY Shell sandbox conflicts with --dangerously-skip-permissions.")
        else:
            result.append(arg)
    return [*result, "--settings", _shell_settings_arg(settings_argument, cwd)]


def check_agy_shell_approval_profile(env: Mapping[str, str], *, windows: bool) -> None:
    home_key = "userprofile" if windows else "HOME"
    homes = {value for key, value in env.items() if (key.casefold() if windows else key) == home_key and value}
    if len(homes) > 1:
        raise AgyShellConfigError("AGY worker environment has conflicting profile directories.")
    profile = Path(next(iter(homes))) if homes else Path.home()
    config = profile / ".gemini" / "antigravity-cli" / "settings.json"
    try:
        preferences = _settings_file(config)
    except FileNotFoundError:
        return
    except (OSError, ValueError, RecursionError):
        raise AgyShellConfigError("AGY profile settings could not be checked for stricter approval rules.") from None
    permission = preferences.get("toolPermission")
    if permission in ("request-review", "strict"):
        raise AgyShellConfigError(f"AGY Shell sandbox cannot override the CLI profile's {permission} approval policy.")


def agy_command_for_transcript(argv: list[str]) -> list[str]:
    sanitized: list[str] = []
    args = iter(argv[:6])
    for arg in args:
        if arg == "--settings":
            sanitized.append(arg)
            if next(args, None) is not None:
                sanitized.append("[redacted]")
        else:
            sanitized.append("--settings=[redacted]" if arg.startswith("--settings=") else arg)
    return sanitized
