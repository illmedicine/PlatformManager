"""Windows integrated sign-in for Platform Manager: the server side of NTLM through SSPI, with ctypes (Windows only, standard library only).

A domain-joined browser proves who the person is to this process without a password prompt and without any certificate. The handshake is two
HTTP round trips on one connection: the browser sends a type 1 message, the server answers with a type 2 challenge, the browser answers with
a type 3 message, and Windows then says which account that was. Nothing here decides what that account may do; ppm_auth maps it to a role.
"""
import base64
import ctypes
import sys
from ctypes import POINTER, byref, c_long, c_size_t, c_ulong, c_void_p, c_wchar_p

SECPKG_CRED_INBOUND = 1
SECBUFFER_TOKEN = 2
SECPKG_ATTR_NAMES = 1
ASC_REQ_ALLOCATE_MEMORY = 0x100
SECURITY_NATIVE_DREP = 0x10
SEC_E_OK = 0
SEC_I_CONTINUE_NEEDED = 0x90312
NAME_SAM_COMPATIBLE, NAME_DISPLAY, NAME_USER_PRINCIPAL = 2, 3, 8
MAX_TOKEN = 65536


class SspiError(Exception):
    pass


def available():
    return sys.platform == "win32"


if available():
    class _SecHandle(ctypes.Structure):
        _fields_ = [("dwLower", c_size_t), ("dwUpper", c_size_t)]

    class _SecBuffer(ctypes.Structure):
        _fields_ = [("cbBuffer", c_ulong), ("BufferType", c_ulong), ("pvBuffer", c_void_p)]

    class _SecBufferDesc(ctypes.Structure):
        _fields_ = [("ulVersion", c_ulong), ("cBuffers", c_ulong), ("pBuffers", POINTER(_SecBuffer))]

    class _TimeStamp(ctypes.Structure):
        _fields_ = [("LowPart", c_ulong), ("HighPart", c_long)]

    class _Names(ctypes.Structure):
        _fields_ = [("sUserName", c_void_p)]

    _secur32 = ctypes.WinDLL("secur32")
    for _fn in ("AcquireCredentialsHandleW", "AcceptSecurityContext", "QueryContextAttributesW", "DeleteSecurityContext", "FreeContextBuffer", "FreeCredentialsHandle"):
        getattr(_secur32, _fn).restype = c_long


def _check(status, what):
    status &= 0xFFFFFFFF
    if status not in (SEC_E_OK, SEC_I_CONTINUE_NEEDED):
        raise SspiError(f"{what} failed (0x{status:08X})")
    return status


class Credentials:
    """The server's inbound credentials for one security package; made once and shared by every connection."""

    def __init__(self, package="NTLM"):
        if not available():
            raise SspiError("Windows integrated sign-in only works on Windows.")
        self.handle, expiry = _SecHandle(), _TimeStamp()
        _check(_secur32.AcquireCredentialsHandleW(None, c_wchar_p(package), SECPKG_CRED_INBOUND, None, None, None, None, byref(self.handle), byref(expiry)),
               "AcquireCredentialsHandle")


