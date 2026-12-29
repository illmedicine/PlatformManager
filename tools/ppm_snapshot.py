"""The last sync, kept on disk so a restart or a new build shows data at once instead of waiting for a full sync.

Tenant data (names, sign-in addresses, group and audit traces) is never written in the clear: the snapshot is compressed and
encrypted with Windows DPAPI for the account running the service, so the file cannot be read by another user or on another
machine. Where DPAPI is not available nothing is saved. A snapshot that cannot be decrypted or read is ignored, never an error.
"""
import ctypes
import json
import logging
import os
import zlib
from datetime import datetime, timezone

log = logging.getLogger("ppm.snapshot")

MAGIC = b"PPMSNAP1"
FILE = "snapshot.dat"
CRYPTPROTECT_UI_FORBIDDEN = 1


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(fn_name, data):
    buf = ctypes.create_string_buffer(data, len(data))
    src = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = _Blob()
    fn = getattr(ctypes.windll.crypt32, fn_name)
    if not fn(ctypes.byref(src), None, None, None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out)):
        raise OSError(f"{fn_name} failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def protect(data):
    if os.name != "nt":
        raise OSError("DPAPI is only available on Windows")
    return _dpapi("CryptProtectData", data)


def unprotect(data):
    if os.name != "nt":
        raise OSError("DPAPI is only available on Windows")
    return _dpapi("CryptUnprotectData", data)


def path(data_dir):
    return os.path.join(data_dir, FILE)


def save(data_dir, payload, protect_fn=None):
    """Write the payload atomically. Returns the saved-at timestamp, or None when it could not be saved."""
    protect_fn = protect_fn or protect
    try:
        saved = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        raw = json.dumps({**payload, "savedAt": saved}, default=lambda o: sorted(o) if isinstance(o, (set, frozenset)) else str(o), separators=(",", ":"))
        blob = MAGIC + protect_fn(zlib.compress(raw.encode("utf-8"), 3))
        os.makedirs(data_dir, exist_ok=True)
        target = path(data_dir)
        tmp = target + ".tmp"
        with open(tmp, "wb") as f:
            f.write(blob)
        os.replace(tmp, target)
        return saved
    except Exception as e:  # saving must never break a sync
        log.warning("snapshot not saved: %s", e)
        return None


def load(data_dir, unprotect_fn=None):
    """The saved snapshot as a dict, or None when there is none or it cannot be read."""
    unprotect_fn = unprotect_fn or unprotect
    try:
        with open(path(data_dir), "rb") as f:
            blob = f.read()
        if not blob.startswith(MAGIC):
            return None
        return json.loads(zlib.decompress(unprotect_fn(blob[len(MAGIC):])).decode("utf-8"))
    except FileNotFoundError:
        return None
    except Exception as e:
        log.warning("snapshot ignored: %s", e)
        return None
