"""Narrow Windows SDK bindings for the opt-in Codex Store launcher."""

from __future__ import annotations

import ctypes as c
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from functools import cache
from pathlib import Path
from typing import Any
from uuid import UUID

_DWORD = c.c_uint32
_PTR = c.c_void_p
_TEXT = c.c_wchar_p
_SIZE = c.POINTER(_DWORD)


@cache
def _api(dll: str, name: str, result: Any, *args: Any) -> Any:
    if sys.platform != "win32":
        raise ValueError("Codex Store requires Windows")
    fn = getattr(c.WinDLL(dll, use_last_error=True, winmode=0x800), name)  # LOAD_LIBRARY_SEARCH_SYSTEM32
    fn.restype = result
    fn.argtypes = args
    return fn


def _check(result: int, expected: int = 0) -> None:
    if result != expected:
        raise OSError(f"unexpected package API status {result}")


def registered_heads(family: str) -> list[tuple[str, int]]:
    # Current-user registration, head packages only. Do not enumerate a
    # volume or infer registration from an orphaned installation directory.
    find = _api(
        "kernel32", "FindPackagesByPackageFamily", _DWORD, _TEXT, _DWORD, _SIZE, c.POINTER(_TEXT), _SIZE, _TEXT, _SIZE
    )
    count, length = _DWORD(), _DWORD()
    head = 0x10  # PACKAGE_FILTER_HEAD
    status = find(family, head, c.byref(count), None, c.byref(length), None, None)
    if status == 0 and count.value == 0:
        return []
    _check(status, 122)  # ERROR_INSUFFICIENT_BUFFER
    if not 0 < count.value <= 256 or not 0 < length.value <= 65536:
        raise ValueError("invalid Codex registration size")
    names = (_TEXT * count.value)()
    flags = (_DWORD * count.value)()
    buffer = c.create_unicode_buffer(length.value)
    _check(find(family, head, c.byref(count), names, c.byref(length), buffer, flags))
    return [(names[i] or "", flags[i]) for i in range(count.value)]


def store_root(full_name: str) -> Path:
    origin = _api("api-ms-win-appmodel-runtime-l1-1-1", "GetStagedPackageOrigin", _DWORD, _TEXT, _SIZE)
    source = _DWORD()
    _check(origin(full_name, c.byref(source)))
    if source.value != 3:  # PackageOrigin_Store
        raise ValueError("Codex package is not from Microsoft Store")
    path = _api("kernel32", "GetPackagePathByFullName", _DWORD, _TEXT, _SIZE, _TEXT)
    length = _DWORD()
    _check(path(full_name, c.byref(length), None), 122)
    if not 1 < length.value <= 32768:
        raise ValueError("invalid Codex package path size")
    buf = c.create_unicode_buffer(length.value)
    _check(path(full_name, c.byref(length), buf))
    return Path(buf.value)


class _FileId(c.Structure):
    _fields_ = [("volume", c.c_uint64), ("identifier", c.c_ubyte * 16)]


class _AttributeTag(c.Structure):
    _fields_ = [("attributes", _DWORD), ("tag", _DWORD)]


@contextmanager
def _direct_handle(path: Path, *, directory: bool, share: int = 1) -> Iterator[int]:
    if sys.platform != "win32":
        raise ValueError("Codex Store requires Windows")
    create = _api("kernel32", "CreateFileW", _PTR, _TEXT, _DWORD, _DWORD, _PTR, _DWORD, _DWORD, _PTR)
    close = _api("kernel32", "CloseHandle", c.c_int, _PTR)
    # FILE_READ_ATTRIBUTES for ancestors, GENERIC_READ for the image.
    # OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS.
    # The Store launch defaults to read sharing only. Metadata observation
    # permits concurrent writes while holding a short-lived path pin.
    handle = create(str(path), 0x80 if directory else 0x80000000, share, None, 3, 0x02200000, None)
    if handle == c.c_void_p(-1).value or not handle:
        raise c.WinError(c.get_last_error())
    try:
        query = _api("kernel32", "GetFileInformationByHandleEx", c.c_int, _PTR, c.c_int, _PTR, _DWORD)
        tag = _AttributeTag()
        if not query(handle, 9, c.byref(tag), c.sizeof(tag)):  # FileAttributeTagInfo
            raise c.WinError(c.get_last_error())
        if tag.attributes & 0x400 or bool(tag.attributes & 0x10) != directory:
            raise ValueError("Codex Store path contains a reparse point or wrong file type")
        yield handle
    finally:
        close(handle)


class _FileStandard(c.Structure):
    _fields_ = [
        ("allocation_size", c.c_int64),
        ("end_of_file", c.c_int64),
        ("links", _DWORD),
        ("delete_pending", c.c_ubyte),
        ("directory", c.c_ubyte),
    ]


def read_direct_file(path: Path, limit: int) -> bytes:
    """Read a bounded regular file below already pinned direct parents."""
    if sys.platform != "win32":
        raise ValueError("direct Win32 read requires Windows")
    with _direct_handle(path, directory=False, share=3) as handle:
        query = _api("kernel32", "GetFileInformationByHandleEx", c.c_int, _PTR, c.c_int, _PTR, _DWORD)
        info = _FileStandard()
        if not query(handle, 1, c.byref(info), c.sizeof(info)):  # FileStandardInfo
            raise c.WinError(c.get_last_error())
        if info.links != 1 or info.delete_pending or info.directory or info.end_of_file > limit:
            raise OSError("unsafe or oversized observation input")
        read = _api("kernel32", "ReadFile", c.c_int, _PTR, _PTR, _DWORD, _SIZE, _PTR)
        buf = c.create_string_buffer(limit + 1)
        actual = _DWORD()
        if not read(handle, buf, len(buf), c.byref(actual), None):
            raise c.WinError(c.get_last_error())
        if actual.value > limit or actual.value != info.end_of_file:
            raise OSError("observation input changed during read")
        return bytes(buf.raw[: actual.value])


