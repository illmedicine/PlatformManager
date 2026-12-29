"""Find people: who reports to someone, who holds a licence, who has not signed in, from the Entra directory the licensing sync read.

The question can be typed in plain English ("everyone who reports to Bhanu and has a Copilot licence"): `parse_question` turns it into the same
filters the page offers as fields, and says how it read them, so a wrong guess is visible and fixable. Pure functions over the `_directory` dataset
(id -> {name, upn, enabled, dept, title, guest, skus, mgr, mgrName, last}): nothing here calls Microsoft or an AI model.

A person's manager is read with the directory (Graph `manager`, User.Read.All). Until a sync has read it the filter on managers says so instead of
answering "nobody".
"""
import re
from datetime import datetime, timedelta, timezone

MAX_ROWS = 5000
MAX_MANAGERS = 8

# What people say -> the licence part numbers it means. A phrase not listed here is matched against the part numbers themselves.
LICENCE_WORDS = {
    "copilot": r"COPILOT", "microsoft 365 copilot": r"COPILOT", "m365 copilot": r"COPILOT",
    "e7": r"SPE_E7|M365_E7", "e5": r"SPE_E5|ENTERPRISEPREMIUM|M365_E5", "e3": r"SPE_E3|ENTERPRISEPACK|M365_E3", "e1": r"STANDARDPACK|SPE_E1", "f3": r"SPE_F1|DESKLESSPACK|M365_F",
    "business premium": r"^SPB$|BUSINESS_PREMIUM", "power bi pro": r"POWER_BI_PRO", "power bi premium": r"PBI_PREMIUM|POWER_BI_PREMIUM", "power bi": r"POWER_?BI|PBI|FABRIC", "fabric": r"FABRIC",
    "power apps": r"POWERAPPS", "power automate": r"FLOW|POWER_AUTOMATE", "power platform": r"POWERAPPS|FLOW|POWER_AUTOMATE|POWER_?VIRTUAL|DATAVERSE",
    "dynamics": r"DYN365|DYNAMICS", "visio": r"VISIO", "project": r"PROJECT", "teams": r"TEAMS|MCOEV", "teams premium": r"TEAMS_PREMIUM", "exchange": r"EXCHANGE", "entra": r"AAD_PREMIUM|ENTRA",
    "ems": r"^EMS", "defender": r"DEFENDER|ATP", "purview": r"INFORMATION_PROTECTION|COMPLIANCE|PURVIEW|M365_E5_COMPLIANCE",
}
_ORDER = sorted(LICENCE_WORDS, key=lambda k: -len(k))
STOP = r"(?=\s+(?:that|who|which|with|and|having|without|has|have|in|from|whose|on|for|where|assigned|holding|licensed|including|but|not|haven'?t|hasn'?t)\b|[?.,;]|$)"
NEGATION = re.compile(r"(?:without|no|lacking|lacks|missing|don'?t have|doesn'?t have|do not have|does not have|haven'?t|hasn'?t|not having|not have)\s+(?:an?\s+|the\s+|any\s+)?$", re.I)
REPORTS = (
    re.compile(r"\b(?:direct\s+)?reports?\s+(?:directly\s+)?to\s+(?P<n>.+?)" + STOP, re.I),
    re.compile(r"\b(?:managed by|under|team of|org of|organi[sz]ation of|reports of|direct reports of|work(?:s|ing)? for|reporting to)\s+(?P<n>.+?)" + STOP, re.I),
    re.compile(r"(?P<n>[\w.-]+(?:\s+[\w.-]+){0,2})['’]s\s+(?:direct\s+)?(?:team|reports|org|organi[sz]ation|staff)\b", re.I),
)
FILLER = {"show", "me", "list", "find", "get", "give", "who", "are", "is", "all", "the", "everyone", "people", "of", "see", "can", "i", "what", "whats", "display", "tell", "us", "a", "an", "and", "every", "person", "staff", "employees"}
AMBIGUOUS = {"project", "teams", "exchange", "entra", "ems", "defender", "purview", "fabric", "dynamics", "visio", "teams premium"}  # also job and product words: read as a licence only beside "licence" or "with/without"
LICENCE_BEFORE = re.compile(r"\b(?:with|has|have|having|holding|without|no|lacking|missing)\s+(?:an?\s+|the\s+|any\s+)?$", re.I)
LICENCE_AFTER = re.compile(r"\s*(?:\w+\s+)?licen[sc]e", re.I)
INDIRECT = re.compile(r"\bindirect|all levels|everyone (?:under|below)|entire (?:org|team|organi[sz]ation)|skip[- ]level|whole (?:org|team)|including (?:their|the) (?:reports|team)", re.I)
DEPT = (re.compile(r"\b(?:in|from|of)\s+(?:the\s+)?(?P<n>[\w&/ '-]+?)\s+(?:department|dept|division)\b", re.I), re.compile(r"\b(?:department|dept|division)\s+(?:is|of|=|called|named)?\s*(?P<n>[\w&/ '-]+?)" + STOP, re.I))
TITLE = re.compile(r"\b(?:job\s+)?titles?\s+(?:is|of|contains|=|like)?\s*(?P<n>[\w&/ '-]+?)" + STOP, re.I)
INACTIVE = re.compile(r"\b(?:not signed in|haven'?t signed in|hasn'?t signed in|never signed in|no sign[- ]?ins?|inactive|unused|dormant|idle)\b(?:\s+(?:for|in|over|the last|past|since))?\s*(?P<n>\d+)?\s*(?P<u>days?|weeks?|months?|years?)?", re.I)
DISABLED = re.compile(r"\b(?:disabled|deactivated|blocked)\b", re.I)
ANY_STATUS = re.compile(r"\b(?:including|and|or)\s+(?:the\s+)?(?:disabled|former|departed|inactive accounts)\b|\ball accounts\b", re.I)
UNLICENSED = re.compile(r"\bunlicensed\b|\bno licen[sc]es?\b|\bwithout (?:a |any )?licen[sc]e", re.I)
ANY_LICENCE = re.compile(r"\b(?:with|has|have|holding|having)\s+(?:a|an|any)\s+licen[sc]e\b|\blicensed\b", re.I)


