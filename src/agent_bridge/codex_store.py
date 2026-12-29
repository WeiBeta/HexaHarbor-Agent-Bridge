"""Per-configuration Store binding. No shell, directory discovery or fallback."""

from __future__ import annotations

import asyncio
import hashlib
import re
import stat
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path

from agent_bridge import codex_store_win32 as win32

_FAMILY = "OpenAI.Codex_2p2nqsd0c76g0"
_MAIN = re.compile(r"OpenAI\.Codex_[0-9]+(?:\.[0-9]+){3}_x64__2p2nqsd0c76g0")
_IMAGE = Path("app", "resources", "codex.exe")


def _registered_image() -> Path:
    heads = win32.registered_heads(_FAMILY)
    if len(heads) != 1:
        raise ValueError("expected exactly one registered Codex main package")
    name, properties = heads[0]
    # PACKAGE_FILTER_HEAD excludes resources and bundles. Reject development,
    # framework, optional and unknown package properties as well.
    if properties != 0 or not _MAIN.fullmatch(name):
        raise ValueError("expected the x64 Codex main package")
    root = win32.store_root(name)
    if (
        not root.is_absolute()
        or not re.fullmatch("[A-Za-z]:", root.drive)
        or root.parent.name != "WindowsApps"
        or root.name != name
        or ".." in root.parts
        or any(part.endswith((" ", ".")) or ":" in part for part in root.parts[1:])
    ):
        raise ValueError("unexpected Codex Store installation root")
    return root / _IMAGE


def _check_direct_path(path: Path) -> None:
    # Normal users cannot open the WindowsApps container for enumeration.
    # Check metadata of every component, including the protected ancestors;
    # the registered package itself and descendants also stay open for spawn.
    if sys.platform != "win32":
        raise ValueError("Codex Store requires Windows")
    for component in (*reversed(path.parents), path):
        info = component.lstat()
        expected = stat.S_ISREG if component == path else stat.S_ISDIR
        if not expected(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("indirect Codex Store path")
    if path.resolve(strict=True) != path:
        raise ValueError("Codex Store path escapes the registration")


@dataclass(frozen=True)
class _Image:
    path: Path
    identity: tuple[int, bytes]
    digest: bytes


@contextmanager
def _locked_image(expected: str | None = None) -> Iterator[tuple[Path, int, tuple[int, bytes]]]:
    with ExitStack() as stack:
        try:
            if sys.platform != "win32":
                raise ValueError("Codex Store requires Windows")
            path = _registered_image()
            if expected is not None and str(path) != expected:
                raise ValueError("registered image changed")
            _check_direct_path(path)
            handle, identity = stack.enter_context(win32.locked_image(path))
        except (OSError, ValueError, AttributeError) as exc:
            raise FileNotFoundError(f"Codex Store lookup failed: {exc}; reload Bridge") from exc
        yield path, handle, identity


def _verify(path: Path, handle: int) -> bytes:
    try:
        win32.verify_signature(path, handle)
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").digest()
        return digest
    except (OSError, ValueError, AttributeError) as exc:
        raise FileNotFoundError(f"Codex Store trust check failed: {exc}; reload Bridge") from exc


def _confirm_registration(path: Path) -> None:
    try:
        _check_direct_path(path)
        if str(_registered_image()) != str(path):
            raise ValueError("registration changed during verification")
    except (OSError, ValueError, AttributeError) as exc:
        raise FileNotFoundError(f"Codex Store registration check failed: {exc}; reload Bridge") from exc


@dataclass
class StoreCodex:
    """One cold selection and a capability cache private to this image."""

    image: _Image
    flags: frozenset[str] | None = None
    _invalid: bool = False

    @classmethod
    def bind(cls) -> StoreCodex:
        with _locked_image() as (path, handle, identity):
            digest = _verify(path, handle)
            _confirm_registration(path)
            return cls(_Image(path, identity, digest))

    @property
    def executable(self) -> str:
        return str(self.image.path)

    @contextmanager
    def pin(self, executable: str) -> Iterator[int]:
        with ExitStack() as stack:
            try:
                if self._invalid or executable != self.executable:
                    raise FileNotFoundError("Codex Store image changed; reload Bridge")
                _, handle, identity = stack.enter_context(_locked_image(executable))
                if identity != self.image.identity:
                    raise FileNotFoundError("Codex Store image changed; reload Bridge")
            except FileNotFoundError:
                self._invalid = True
                raise
            yield handle

    @contextmanager
    def guard(self, executable: str) -> Iterator[None]:
        with self.pin(executable) as handle:
            try:
                if _verify(self.image.path, handle) != self.image.digest:
                    raise FileNotFoundError("Codex Store image changed; reload Bridge")
            except FileNotFoundError:
                self._invalid = True
                raise
            self.check_registration()
            yield

    def check_registration(self) -> None:
        try:
            _confirm_registration(self.image.path)
            if self._invalid:
                raise FileNotFoundError("Codex Store image changed; reload Bridge")
        except FileNotFoundError:
            self._invalid = True
            raise

    def verify(self) -> None:
        with self.guard(self.executable):
            pass


@asynccontextmanager
async def launch_guard(binding: StoreCodex | None, executable: str) -> AsyncIterator[None]:
    """Keep the verified handles until spawn completes, not during the turn."""
    if binding is None:
        yield
        return
    # The worker takes its own handles for the same pinned file. Even on
    # cancellation it never uses a handle closed by the event loop.
    with binding.pin(executable):
        await asyncio.to_thread(binding.verify)
        # An update can register a *new* package while the old one is still
        # pinned on disk. Check again after the event-loop handoff.
        binding.check_registration()
        yield
