"""Reads the text in a picture of a document (a photographed page, a screenshot, a scan saved as an image) with the OCR built into Windows.

The picture is written to a private temporary file, read by scripts/Invoke-Ocr.ps1 under Windows PowerShell 5.1 (Windows.Media.Ocr, no AI model and no network) and deleted at once.
Nothing is kept here: the caller decides what to do with the text. Windows only; anywhere else the call says OCR is not available.
"""
import json
import logging
import os
import re
import subprocess
import tempfile

from ppm_http import ApiError

log = logging.getLogger("ppm.ocr")

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts", "Invoke-Ocr.ps1")
MAX_BYTES = 15 * 1024 * 1024
TIMEOUT = 90
# Formats the Windows picture decoder opens, by their first bytes. WebP is left out: it needs a codec that is not always installed.
MAGIC = ((b"\x89PNG\r\n\x1a\n", ".png"), (b"\xff\xd8\xff", ".jpg"), (b"GIF8", ".gif"), (b"BM", ".bmp"), (b"II*\x00", ".tif"), (b"MM\x00*", ".tif"))
EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tif", ".tiff"}


def powershell():
    root = os.environ.get("SystemRoot", r"C:\Windows")
    exe = os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    return exe if os.path.isfile(exe) else None


def available():
    return os.name == "nt" and powershell() is not None and os.path.isfile(SCRIPT)


def kind_of(blob):
    """The file extension a picture's first bytes say it has, or None when it is not a format this reads."""
    for magic, ext in MAGIC:
        if blob.startswith(magic):
            return ext
    return None


def reflow(text):
    """Join the lines the picture wrapped inside a sentence, and mend a word split with a hyphen at a line end ("one-" + "year" is "one-year"). Blank lines stay."""
    out = []
    for raw in str(text or "").replace("\r", "").split("\n"):
        line = raw.strip()
        if not line:
            if out and out[-1] != "":
                out.append("")
            continue
        if out and out[-1] != "":
            prev = out[-1]
            if prev.endswith("-") and line[:1].islower():
                out[-1] = prev + line
                continue
            if not re.search(r"[.:;!?\"”)]$", prev) and line[:1].islower():
                out[-1] = prev + " " + line
                continue
        out.append(line)
    return "\n".join(out).strip()


def read(blob):
    """{text, lines, language} for a picture. Raises ApiError with a message that is safe to show."""
    if not blob:
        raise ApiError(400, "That image is empty.")
    if len(blob) > MAX_BYTES:
        raise ApiError(413, f"That image is larger than {MAX_BYTES // (1024 * 1024)} MB.")
    ext = kind_of(blob)
    if not ext:
        raise ApiError(415, "That is not a PNG, JPEG, GIF, BMP or TIFF picture. Save it in one of those formats and try again.")
    if not available():
        raise ApiError(501, "Reading text from pictures needs Windows on the server, and it is not available here.")
    fd, path = tempfile.mkstemp(suffix=ext, prefix="ppm-ocr-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
        try:
            p = subprocess.run([powershell(), "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", SCRIPT, "-Path", path],
                               capture_output=True, timeout=TIMEOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise ApiError(504, "Reading the picture took too long. Try a smaller image.") from None
        except OSError as e:
            log.warning("OCR could not start: %s", e)
            raise ApiError(502, "Reading the picture could not be started on the server.") from None
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    try:
        out = json.loads(p.stdout.decode("utf-8-sig", "replace").strip().splitlines()[-1])
    except (ValueError, IndexError):
        log.warning("OCR gave no usable answer: %s", p.stderr.decode("utf-8", "replace")[:300])
        raise ApiError(502, "Windows did not return any text for that picture.") from None
    if not out.get("ok"):
        log.warning("OCR failed: %s", out.get("error"))
        raise ApiError(502, "Windows could not read that picture: " + str(out.get("error") or "unknown error")[:200])
    return {"text": reflow(out.get("text")), "lines": int(out.get("lines") or 0), "language": str(out.get("language") or "")}