def _low(s):
    return str(s or "").strip().lower()


def _flat(s):
    return re.sub(r"[^a-z0-9]", "", _low(s))


def _days(n, unit):
    n = int(n) if n else 90
    u = _low(unit)
    return n * (365 if u.startswith("year") else 30 if u.startswith("month") else 7 if u.startswith("week") else 1)


def parse_question(text):
    """Plain English -> ({filters}, [how it was read]). Only what the sentence states is set; the rest is left for the page's own fields."""
    t = " " + re.sub(r"\s+", " ", str(text or "")).strip() + " "
    f, said = {}, []
    for rx in REPORTS:
        m = rx.search(t)
        if m:
            name = re.sub(r"['’]s?$", "", m.group("n").strip(" ?.,;'\"")).strip()
            words = name.split()
            while words and words[0].lower() in FILLER:
                words.pop(0)
            name = " ".join(words)
            if name and _low(name) not in ("me", "my", "us", "them", "someone", "anyone"):
                f["reportsTo"] = name
                said.append(f"Reports to: {name}")
                break
    if INDIRECT.search(t):
        f["indirect"] = True
        said.append("Includes everyone below them, not only direct reports")
    # Licences: the longest phrase first, and the span is blanked so "power bi pro" is not also read as "power bi".
    work, with_, without = t, [], []
    for key in _ORDER:
        for m in list(re.finditer(r"(?<![\w])" + re.escape(key).replace(r"\ ", r"\s+") + r"(?![\w])", work, re.I)):
            before = work[max(0, m.start() - 36):m.start()]
            if key in AMBIGUOUS and not LICENCE_BEFORE.search(before) and not LICENCE_AFTER.match(work[m.end():m.end() + 24]):
                continue
            (without if NEGATION.search(before) else with_).append(key)
            work = work[:m.start()] + " " * (m.end() - m.start()) + work[m.end():]
    if with_:
        f["licences"] = list(dict.fromkeys(with_))
        said.append("Has a licence: " + ", ".join(f["licences"]))
    if without:
        f["without"] = list(dict.fromkeys(without))
        said.append("Has no licence: " + ", ".join(f["without"]))
    if not with_ and not without:
        if UNLICENSED.search(t):
            f["without"] = ["any"]
            said.append("Has no licence at all")
        elif ANY_LICENCE.search(t):
            f["licences"] = ["any"]
            said.append("Holds at least one licence")
    for rx in DEPT:
        m = rx.search(t)
        if m and _low(m.group("n")) not in ("the", "a", ""):
            f["dept"] = m.group("n").strip()
            said.append(f"Department contains: {f['dept']}")
            break
    m = TITLE.search(t)
    if m and m.group("n").strip():
        f["title"] = m.group("n").strip()
        said.append(f"Job title contains: {f['title']}")
    m = INACTIVE.search(t)
    if m:
        f["inactiveDays"] = _days(m.group("n"), m.group("u"))
        said.append(f"No sign-in for {f['inactiveDays']} days or more")
    if ANY_STATUS.search(t):
        f["status"] = "any"
        said.append("Includes disabled accounts")
    elif DISABLED.search(t):
        f["status"] = "disabled"
        said.append("Disabled accounts only")
    return f, said


