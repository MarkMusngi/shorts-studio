import sys

import pytest

from src import dpapi

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows only")

PLAIN = b'{"refresh_token": "made-up-value"}'


def test_round_trip():
    sealed = dpapi.protect(PLAIN)
    assert b"made-up-value" not in sealed
    assert dpapi.unprotect(sealed) == PLAIN


def test_altered_data_is_rejected():
    sealed = bytearray(dpapi.protect(PLAIN))
    sealed[-1] ^= 0xFF
    with pytest.raises(dpapi.DpapiError):
        dpapi.unprotect(bytes(sealed))


def test_data_that_was_never_encrypted_is_rejected():
    with pytest.raises(dpapi.DpapiError):
        dpapi.unprotect(PLAIN)
