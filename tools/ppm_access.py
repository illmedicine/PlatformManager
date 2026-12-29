"""Who has opened Platform Manager: one row per client IP with its machine name (reverse DNS), first/last seen and counts.

Kept in memory and saved to data/access.json (git-ignored) so the list survives a restart. Only the address, the
resolved name and counters are stored: no request bodies, no query strings, no user agents.
"""
import ipaddress
import json
import os
import socket
import threading
import time
from datetime import datetime, timezone

RETRY_NAME_SECONDS = 600
SAVE_EVERY_SECONDS = 15
MAX_CLIENTS = 2000


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class AccessLog:
    def __init__(self, path=None, resolver=None):
        self.path = path
        self._resolve = resolver or self._reverse_dns
        self._lock = threading.Lock()
        self._clients = {}
        self._pending = set()
        self._tried = {}
        self._dirty = False
        self._saved = 0.0
        self._since = _now()
        self._load()

    @staticmethod
    def _reverse_dns(ip):
        try:
            if ipaddress.ip_address(ip).is_loopback:
                return socket.gethostname()
            return socket.gethostbyaddr(ip)[0]
        except (OSError, ValueError):
            return ""

    def _load(self):
        if not self.path or not os.path.isfile(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                saved = json.load(f)
            self._since = saved.get("since") or self._since
            self._clients = {c["ip"]: c for c in saved.get("clients", []) if c.get("ip")}
        except (OSError, ValueError, TypeError, KeyError):
            self._clients = {}

    def _save(self, force=False):
        if not self.path or not self._dirty:
            return
        if not force and time.monotonic() - self._saved < SAVE_EVERY_SECONDS:
            return
        tmp = self.path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"since": self._since, "clients": list(self._clients.values())}, f, separators=(",", ":"))
            os.replace(tmp, self.path)
            self._dirty = False
            self._saved = time.monotonic()
        except OSError:
            pass

    def record(self, ip, page_load=False):
        ip = (ip or "").split("%")[0]
        if not ip:
            return
        now = _now()
        with self._lock:
            c = self._clients.get(ip)
            if c is None:
                if len(self._clients) >= MAX_CLIENTS:
                    return
                c = self._clients[ip] = {"ip": ip, "host": "", "firstSeen": now, "lastSeen": now, "visits": 0, "requests": 0}
            c["lastSeen"] = now
            c["requests"] += 1
            if page_load:
                c["visits"] += 1
            self._dirty = True
            need_name = (not c["host"] and ip not in self._pending
                         and time.monotonic() - self._tried.get(ip, -RETRY_NAME_SECONDS) >= RETRY_NAME_SECONDS)
            if need_name:
                self._pending.add(ip)
            self._save()
        if need_name:
            threading.Thread(target=self._name, args=(ip,), daemon=True).start()

    def _name(self, ip):
        host = self._resolve(ip)
        with self._lock:
            self._pending.discard(ip)
            self._tried[ip] = time.monotonic()
            if host and ip in self._clients:
                self._clients[ip]["host"] = host
                self._dirty = True
                self._save(force=True)

    def seed(self, rows):
        """Fill the list with sample rows (demo mode). Never saved to disk."""
        with self._lock:
            self.path = None
            for r in rows:
                self._clients[r["ip"]] = dict(r)

    def snapshot(self):
        with self._lock:
            clients = sorted(self._clients.values(), key=lambda c: c["lastSeen"], reverse=True)
            return {"since": self._since, "clients": [dict(c, short=(c["host"].split(".")[0] if c["host"] else "")) for c in clients]}

    def flush(self):
        with self._lock:
            self._save(force=True)