# ---------------------------------------------------------------- the directory

def _children(directory):
    kids = {}
    for uid, u in directory.items():
        m = u.get("mgr")
        if m and m != uid:
            kids.setdefault(m, []).append(uid)
    return kids


def managers_known(directory):
    """True once a sync has read anyone's manager."""
    return any(u.get("mgr") for u in (directory or {}).values())


def resolve_people(directory, text, limit=MAX_MANAGERS):
    """People a typed name may mean, best match first: the full name or address, then names starting with it, then names containing every word."""
    q = _low(text)
    if len(q) < 2:
        return []
    words = [w for w in re.split(r"[\s,]+", q) if w]
    kids = _children(directory)
    scored = []
    for uid, u in directory.items():
        name, upn, mail = _low(u.get("name")), _low(u.get("upn")), _low(u.get("mail"))
        parts = re.split(r"[\s,.@_-]+", name)
        if q in (name, upn, mail) or q == ", ".join(reversed(name.split(" ", 1))):
            rank = 0
        elif name.startswith(q) or upn.startswith(q) or (len(words) == 1 and words[0] in parts[:1]):
            rank = 1
        elif all(any(p.startswith(w) for p in parts) for w in words):
            rank = 2
        elif all(w in name or w in upn for w in words):
            rank = 3
        else:
            continue
        scored.append((rank, 0 if kids.get(uid) else 1, 0 if u.get("enabled", True) else 1, name, uid))
    scored.sort()
    best = scored[0][0] if scored else None
    out = []
    for rank, leads, off, name, uid in scored:
        if rank > best + (1 if best < 2 else 0):
            continue
        u = directory[uid]
        out.append({"id": uid, "name": u.get("name", ""), "upn": u.get("upn", ""), "title": u.get("title", ""), "dept": u.get("dept", ""), "enabled": u.get("enabled", True), "direct": len(kids.get(uid, ()))})
    with_reports = [p for p in out if p["direct"]]
    return (with_reports or out)[:limit]


