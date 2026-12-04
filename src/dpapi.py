"""Windows DPAPI: encrypts data so that only the current Windows user can read it."""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

# Not a secret. It stops another program's generic DPAPI call from opening the data.
_ENTROPY = b"AI-YouTube-Automation:v1"
_NO_PROMPT = 0x1  # CRYPTPROTECT_UI_FORBIDDEN


class DpapiError(OSError):
    """Windows could not encrypt or decrypt the data."""


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]


def _blob(data: bytes) -> tuple[_Blob, ctypes.Array]:
    # the buffer is returned too, so that it stays alive while Windows reads it
    buffer = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer


def _call(name: str, data: bytes) -> bytes:
    if sys.platform != "win32":
        raise DpapiError("Token encryption needs Windows (DPAPI).")
    function = getattr(ctypes.WinDLL("crypt32", use_last_error=True), name)
    pointer = ctypes.POINTER(_Blob)
    function.argtypes = [pointer, ctypes.c_void_p, pointer, ctypes.c_void_p,
                         ctypes.c_void_p, wintypes.DWORD, pointer]
    function.restype = wintypes.BOOL
    local_free = ctypes.WinDLL("kernel32", use_last_error=True).LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p

    source, _source_buffer = _blob(data)
    entropy, _entropy_buffer = _blob(_ENTROPY)
    result = _Blob()
    if not function(ctypes.byref(source), None, ctypes.byref(entropy), None, None,
                    _NO_PROMPT, ctypes.byref(result)):
        raise DpapiError(f"{name} failed with Windows error {ctypes.get_last_error()}")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        local_free(result.data)


def protect(data: bytes) -> bytes:
    return _call("CryptProtectData", data)


def unprotect(data: bytes) -> bytes:
    return _call("CryptUnprotectData", data)
