"""Turn-local, metadata-only secondary activity for Codex exec and resume."""

from __future__ import annotations

import asyncio
import os
import re
import stat
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

from agent_bridge.codex_exec import CodexTurnState, _codex_thread_key

# exec emits each retry as a top-level error (not a worker activity type).
# Never inspect the parenthesized additional_details or echo them into progress.
_RECONNECT = re.compile(
    r"Reconnecting\.\.\. (?:([1-9][0-9]{0,5})/([1-9][0-9]{0,5})|waiting for network)(?: \([^\r\n]+\))?"
)
_POLL_SEC = 2.0
_MAX_ENTRIES = 2048


def attributable(state: CodexTurnState) -> bool:
    return state.in_turn and not (state.thread_conflict or state.frame_loss or state.multiple_turns)


def reconnecting(message: object) -> bool:
    if not isinstance(message, str) or len(message) > 4096:
        return False
    match = _RECONNECT.fullmatch(message)
    return bool(match and (match[1] is None or int(match[1]) <= int(match[2])))


def _plain(path: Path, *, directory: bool) -> os.stat_result:
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not expected(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or not info.st_ino
        or (not directory and info.st_nlink != 1)
    ):
        raise ValueError("indirect or ambiguous rollout path")
    return info


def _check_directories(path: Path) -> None:
    for parent in reversed(path.parents):
        _plain(parent, directory=True)
    _plain(path, directory=True)


class RolloutGrowth:
    """Sample one canonical file. Discovery, first size, touches and replacement are never progress."""

    def __init__(self, home: Path, thread_id: str) -> None:
        self.home = home
        self.thread_id = UUID(thread_id)
        self.path: Path | None = None
        self.previous: os.stat_result | None = None
        self.stopped = False

    def _locate(self) -> Path | None:
        # Native ThreadId::new is UUIDv7. Rollout dates use local wall time;
        # allow adjacent days for timezone changes and midnight. Legacy UUIDs
        # without a date only get a bounded recent-day lookup. No recursion.
        if (
            not self.home.name
            or not self.home.is_absolute()
            or ".." in self.home.parts
            or (os.name == "nt" and len(self.home.drive) != 2)
        ):
            raise ValueError("non-local Codex home")
        day = datetime.now().date()
        if self.thread_id.version == 7:
            day = datetime.fromtimestamp((self.thread_id.int >> 80) / 1000).date()
        found = None
        for offset in (0, -1, 1):
            date = (day + timedelta(days=offset)).isoformat()
            folder = self.home / "sessions" / date.replace("-", "/")
            try:
                _check_directories(folder)
            except FileNotFoundError:
                continue
            name = re.compile(
                rf"rollout-{date}T(?:[01][0-9]|2[0-3])-[0-5][0-9]-[0-5][0-9]-{self.thread_id}(_[a-f0-9-]+)?\.jsonl"
            )
            with os.scandir(folder) as entries:
                for index, entry in enumerate(entries):
                    if index >= _MAX_ENTRIES:
                        raise ValueError("rollout discovery limit")
                    if match := name.fullmatch(entry.name):
                        # A reverted thread has a separate rollout UUID. Exec
                        # doesn't echo it, so the thread UUID alone is unsafe.
                        if found is not None or match[1]:
                            raise ValueError("ambiguous rollout")
                        found = folder / entry.name
        return found

    def grew(self) -> bool:
        if self.stopped:
            return False
        try:
            if self.path is None:
                self.path = self._locate()
                if self.path is None:
                    return False
            _check_directories(self.path.parent)
            current = _plain(self.path, directory=False)
            previous, self.previous = self.previous, current
            if previous is None:
                return False
            if not os.path.samestat(previous, current) or current.st_size < previous.st_size:
                self.stopped = True
                return False
            if current.st_size == previous.st_size:
                return False
            # A revert can create another rollout after our first sample.
            # Pay for bounded rediscovery only when about to credit growth.
            if self._locate() != self.path:
                self.stopped = True
                return False
            return True
        except (OSError, ValueError, OverflowError):
            # Optional telemetry must never change the turn's outcome.
            self.stopped = True
            return False


@dataclass
class _Observation:
    users: int = 0
    ambiguous: bool = False


_observers: dict[tuple[Path, str], _Observation] = {}
_observer_lock = threading.Lock()


@contextmanager
def _ownership(home: Path, key: str) -> Iterator[_Observation]:
    """Concurrent resumes cannot attribute the same native writes to either task."""
    identity = home, key
    with _observer_lock:
        claim = _observers.setdefault(identity, _Observation())
        claim.users += 1
        claim.ambiguous |= claim.users > 1
    try:
        yield claim
    finally:
        with _observer_lock:
            claim.users -= 1
            if not claim.users:
                del _observers[identity]


async def watch_rollout(home: Path, state: CodexTurnState, mark: Callable[[], None], limit: int) -> None:
    """Never fake a pulse while the CLI is alive but wholly unobservable."""
    key = _codex_thread_key(state.thread_id)
    if not key:
        return
    growth = RolloutGrowth(home, key)
    poll = min(_POLL_SEC, max(0.2, limit / 4))
    with _ownership(home, key) as claim:
        while attributable(state):
            if claim.ambiguous:
                # Keep this turn registered until the adapter cancels us at EOF.
                await asyncio.Future[None]()
            try:
                grew = await asyncio.to_thread(growth.grew)
            except RuntimeError:
                # The executor may already be shutting down. Never hang settlement
                # or replace the CLI outcome because optional telemetry stopped.
                return
            # The terminal or conflicting frame may have arrived during stat().
            if growth.stopped or not attributable(state):
                return
            if grew and not claim.ambiguous:
                mark()
            await asyncio.sleep(poll)