@contextmanager
def locked_image(path: Path) -> Iterator[tuple[int, tuple[int, bytes]]]:
    """Hold the registered package and its descendants only through CreateProcess."""
    if sys.platform != "win32":
        raise ValueError("Codex Store requires Windows")
    if _api("kernel32", "GetDriveTypeW", _DWORD, _TEXT)(path.anchor) != 3:  # DRIVE_FIXED
        raise ValueError("Codex Store requires a local installation")
    with ExitStack() as stack:
        for parent in reversed(path.parents[:3]):
            stack.enter_context(_direct_handle(parent, directory=True))
        handle = stack.enter_context(_direct_handle(path, directory=False))
        final = _api("kernel32", "GetFinalPathNameByHandleW", _DWORD, _PTR, _TEXT, _DWORD, _DWORD)
        buf = c.create_unicode_buffer(32768)
        count = final(handle, buf, len(buf), 0)
        if not 0 < count < len(buf) or buf.value != "\\\\?\\" + str(path):
            raise ValueError("Codex Store image is not a direct package path")
        query = _api("kernel32", "GetFileInformationByHandleEx", c.c_int, _PTR, c.c_int, _PTR, _DWORD)
        identity = _FileId()
        if not query(handle, 18, c.byref(identity), c.sizeof(identity)):  # FileIdInfo
            raise c.WinError(c.get_last_error())
        if not identity.volume or not any(identity.identifier):
            raise ValueError("Codex Store image identity unavailable")
        yield handle, (identity.volume, bytes(identity.identifier))


class _FileInfo(c.Structure):
    _fields_ = [
        ("size", _DWORD),
        ("path", c.c_wchar_p),
        ("file", _PTR),
        ("subject", _PTR),
    ]


class _TrustData(c.Structure):
    _fields_ = [
        ("size", _DWORD),
        ("policy", _PTR),
        ("client", _PTR),
        ("ui", _DWORD),
        ("revocation", _DWORD),
        ("choice", _DWORD),
        ("info", c.POINTER(_FileInfo)),
        ("action", _DWORD),
        ("state", _PTR),
        ("url", c.c_wchar_p),
        ("flags", _DWORD),
        ("context", _DWORD),
        ("settings", _PTR),
    ]


class _ProviderCert(c.Structure):
    # Only the stable prefix of CRYPT_PROVIDER_CERT, borrowed from the trust state.
    _fields_ = [("size", _DWORD), ("cert", _PTR)]


def _verified_publisher(state: int) -> None:
    provider = _api("wintrust", "WTHelperProvDataFromStateData", _PTR, _PTR)
    signer = _api("wintrust", "WTHelperGetProvSignerFromChain", _PTR, _PTR, _DWORD, c.c_int, _DWORD)
    certificate = _api("wintrust", "WTHelperGetProvCertFromChain", c.POINTER(_ProviderCert), _PTR, _DWORD)
    data = provider(state)
    primary = signer(data, 0, False, 0) if data else None
    leaf = certificate(primary, 0) if primary else None
    if not leaf or leaf.contents.size < c.sizeof(_ProviderCert) or not leaf.contents.cert:
        raise ValueError("Codex verified signer is unavailable")

    # CERT_NAME_ATTR_TYPE: read attributes from the *verified* leaf, not
    # an arbitrary certificate in the PKCS#7 container or a display alias.
    name = _api("crypt32", "CertGetNameStringW", _DWORD, _PTR, _DWORD, _DWORD, c.c_char_p, _TEXT, _DWORD)
    for oid, expected in ((b"2.5.4.3", "OpenAI OpCo, LLC"), (b"2.5.4.10", "OpenAI OpCo, LLC"), (b"2.5.4.6", "US")):
        value = c.create_unicode_buffer(256)
        length = name(leaf.contents.cert, 3, 0, oid, value, len(value))
        if length != len(expected) + 1 or value.value != expected:
            raise ValueError("Codex executable publisher mismatch")


def verify_signature(path: Path, handle: int) -> None:
    verify = _api("wintrust", "WinVerifyTrust", c.c_long, _PTR, _PTR, c.POINTER(_TrustData))
    action = c.create_string_buffer(UUID("00aac56b-cd44-11d0-8cc2-00c04fc295ee").bytes_le)
    info = _FileInfo(c.sizeof(_FileInfo), str(path), handle, None)
    # WTD_UI_NONE, WTD_CHOICE_FILE, WTD_STATEACTION_VERIFY. Cache-only
    # retrieval applies to both issuer and revocation URL lookups.
    data = _TrustData(size=c.sizeof(_TrustData), ui=2, choice=1, info=c.pointer(info), action=1, flags=0x1000 | 0x2000)
    try:
        status = verify(-1, action, c.byref(data))
        if status != 0 or not data.state:
            raise ValueError(f"Codex offline Authenticode verification failed (0x{status & 0xFFFFFFFF:08x})")
        _verified_publisher(data.state)
    finally:
        data.action = 2  # WTD_STATEACTION_CLOSE, even on failed verification
        verify(-1, action, c.byref(data))
