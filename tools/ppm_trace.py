"""A diagnostic trace of the AI builders: every model call (what was sent, what came back, how long it took), every decision the browser builder makes and every screenshot a model was shown.

Off unless `trace.enabled` is true in the config. It is written to data/trace/ (git-ignored, never served), one JSON line per event in builder-<date>.jsonl, and removed after `trace.keepDays` (default 14).
It holds prompts, page text and answers, so it is for the administrator who fixes the builders; what a person types by hand into the window is never recorded.
"""
import json
import os
import threading
import time
from datetime import datetime, timezone

LIMIT = 40000  # characters kept of any one text, so one huge page cannot fill the disk
_lock = threading.Lock()
_state = {"on": False, "dir": None, "shots": True, "keep": 14, "pruned": 0.0}
_here = threading.local()


def configure(cfg, data_dir):
    t = (cfg or {}).get("trace") or {}
    try:
        keep = max(1, min(int(t.get("keepDays", 14)), 365))
    except (TypeError, ValueError):
        keep = 14
    _state.update(on=bool(t.get("enabled")) and bool(data_dir), dir=os.path.join(data_dir, "trace") if data_dir else None, shots=t.get("screenshots", True) is not False, keep=keep, pruned=0.0)


def enabled():
    return bool(_state["on"])


def bind(**ctx):
    """Names the session and person the current thread is working for, so every model call under it is tagged."""
    _here.ctx = {k: v for k, v in ctx.items() if v is not None}


def unbind():
    _here.ctx = {}


def _clip(v, depth=0):
    if isinstance(v, str):
        return v if len(v) <= LIMIT else v[:LIMIT] + f"...[{len(v) - LIMIT} more characters]"
    if isinstance(v, (bytes, bytearray)):
        return f"<{len(v)} bytes>"
    if depth > 6:
        return str(v)[:200]
    if isinstance(v, dict):
        return {str(k): _clip(x, depth + 1) for k, x in v.items()}
    if isinstance(v, (list, tuple, set)):
        return [_clip(x, depth + 1) for x in list(v)[:200]]
    if v is None or isinstance(v, (int, float, bool)):
        return v
    return str(v)[:500]


def log(event, **fields):
    if not _state["on"]:
        return
    now = datetime.now(timezone.utc)
    rec = {"time": now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z", "event": event, **getattr(_here, "ctx", {}), **_clip(fields)}
    try:
        with _lock:
            os.makedirs(_state["dir"], exist_ok=True)
            with open(os.path.join(_state["dir"], f"builder-{now:%Y%m%d}.jsonl"), "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            _prune()
    except OSError:
        pass  # a trace that cannot be written must never stop the builder


def shot(label, data):
    """Keeps a picture a model was shown and returns its file name (None when pictures are not kept)."""
    if not (_state["on"] and _state["shots"] and data):
        return None
    sid = str(getattr(_here, "ctx", {}).get("session", "none"))[:8]
    name = f"{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{sid}-{label}.jpg"
    try:
        with _lock:
            os.makedirs(os.path.join(_state["dir"], "shots"), exist_ok=True)
            with open(os.path.join(_state["dir"], "shots", name), "wb") as fh:
                fh.write(data)
    except OSError:
        return None
    return name


def _prune():
    if time.time() - _state["pruned"] < 3600:
        return
    _state["pruned"] = time.time()
    cutoff = time.time() - _state["keep"] * 86400
    for folder in (_state["dir"], os.path.join(_state["dir"], "shots")):
        try:
            for n in os.listdir(folder):
                p = os.path.join(folder, n)
                if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
                    os.remove(p)
        except OSError:
            continue
