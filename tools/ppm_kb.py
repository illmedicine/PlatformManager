"""The triage knowledge base: what earlier triages found and how, kept as plain markdown (data/triage-kb.md, git-ignored, readable in VS Code).

Entries are hints. A new inquiry is always a fresh search; an entry only tells the investigator where to look first, and it is re-checked against live reads.
Nothing personal belongs here: `clean` refuses an entry that mentions a person alias or an address.
"""
import os
import re
import threading
from datetime import datetime, timezone

HEAD = "# Triage knowledge base\n\nFindings from triage. Hints only: every new inquiry is a fresh search, and anything used from here is re-checked live first.\nNo people's names, addresses or ids belong here.\n"
PERSONAL = re.compile(r"person-\d+|[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", re.I)
_WORD = re.compile(r"[a-z0-9]{4,}")


def _line(v, n):
    return re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f]", " ", str(v or ""))).strip()[:n]


def clean(learn, confidence="high", today=None):
    """A model's proposed entry as {topic, found[], how, unreadable, confidence, date}, or None when it is empty or would carry a person."""
    if not isinstance(learn, dict):
        return None
    found = learn.get("found")
    found = [_line(x, 400) for x in (found if isinstance(found, list) else [found])[:5] if _line(x, 400)]
    topic = _line(learn.get("topic"), 120)
    if len(topic) < 4 or not found:
        return None
    e = {"topic": topic, "found": found, "how": _line(learn.get("how"), 300), "unreadable": _line(learn.get("unreadable"), 300), "confidence": confidence,
         "date": today or datetime.now(timezone.utc).strftime("%Y-%m-%d")}
    return None if PERSONAL.search(" ".join([topic, e["how"], e["unreadable"], *found])) else e


def render(e):
    out = [f"## {e['topic']}", f"- Found {e['date']}, confidence {e['confidence']}." + (f" Checked by: {e['how']}" if e["how"] else "")]
    out += [f"- {x}" for x in e["found"]]
    if e["unreadable"]:
        out.append(f"- Not readable with the app's token: {e['unreadable']}")
    return "\n".join(out) + "\n"


class Kb:
    def __init__(self, path=None):
        self.path, self.lock, self._mem = path, threading.RLock(), HEAD

    def _read(self):
        if not self.path:
            return self._mem
        try:
            with open(self.path, encoding="utf-8") as f:
                return f.read()
        except OSError:
            return HEAD

    def _write(self, text):
        if not self.path:
            self._mem = text
            return
        with open(self.path + ".tmp", "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(self.path + ".tmp", self.path)

    def entries(self):
        """[{topic, body}] in file order."""
        parts = re.split(r"(?m)^## +", self._read())
        return [{"topic": p.split("\n", 1)[0].strip(), "body": p.split("\n", 1)[1].strip() if "\n" in p else ""} for p in parts[1:]]

    def search(self, query, limit=3):
        """The entries that share the most words with the query, best first."""
        want = set(_WORD.findall(str(query or "").lower()))
        scored = []
        for e in self.entries():
            have = set(_WORD.findall((e["topic"] + " " + e["body"]).lower()))
            n = len(want & have)
            if n:
                scored.append((n, e))
        return [e for _, e in sorted(scored, key=lambda x: -x[0])[:limit]]

    def add(self, entry):
        """Write the entry, replacing the one with the same topic. Returns the topic."""
        with self.lock:
            text = self._read()
            parts = re.split(r"(?m)^(?=## )", text)
            head, rest = parts[0].rstrip("\n") + "\n", parts[1:]
            rest = [p for p in rest if p[3:].split("\n", 1)[0].strip().lower() != entry["topic"].lower()]
            self._write(head + "\n" + "\n".join([p.rstrip("\n") + "\n" for p in rest] + [render(entry)]))
            return entry["topic"]

    def remove(self, topic):
        with self.lock:
            parts = re.split(r"(?m)^(?=## )", self._read())
            keep = [p for p in parts[1:] if p[3:].split("\n", 1)[0].strip().lower() != str(topic).strip().lower()]
            self._write(parts[0].rstrip("\n") + "\n\n" + "\n".join(p.rstrip("\n") + "\n" for p in keep))
            return len(keep) != len(parts) - 1
