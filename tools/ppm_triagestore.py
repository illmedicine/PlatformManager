"""Saved triages: every run is kept so a fix found once can be found again.

One JSON file per triage under <data>/triage (git-ignored, like the rest of data/). A record holds what was typed, who the person is, the ranked causes with their evidence,
and what the administrator added: a cause label, the ticket, the status and the notes about what fixed it. Records name a person and describe their sign-in problems,
so they stay on the server, are visible to administrators only, and can be deleted.
"""
import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone

from ppm_http import ApiError

STATUSES = ("open", "resolved", "routed")
MAX_RECORDS = 2000


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _s(v, n):
    return re.sub(r"[ \t]+", " ", str(v or "")).strip()[:n]


def top_cause(result):
    """(id, title) of the most likely cause that is not ruled out, or ("", "")."""
    for h in result.get("hypotheses", []):
        if h.get("verdict") in ("confirmed", "likely"):
            return h["id"], h["title"]
    return "", ""


def causes(result):
    return [h["id"] for h in result.get("hypotheses", []) if h.get("verdict") in ("confirmed", "likely")]


_COMMON = {"with", "that", "this", "from", "have", "they", "their", "when", "while", "after", "cannot", "cant", "does", "doesnt", "into", "your", "been", "were", "also", "then", "there", "what", "which", "issue", "problem"}


def _words(text):
    return {w for w in re.findall(r"[a-z0-9]{4,}", str(text or "").lower()) if w not in _COMMON}


class Store:
    def __init__(self, base=None):
        self.base, self.lock, self.mem = base, threading.RLock(), {}
        if base:
            os.makedirs(base, exist_ok=True)
            for n in os.listdir(base):
                if n.endswith(".json"):
                    try:
                        with open(os.path.join(base, n), encoding="utf-8") as f:
                            r = json.load(f)
                        self.mem[r["id"]] = r
                    except (OSError, ValueError, KeyError):
                        continue

    def _save(self, r):
        if not self.base:
            return
        path = os.path.join(self.base, r["id"] + ".json")
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(r, f, separators=(",", ":"))
        os.replace(path + ".tmp", path)

    @staticmethod
    def _summary(r):
        return {k: r.get(k) for k in ("id", "createdAt", "updatedAt", "createdBy", "status", "cause", "causeAuto", "causeTitle", "ticket", "note")} | {
            "person": r["person"], "text": r["text"][:220], "top": r.get("top", [])}

    def add(self, who, text, result):
        with self.lock:
            if len(self.mem) >= MAX_RECORDS:
                raise ApiError(400, "The saved triages are full. Delete some that are no longer needed.")
            cid, title = top_cause(result)
            p = result.get("person") or {}
            if not p.get("id"):
                p = {"name": ", ".join(result.get("targets") or [])[:80] or (_s(text, 60) if result.get("engine") == "vscode" else "No person named"), "type": "System"}
            r = {"id": uuid.uuid4().hex[:12], "createdAt": _now(), "updatedAt": _now(), "createdBy": who or "", "text": _s(text, 4000), "status": "open", "cause": "", "causeAuto": cid, "causeTitle": title,
                 "ticket": "", "note": "", "person": {k: p.get(k) or "" for k in ("id", "name", "upn", "type", "company")},
                 "top": [{"id": h["id"], "title": h["title"], "verdict": h["verdict"]} for h in result.get("hypotheses", []) if h["verdict"] != "ruled-out"][:3], "result": result}
            self.mem[r["id"]] = r
            self._save(r)
            return r

    def replace_result(self, rid, result):
        """The same triage run again (for example with an AI summary): the result is refreshed, what the administrator wrote stays."""
        with self.lock:
            r = self.mem.get(rid)
            if not r:
                raise ApiError(404, "That saved triage is not here.")
            cid, title = top_cause(result)
            r.update(result=result, updatedAt=_now(), causeAuto=cid, causeTitle=title, top=[{"id": h["id"], "title": h["title"], "verdict": h["verdict"]} for h in result.get("hypotheses", []) if h["verdict"] != "ruled-out"][:3])
            self._save(r)
            return r

    def get(self, rid):
        r = self.mem.get(rid)
        if not r:
            raise ApiError(404, "That saved triage is not here.")
        return r

    def set_agent(self, rid, agent):
        with self.lock:
            r = self.get(rid)
            r["result"]["agent"] = agent
            r["updatedAt"] = _now()
            self._save(r)

    def list(self):
        return [self._summary(r) for r in sorted(self.mem.values(), key=lambda r: r["createdAt"], reverse=True)]

    def update(self, rid, body):
        body = body if isinstance(body, dict) else {}
        with self.lock:
            r = self.get(rid)
            if "status" in body:
                if body["status"] not in STATUSES:
                    raise ApiError(400, "Status must be open, resolved or routed.")
                r["status"] = body["status"]
            for k, n in (("cause", 120), ("ticket", 40), ("note", 3000)):
                if k in body:
                    r[k] = _s(body[k], n) if k != "note" else str(body[k] or "").strip()[:n]
            r["updatedAt"] = _now()
            self._save(r)
            return r

    def delete(self, rid):
        with self.lock:
            r = self.get(rid)
            del self.mem[rid]
            if self.base:
                try:
                    os.remove(os.path.join(self.base, rid + ".json"))
                except OSError:
                    pass
            return {"ok": True, "id": r["id"]}

    def similar(self, result, exclude=None, limit=5, text=""):
        """Earlier triages that describe much the same problem, newest first, and the notes written on them. A shared person or a shared automatic cause alone does not count: every inquiry is a fresh search."""
        mine = set(causes(result))
        person = (result.get("person") or {}).get("id")
        words = _words(text)
        out = []
        for r in sorted(self.mem.values(), key=lambda r: r["createdAt"], reverse=True):
            if r["id"] == exclude:
                continue
            shared = sorted(mine & {t["id"] for t in r.get("top", [])})
            theirs = _words(r.get("text", ""))
            alike = len(words & theirs) >= 3 and len(words & theirs) >= 0.5 * min(len(words), len(theirs)) if words and theirs else False
            if alike:
                out.append({"id": r["id"], "createdAt": r["createdAt"], "person": r["person"].get("name"), "status": r["status"], "cause": r["cause"] or r["causeTitle"], "note": r["note"], "ticket": r["ticket"],
                            "shared": shared, "samePerson": bool(person and r["person"].get("id") == person), "alike": alike})
        return out[:limit]

    def library(self):
        """What has been found and what fixed it, grouped by cause: [{cause, count, people, notes[], tickets[]}]."""
        groups = {}
        for r in sorted(self.mem.values(), key=lambda r: r["createdAt"], reverse=True):
            label = r["cause"] or r["causeTitle"] or "No cause found"
            g = groups.setdefault(label.lower(), {"cause": label, "count": 0, "resolved": 0, "people": [], "notes": [], "tickets": [], "ids": []})
            g["count"] += 1
            g["resolved"] += r["status"] == "resolved"
            if r["person"].get("name") and r["person"]["name"] not in g["people"]:
                g["people"].append(r["person"]["name"])
            if r["note"] and r["note"] not in [n["text"] for n in g["notes"]]:
                g["notes"].append({"text": r["note"], "by": r["createdBy"], "id": r["id"], "status": r["status"]})
            if r["ticket"]:
                g["tickets"].append(r["ticket"])
            g["ids"].append(r["id"])
        return sorted(groups.values(), key=lambda g: -g["count"])
