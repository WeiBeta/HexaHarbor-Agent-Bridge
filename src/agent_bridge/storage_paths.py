"""Direct local paths and bounded reads for storage observation."""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from agent_bridge import codex_store_win32


def is_indirect(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def is_local_absolute(path: Path) -> bool:
    return (
        path.is_absolute()
        and ".." not in path.parts
        and (sys.platform != "win32" or (len(path.drive) == 2 and all(":" not in part for part in path.parts[1:])))
    )


@contextmanager
def direct_directory(path: Path) -> Iterator[tuple[Path | int, os.stat_result]]:
    """Hold direct ancestors only during a scan or bounded read."""
    if not is_local_absolute(path):
        raise OSError("observation requires a direct local absolute path")
    with ExitStack() as stack:
        parents = (*reversed(path.parents), path)
        if sys.platform == "win32":
            for directory in parents:
                stack.enter_context(codex_store_win32._direct_handle(directory, directory=True, share=3))
            yield path, path.lstat()
        else:
            fd: int | None = None
            for directory in parents:
                fd = os.open(
                    directory.name if fd is not None else directory,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=fd,
                )
                stack.callback(os.close, fd)
            assert fd is not None
            yield fd, os.fstat(fd)


def read_direct_bytes(path: Path, limit: int) -> bytes:
    with direct_directory(path.parent) as (parent, _):
        if sys.platform == "win32":
            return codex_store_win32.read_direct_file(path, limit)
        assert isinstance(parent, int)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > limit:
                raise OSError("unsafe or oversized observation input")
            raw = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
            if len(raw) != before.st_size or after.st_mtime_ns != before.st_mtime_ns:
                raise OSError("observation input changed during read")
            return raw