class Handshake:
    """One person's sign-in on one connection."""

    def __init__(self, credentials):
        self.cred = credentials
        self.ctx = _SecHandle()
        self.started = False

    def step(self, token):
        """(token to send back or b"", True when the sign-in is complete). Raises SspiError when Windows refuses it."""
        data = ctypes.create_string_buffer(token, len(token))
        inp = _SecBuffer(len(token), SECBUFFER_TOKEN, ctypes.cast(data, c_void_p))
        out = _SecBuffer(0, SECBUFFER_TOKEN, None)
        inp_desc, out_desc = _SecBufferDesc(0, 1, ctypes.pointer(inp)), _SecBufferDesc(0, 1, ctypes.pointer(out))
        attrs, expiry = c_ulong(0), _TimeStamp()
        status = _check(_secur32.AcceptSecurityContext(byref(self.cred.handle), byref(self.ctx) if self.started else None, byref(inp_desc), ASC_REQ_ALLOCATE_MEMORY,
                                                       SECURITY_NATIVE_DREP, byref(self.ctx), byref(out_desc), byref(attrs), byref(expiry)), "AcceptSecurityContext")
        self.started = True
        reply = b""
        if out.pvBuffer:
            reply = ctypes.string_at(out.pvBuffer, out.cbBuffer)
            _secur32.FreeContextBuffer(c_void_p(out.pvBuffer))
        return reply, status == SEC_E_OK

    def identity(self):
        """DOMAIN\\user of the person who signed in."""
        names = _Names()
        _check(_secur32.QueryContextAttributesW(byref(self.ctx), SECPKG_ATTR_NAMES, byref(names)), "QueryContextAttributes")
        try:
            return ctypes.wstring_at(names.sUserName)
        finally:
            _secur32.FreeContextBuffer(c_void_p(names.sUserName))

    def close(self):
        if self.started:
            _secur32.DeleteSecurityContext(byref(self.ctx))
            self.started = False


def translate_name(sam_name, fmt, offered=NAME_SAM_COMPATIBLE):
    """DOMAIN\\user (or, with offered=NAME_USER_PRINCIPAL, a sign-in name) in another name format (NAME_USER_PRINCIPAL, NAME_DISPLAY, NAME_SAM_COMPATIBLE), asked of the domain controller; "" when it cannot be found."""
    if not available() or not sam_name:
        return ""
    translate = ctypes.WinDLL("secur32").TranslateNameW
    translate.restype = ctypes.c_ubyte  # BOOLEAN is one byte
    buf, size = ctypes.create_unicode_buffer(512), c_ulong(512)
    return buf.value if translate(c_wchar_p(sam_name), offered, fmt, buf, byref(size)) else ""


def b64(raw):
    return base64.b64encode(raw).decode()


def is_type1(token):
    return token[:8] == b"NTLMSSP\x00" and token[8:9] == b"\x01"


def describe_type3(token):
    """What an NTLM type 3 message says about the client, never the password: {domain, user, workstation, lm, nt, v2, anonymous, flags}. {} for anything else.
    `nt` is the length of the client's password proof: 0 means the client had no password to prove; more than 24 means NTLMv2."""
    try:
        if token[:8] != b"NTLMSSP\x00" or int.from_bytes(token[8:12], "little") != 3 or len(token) < 64:
            return {}
        flags = int.from_bytes(token[60:64], "little")
        enc = "utf-16-le" if flags & 1 else "latin-1"

        def span(at):
            return int.from_bytes(token[at:at + 2], "little"), int.from_bytes(token[at + 4:at + 8], "little")

        def text(at):
            n, off = span(at)
            return token[off:off + n].decode(enc, "replace")[:64] if off + n <= len(token) else ""
        nt = span(20)[0]
        return {"domain": text(28), "user": text(36), "workstation": text(44), "lm": span(12)[0], "nt": nt, "v2": nt > 24, "anonymous": bool(flags & 0x800), "flags": f"{flags:#010x}"}
    except (ValueError, IndexError):
        return {}


def typed_name(token):
    """DOMAIN\\user exactly as the browser sent it in an NTLM type 3 message ("" for anything else). Names only, never the password."""
    try:
        if token[:8] != b"NTLMSSP\x00" or int.from_bytes(token[8:12], "little") != 3 or len(token) < 64:
            return ""
        enc = "utf-16-le" if int.from_bytes(token[60:64], "little") & 1 else "latin-1"

        def field(at):
            n, off = int.from_bytes(token[at:at + 2], "little"), int.from_bytes(token[at + 4:at + 8], "little")
            return token[off:off + n].decode(enc, "replace")[:64] if off + n <= len(token) else ""

        domain, user = field(28), field(36)
        return f"{domain}\\{user}" if domain else user
    except (ValueError, IndexError):
        return ""
