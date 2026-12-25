"""Turn-scoped workspace changes for get_result.

ACP workers such as DSH execute file tools themselves and often send no
tool_call updates. Protocol scraping alone then reports files_changed=[].
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from uuid import UUID

SKIP_DIR_NAMES = {
    "Library",
    "Temp",
    "Obj",
    "Logs",
    "UserSettings",
    "MemoryCaptures",
    ".git",
    ".sessions",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".tox",
    "dist",
    "build",
    "target",
    ".next",
    ".nuxt",
    ".turbo",
    ".cache",
    ".ruff_cache",
    ".gradle",
    ".idea",
    "coverage",
    ".parcel-cache",
    ".svelte-kit",
    ".terraform",
    # Bridge bookkeeping dir. A nested bridge home under the project churns
    # every turn; counting that as project changes misattributes Bridge-
    # internal writes to the worker (H-06). `.codex`/`.claude` inside a
    # project are NOT skipped: they hold legitimate project config (e.g.
    # .codex/config.toml) whose edits must be reported; each worker's own
    # state dirs live under its home, outside the workspace cwd.
    ".agent-bridge",
}

_PATH_KEYS = (
    "path",
    "file",
    "filePath",
    "file_path",
    "targetFile",
    "TargetFile",
    "AbsolutePath",
    "absolutePath",
)


def _drive_path(path: Path) -> Path:
    # Win32 extended drive paths and ordinary drive paths name the same root.
    if os.name == "nt" and len(path.drive) == 6 and path.drive.startswith("\\\\?\\"):
        return Path(str(path)[4:])
    return path


def _windows_volume_id(anchor: str) -> UUID:
    if sys.platform != "win32":
        raise OSError("Windows volume identity is unavailable on this host")

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    volume_name = kernel32.GetVolumeNameForVolumeMountPointW
    volume_name.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD)
    volume_name.restype = wintypes.BOOL
    buffer = ctypes.create_unicode_buffer(64)
    if not volume_name(anchor, buffer, len(buffer)):
        raise OSError(f"Windows volume query failed (error {ctypes.get_last_error()})")
    name = buffer.value
    if not name.startswith("\\\\?\\Volume{") or not name.endswith("}\\"):
        raise OSError("Windows returned an unrecognized volume name")
    return UUID(name[11:-2])


def _check_direct_directories(cwd: Path) -> None:
    # Walk top down so reparse directories (including volume mount points) are
    # rejected before looking up anything through them.
    for directory in reversed((cwd, *cwd.parents)):
        try:
            info = directory.lstat()
        except FileNotFoundError as exc:
            if directory == cwd:
                raise ValueError(f"cwd does not exist: {cwd}") from exc
            raise ValueError(f"managed workspace directory is missing: {directory}") from exc
        except OSError as exc:
            raise ValueError(f"managed workspace directory cannot be verified: {directory}: {exc}") from exc
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"managed workspace directory is not a direct directory: {directory}")


def resolve_dispatch_workspace(cwd: Path, root: Path | None) -> tuple[Path, bool]:
    """Return the canonical workspace and whether it belongs to the managed root."""
    if not cwd.is_absolute():
        raise ValueError("cwd must be an absolute path")
    if root is not None:
        direct = _drive_path(cwd)
        normalized = Path(os.path.normpath(direct))
        if direct.is_relative_to(root) or normalized.is_relative_to(root):
            if not direct.is_relative_to(root) or direct != normalized:
                raise ValueError(f"managed workspace cwd must be a direct path under {root}: {cwd}")
            _check_direct_directories(direct)
            resolved = cwd.resolve(strict=True)
            if _drive_path(resolved) != direct:
                raise ValueError(f"managed workspace cwd must be a direct path under {root}: {cwd}")
            return resolved, True

    if not cwd.exists():
        raise ValueError(f"cwd does not exist: {cwd}")
    if not cwd.is_dir():
        raise ValueError(f"cwd is not a directory: {cwd}")
    resolved = cwd.resolve()
    if root is not None and _drive_path(resolved).is_relative_to(root):
        raise ValueError(f"managed workspace cwd must be a direct path under {root}: {cwd}")
    return resolved, False


def validate_managed_volume(cwd: Path, expected_volume: UUID) -> None:
    anchor = _drive_path(cwd).anchor
    try:
        actual_volume = _windows_volume_id(anchor)
    except OSError as exc:
        raise ValueError(f"managed workspace volume cannot be verified at {anchor}: {exc}") from exc
    if actual_volume != expected_volume:
        raise ValueError(
            f"managed workspace volume mismatch at {anchor}: expected {expected_volume}, got {actual_volume}"
        )


def snapshot_workspace(cwd: str | Path) -> dict[str, tuple[int, int]]:
    """Map posix-relative paths to (mtime_ns, size). Skip SKIP_DIR_NAMES at
    any depth. Symlink files are not followed and are omitted.
    """
    root = Path(cwd)
    if not root.is_dir():
        return {}
    found: dict[str, tuple[int, int]] = {}
    stack = [str(root)]
    prefix_len = _root_prefix_len(str(root))
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            # Junctions/mounts pass is_dir(follow_symlinks=False)
                            # but point outside cwd; traversing them attributes
                            # foreign files as workspace writes (E2).
                            # DirEntry.is_junction needs Python 3.12; elsewhere
                            # compare realpath against the canonicalized parent:
                            # a junction resolves elsewhere while normal dirs,
                            # cloud (OneDrive) reparse dirs and POSIX mounts
                            # resolve to themselves and stay traversable.
                            if hasattr(entry, "is_junction"):
                                is_junction = entry.is_junction()
                            else:
                                expected = os.path.join(
                                    os.path.realpath(os.path.dirname(entry.path)),
                                    entry.name,
                                )
                                is_junction = os.path.realpath(entry.path) != expected
                            if entry.name not in SKIP_DIR_NAMES and not is_junction:
                                stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            rel = entry.path[prefix_len:].replace(os.sep, "/")
                            found[rel] = (st.st_mtime_ns, st.st_size)
                    except OSError:
                        continue
        except OSError:
            continue
    return found


def changed_since(cwd: str | Path, before: dict[str, tuple[int, int]]) -> list[str]:
    after = snapshot_workspace(cwd)
    changed = set()
    for rel, meta in after.items():
        if before.get(rel) != meta:
            changed.add(rel)
    for rel in before:
        if rel not in after:
            changed.add(rel)
    return sorted(changed)


def normalize_changed_paths(cwd: str | Path, paths: list[str]) -> list[str]:
    inside, _outside = classify_changed_paths(cwd, paths)
    return inside


def classify_changed_paths(
    cwd: str | Path, paths: list[str]
) -> tuple[list[str], list[str]]:
    """Split reported paths into (inside-cwd rel, outside-cwd abs).

    A path that resolves outside the workspace is reported as its resolved
    absolute form in the second list — never folded into an inside path the
    way ``../x`` used to collapse to ``x`` (E3).
    """
    root = Path(cwd).resolve()
    seen_in: set[str] = set()
    seen_out: set[str] = set()
    inside: list[str] = []
    outside: list[str] = []
    for raw in paths:
        if not raw or not isinstance(raw, str):
            continue
        rel, out = _classify_path(raw, root)
        if rel and not _ignored_rel(rel) and rel not in seen_in:
            seen_in.add(rel)
            inside.append(rel)
        elif out and out not in seen_out:
            seen_out.add(out)
            outside.append(out)
    return inside, outside


def merge_files_changed(
    cwd: str | Path,
    reported: list[str],
    before: dict[str, tuple[int, int]],
) -> tuple[list[str], list[str]]:
    """(inside-cwd rel paths, outside-cwd abs paths)."""
    inside, outside = classify_changed_paths(cwd, reported)
    disk = changed_since(cwd, before)
    merged = inside + [rel for rel in disk if rel not in set(inside)]
    return merged, outside



def _classify_path(raw: str, root: Path) -> tuple[str | None, str | None]:
    """(inside rel | None, outside absolute | None). Both None = unusable."""
    text = raw.strip()
    if text.startswith("file://"):
        text = text[7:]
        if text.startswith("/") and len(text) >= 3 and text[2] == ":":
            text = text[1:]
    path = Path(text)
    try:
        resolved = path.resolve() if path.is_absolute() else (root / path).resolve()
    except (OSError, ValueError, RuntimeError):
        resolved = None
    if resolved is not None:
        try:
            rel = resolved.relative_to(root).as_posix()
        except ValueError:
            return None, resolved.as_posix()
        if rel in {".", "..", ""}:
            return None, None
        return rel, None
    # Unresolvable: keep prior lenient behavior for relative strings, but a
    # leading ../ can never be proven inside — report it as outside instead
    # of folding it into the workspace (E3). Check the traversal BEFORE
    # lstrip, which would otherwise eat the leading ../ as well.
    if not path.is_absolute():
        posix = path.as_posix()
        if posix.startswith("../") or posix == "..":
            # files_outside_cwd is an absolute-path field: return the lexical
            # absolute form (root-joined, normalized, no symlink resolution).
            return None, Path(os.path.normpath(root / path)).as_posix()
        rel = posix.lstrip("./")
        if rel in {".", "..", ""}:
            return None, None
        return rel, None
    return None, path.as_posix()


def _root_prefix_len(root: str) -> int:
    return len(root.rstrip(os.sep)) + 1


def _ignored_rel(rel: str) -> bool:
    return any(part in SKIP_DIR_NAMES for part in rel.split("/")[:-1])


def collect_update_paths(obj: object, into: set[str]) -> None:
    if obj is None:
        return
    if hasattr(obj, "model_dump"):
        obj = obj.model_dump(mode="json", by_alias=True, exclude_none=True)
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in _PATH_KEYS and isinstance(value, str) and value.strip():
                into.add(value.strip())
            else:
                collect_update_paths(value, into)
    elif isinstance(obj, list):
        for item in obj:
            collect_update_paths(item, into)