def team_of(directory, manager_ids, indirect=False):
    """{person id: {level, via}} for everyone under the given managers: level 1 is a direct report, 2 and up are further down. A loop in the data is cut."""
    kids = _children(directory)
    found = {}
    for mid in manager_ids:
        level, frontier, seen = 1, [mid], {mid}
        while frontier:
            nxt = []
            for p in frontier:
                for c in kids.get(p, ()):
                    if c in seen:
                        continue
                    seen.add(c)
                    nxt.append(c)
                    if c not in found or level < found[c]["level"]:
                        found[c] = {"level": level, "via": mid}
            if not indirect:
                break
            frontier, level = nxt, level + 1
    return found


def licence_test(term):
    """(matches(skus) -> list of the part numbers it matched, label) for a phrase such as "copilot", "E5" or a part number."""
    t = _low(term)
    if t in ("any", "a licence", "licence", "license", "licensed"):
        return (lambda skus: list(skus)), "any licence"
    rx = None
    if t in LICENCE_WORDS:
        rx = re.compile(LICENCE_WORDS[t], re.I)
    else:
        key = next((k for k in _ORDER if k == t or _flat(k) == _flat(t)), None)
        if key:
            rx = re.compile(LICENCE_WORDS[key], re.I)
    if rx:
        return (lambda skus: [s for s in skus if rx.search(s)]), t
    flat = _flat(t)
    return (lambda skus: [s for s in skus if flat and flat in _flat(s)]), t


def find(directory, f, now=None):
    """The people who fit, with how many sit under each manager before the other filters. `f` keys:
    reportsToIds [id], indirect, licences [phrase], without [phrase], dept, title, status (enabled|disabled|any), inactiveDays, includeGuests, search, limit."""
    now = now or datetime.now(timezone.utc)
    f = f or {}
    scope = None
    kids_n = {}
    ids = [i for i in (f.get("reportsToIds") or []) if i in directory]
    if ids:
        scope = team_of(directory, ids, bool(f.get("indirect")))
        direct = team_of(directory, ids, False)
        full = team_of(directory, ids, True)
        kids_n = {"direct": len(direct), "all": len(full)}
    need = [licence_test(x) for x in (f.get("licences") or [])]
    lack = [licence_test(x) for x in (f.get("without") or [])]
    status = f.get("status") or "enabled"
    dept, title, search = _low(f.get("dept")), _low(f.get("title")), _low(f.get("search"))
    cutoff = None
    if f.get("inactiveDays"):
        cutoff = (now - timedelta(days=int(f["inactiveDays"]))).strftime("%Y-%m-%dT%H:%M:%SZ")
    pool = scope.keys() if scope is not None else directory.keys()
    rows, before = [], 0
    for uid in pool:
        u = directory.get(uid)
        if not u or uid in ids:
            continue
        if u.get("guest") and not f.get("includeGuests"):
            continue
        on = u.get("enabled", True)
        if (status == "enabled" and not on) or (status == "disabled" and on):
            continue
        before += 1
        skus = list(u.get("skus") or [])
        if any(not m(skus) for m, _ in need) or any(m(skus) for m, _ in lack):
            continue
        hits = [s for m, lbl in need if lbl != "any licence" for s in m(skus)]
        if dept and dept not in _low(u.get("dept")):
            continue
        if title and title not in _low(u.get("title")):
            continue
        if search and search not in _low(u.get("name")) and search not in _low(u.get("upn")):
            continue
        last = u.get("last")
        if cutoff and last and last >= cutoff:
            continue
        rows.append({"id": uid, "name": u.get("name", ""), "upn": u.get("upn", ""), "title": u.get("title", ""), "dept": u.get("dept", ""), "manager": u.get("mgrName", ""),
                     "level": scope[uid]["level"] if scope is not None else None, "enabled": on, "guest": bool(u.get("guest")), "skus": skus, "matched": sorted(set(hits)), "lastSignIn": last})
    rows.sort(key=lambda r: (r["level"] or 0, _low(r["name"])))
    limit = max(1, min(int(f.get("limit") or MAX_ROWS), MAX_ROWS))
    return {"rows": rows[:limit], "total": len(rows), "truncated": len(rows) > limit, "inScope": before, "team": kids_n}
