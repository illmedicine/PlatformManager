"""Reference documents (slide decks) kept under data/docs/<id>/, which is git-ignored like the rest of data/.

Each document folder holds doc.json (title, slides, review notes), the slide images and the original file.
`scripts/Import-ReferenceDeck.ps1` creates one from a .pptx. Files are served by name from an allowlist only:
images are shown in the page, the original deck is always a download.
"""
import json
import os
import re

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
         ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation", ".pdf": "application/pdf"}
DOWNLOAD = {".pptx", ".pdf"}


def _root(data_dir):
    return os.path.realpath(os.path.join(data_dir, "docs"))


def _folder(data_dir, doc_id):
    if not ID_RE.match(str(doc_id or "")):
        return None
    full = os.path.realpath(os.path.join(_root(data_dir), doc_id))
    return full if full.startswith(_root(data_dir) + os.sep) and os.path.isdir(full) else None


def manifest(data_dir, doc_id):
    """doc.json of one document, or None. Slide images that are missing on disk are dropped."""
    folder = _folder(data_dir, doc_id)
    if not folder or not os.path.isfile(os.path.join(folder, "doc.json")):
        return None
    try:
        with open(os.path.join(folder, "doc.json"), encoding="utf-8-sig") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return None
    slides = [s for s in doc.get("slides") or [] if NAME_RE.match(str(s.get("image") or ""))
              and os.path.isfile(os.path.join(folder, s["image"]))]
    original = doc.get("file") if NAME_RE.match(str(doc.get("file") or "")) and os.path.isfile(os.path.join(folder, doc["file"])) else None
    return {**doc, "id": doc_id, "slides": slides, "file": original}


def listing(data_dir):
    root = _root(data_dir)
    if not os.path.isdir(root):
        return []
    out = []
    for name in sorted(os.listdir(root)):
        m = manifest(data_dir, name)
        if m:
            out.append({k: m.get(k) for k in ("id", "title", "author", "prepared", "topic", "file")} | {"slides": len(m["slides"])})
    return out


def read(data_dir, doc_id, name):
    """(bytes, content type, extra headers) of one allowed file, or None."""
    folder = _folder(data_dir, doc_id)
    ext = os.path.splitext(str(name))[1].lower()
    if not folder or not NAME_RE.match(str(name)) or ext not in TYPES:
        return None
    full = os.path.realpath(os.path.join(folder, name))
    if not full.startswith(folder + os.sep) or not os.path.isfile(full):
        return None
    with open(full, "rb") as f:
        body = f.read()
    extra = {"Cache-Control": "private, max-age=3600"}
    if ext in DOWNLOAD:
        extra["Content-Disposition"] = f'attachment; filename="{name}"'
    return body, TYPES[ext], extra


def topology(data_dir):
    """The interactive migration topology (diagram SVG, runs and figures) from data/docs/fabric-topology/topology.json, or None.

    Made by the topology generator from a read-only admin API scan; it carries tenant counts, so it lives under git-ignored data/.
    """
    p = os.path.join(_root(data_dir), "fabric-topology", "topology.json")
    try:
        with open(p, encoding="utf-8-sig") as f:
            t = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(t, dict) or not str(t.get("svg", "")).lstrip().startswith("<svg") or not isinstance(t.get("runs"), list):
        return None
    out = {k: t.get(k) for k in ("generatedAt", "scannedAt", "figures", "runs", "svg")}
    for k in ("svgSeparation", "svgSetup"):
        out[k] = t[k] if str(t.get(k, "")).lstrip().startswith("<svg") else None
    return out
