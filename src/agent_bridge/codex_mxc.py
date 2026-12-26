"""Local Windows validation fixture. Never choose policy from a dispatch payload."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path
from uuid import UUID

from agent_bridge.codex_exec import codex_command_problem, exec_supports
from agent_bridge.config import AgentConfig
from agent_bridge.workspace import _check_direct_directories, resolve_dispatch_workspace, validate_managed_volume

# This ticket has one synthetic linked tree, independent of every production tree.
# Neither the work root nor the executable identity is supplied by a tool caller.
ROOT = Path.home() / "Documents/Codex-Scratch/HH-MXC-1227/S1"
WORK_ROOT = Path("E:/Bridge/Work/HexaHarbor/HH-MXC-1227-S1")
VOLUME = UUID("aab9779b-6a6f-4a2a-b829-64e45e51e91b")
CLI_SHA256 = "354298e06c4272b6e5413bfd0554bc8f35e7862bc0dabe432909948964751beb"


def _plain_file(path: Path) -> None:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("MXC trial requires direct, single-link files")


def validate_admission(home: Path, cwd: Path, agent: AgentConfig) -> None:
    if home == ROOT / "bridge-home" and not agent.codex_mxc_trial:
        raise ValueError("dedicated MXC trial home refuses normal dispatch")
    if agent.codex_mxc_trial:
        if agent.protocol != "codex":
            raise ValueError("MXC trial is reserved for Codex")
        validate_trial(home, cwd, agent)


def validate_trial(home: Path, cwd: Path, agent: AgentConfig) -> None:
    """Recheck the physical boundary at both admission and launch."""
    slot = WORK_ROOT / "acceptance"
    if sys.platform != "win32" or home != ROOT / "bridge-home" or cwd != slot or agent.name != "codex":
        raise ValueError("MXC trial requires the dedicated Windows Bridge home and synthetic slot")
    _check_direct_directories(home)
    _check_direct_directories(ROOT / "cli")
    if home.resolve(strict=True) != home or (ROOT / "cli").resolve(strict=True) != ROOT / "cli":
        raise ValueError("MXC trial home must be canonical")
    resolved, managed = resolve_dispatch_workspace(cwd, WORK_ROOT)
    if not managed or resolved != slot:
        raise ValueError("MXC trial slot changed")
    validate_managed_volume(resolved, VOLUME)
    # Pin inode identity separately from Git's textual backreferences. A
    # relocated copy of an otherwise byte-identical slot must be refused.
    binding = home / "slot.json"
    _plain_file(binding)
    if json.loads(binding.read_bytes()) != {
        "slot": str(slot.stat().st_ino),
        "home": str(home.stat().st_ino),
    }:
        raise ValueError("MXC trial directory identity changed")
    linked = ROOT / "fixture/.git/worktrees/acceptance"
    _check_direct_directories(linked)
    _check_direct_directories(ROOT / "fixture/.git/refs/heads")
    for path, expected in (
        (ROOT / "fixture/.git/refs/heads/private-s1", "4211ce4ad76dd686c6bccd0a02ca5a555f1f9a74"),
        (slot / ".git", f"gitdir: {linked.as_posix()}"),
        (linked / "gitdir", (slot / ".git").as_posix()),
        (linked / "commondir", "../.."),
        (linked / "HEAD", "ref: refs/heads/private-s1"),
    ):
        _plain_file(path)
        if path.read_bytes() != (expected + "\n").encode():
            raise ValueError("MXC trial linked checkout changed")
    # Reject workspace aliases and leftover control data before preparing temp.
    for current, dirs, files in os.walk(slot, onerror=_abort_walk):
        for name in (*dirs, *files):
            path = Path(current) / name
            _check_entry(path)


def _abort_walk(exc: OSError) -> None:
    raise exc


def _check_entry(path: Path) -> None:
    if path.name.lower() in {".codex", ".agents", ".agent-bridge"}:
        raise ValueError("unexpected MXC trial control directory")
    info = path.lstat()
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("MXC trial does not accept reparse points")
    if not stat.S_ISDIR(info.st_mode):
        _plain_file(path)


def pinned_command(agent: AgentConfig) -> list[str]:
    if len(agent.command) != 1 or agent.fallback_commands:
        raise ValueError("MXC trial requires one pinned executable")
    exe = Path(agent.command[0])
    if not exe.is_absolute() or exe.name.lower() != "codex.exe":
        raise ValueError("MXC trial requires absolute codex.exe")
    with exe.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != CLI_SHA256:
            raise ValueError("MXC trial CLI fingerprint mismatch")
    command = [str(exe)]
    if codex_command_problem(command) or not all(
        exec_supports(command, flag) for flag in ("--sandbox", "--no-subagents")
    ):
        raise ValueError("MXC trial requires a compatible pinned CLI")
    return command


def prepare_environment(env: dict[str, str], task_id: str) -> Path:
    """Reserve exactly one new leaf. Never share or reclaim a previous ticket's temp."""
    if not re.fullmatch("task_[0-9a-f]{10}", task_id):
        raise ValueError("invalid MXC trial task identity")
    slot = WORK_ROOT / "acceptance"
    _check_direct_directories(slot)
    validate_managed_volume(slot, VOLUME)
    private = slot / f".hh-temp-{task_id}"
    private.mkdir(exist_ok=False)
    _check_direct_directories(private)
    if private.resolve(strict=True) != private or any(private.iterdir()):
        raise ValueError("MXC trial temp is not a fresh direct directory")
    for name in list(env):
        if name.upper() in {"TEMP", "TMP", "TMPDIR", "CODEX_HOME"}:
            del env[name]
    env.update(TEMP=str(private), TMP=str(private), TMPDIR=str(private), CODEX_HOME=str(ROOT / "cli"))
    return private


def require_private_temp() -> None:
    # The only approved binary currently resets TEMP/TMP and GetTempPathW
    # for both the initial MXC process and its child. Host-side variables
    # cannot certify isolation. No user/config override or fallback.
    raise ValueError("MXC workspace-write refused before launch: inner private TEMP not established")
