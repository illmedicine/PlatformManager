"""People an administrator added to a role from the Users & roles page.

Kept in data/roles.json (git-ignored) next to the roster written in config/powerplatform.json, which this file never changes: the config stays the
owner's fixed baseline, and everything added here is a separate, attributable list (who added whom, when). The page can add people and can remove
User and Contracts additions, but it can never remove an administrator: that takes a change to the config file on the server.
"""
import json
import os
import threading
from datetime import datetime, timezone

from ppm_http import ApiError


def _low(s):
    return str(s or "").strip().lower()


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def windows_names(u):
    """The Windows names a directory person signs in with, from their on-premises Entra properties: the on-premises sign-in name and DOMAIN\\account."""
    upn, sam = _low((u or {}).get("onPremisesUserPrincipalName")), _low((u or {}).get("onPremisesSamAccountName"))
    dom = _low((u or {}).get("onPremisesDomainName")).split(".")[0]
    return [x for x in (upn, f"{dom}\\{sam}" if sam and dom else "") if x]


class Roster:
    def __init__(self, path, roles):
        self.path, self.roles = path, tuple(roles)
        self.lock = threading.Lock()
        self.members = {r: [] for r in self.roles}
        self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, TypeError, ValueError):
            return
        for r in self.roles:
            for e in (data.get("members") or {}).get(r) or []:
                if isinstance(e, dict) and e.get("upn"):
                    rec = {k: str(e.get(k) or "")[:200] for k in ("upn", "mail", "name", "addedBy", "addedAt")}
                    rec["also"] = [_low(x)[:200] for x in (e.get("also") or [])[:6] if x]
                    self.members[r].append(rec)

    def _save(self):
        if not self.path:
            return
        tmp = self.path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"version": 1, "members": self.members}, fh, indent=1)
            os.replace(tmp, self.path)
        except OSError as e:
            raise ApiError(500, f"The change could not be saved ({e.strerror or e}), so it was not made.") from None

    def entries(self, role):
        with self.lock:
            return [dict(e) for e in self.members.get(role, [])]

    def idents(self, role):
        """Every address a person added to `role` is known by (sign-in name and mail), lower case."""
        with self.lock:
            return {i for e in self.members.get(role, []) for i in (_low(e["upn"]), _low(e["mail"]), *e.get("also", [])) if i}

    def has(self, role, upn):
        key = _low(upn)
        return key in self.idents(role)

    def add(self, role, upn, mail, name, by, also=None):
        if role not in self.roles:
            raise ApiError(400, "Choose User, Contracts User or Admin.")
        with self.lock:
            self.members[role].append({"upn": _low(upn), "mail": _low(mail), "name": str(name or "")[:200], "addedBy": _low(by), "addedAt": _now(),
                                       "also": [_low(x)[:200] for x in (also or [])[:6] if x]})
            try:
                self._save()
            except ApiError:
                self.members[role].pop()
                raise

    def remove(self, role, upn):
        """The removed entry, or None when this role has no such person added here."""
        key = _low(upn)
        with self.lock:
            for i, e in enumerate(self.members.get(role, [])):
                if key in (_low(e["upn"]), _low(e["mail"]), *e.get("also", [])):
                    gone = self.members[role].pop(i)
                    try:
                        self._save()
                    except ApiError:
                        self.members[role].insert(i, gone)
                        raise
                    return gone
        return None
