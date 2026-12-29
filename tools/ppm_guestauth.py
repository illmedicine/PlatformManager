"""Guests who are made to sign in again by a conditional access sign-in frequency control, from the Entra sign-in logs.

Error 70043 (a background token refresh refused) and 70044 (a session refused) both say, in the log's own words, that the token or session "expired or is invalid due to
sign-in frequency checks by conditional access". The collector reads those events for guests, and this module folds them into counts per person, day, app and home
organisation, so an administrator can see how many guests are affected, how often, and who is hit again and again. Pure functions: ppm_collect does the reading.

The policy itself (its name and the interval it sets) is not in these events unless the app may read conditional access (Policy.Read.All); the gap between one forced
sign-in and the next is the best available hint of the interval, and it is labelled as an estimate.
"""
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

CODES = {70043: "A background token refresh was refused: the refresh token is older than the sign-in frequency allows.",
         70044: "A session was refused: it is older than the sign-in frequency allows."}
EPISODE_GAP = 30 * 60  # events closer together than this are one forced sign-in
FIELDS = "createdDateTime,userId,userPrincipalName,userDisplayName,appDisplayName,status,homeTenantId,homeTenantName,clientAppUsed,isInteractive,authenticationRequirement"
INTERVALS = (1, 2, 4, 6, 8, 12, 24, 48, 72, 168, 336, 720)  # hours an administrator is likely to have typed into the policy
MAX_PEOPLE = 5000
BUCKETS = ((6, "under 6 h"), (12, "6 to 12 h"), (24, "12 to 24 h"), (48, "1 to 2 days"), (96, "2 to 4 days"), (10 ** 9, "over 4 days"))


def _ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def slim(e):
    """The few fields of a sign-in event that are kept (no address, no device, no location)."""
    st = e.get("status") or {}
    return {"id": e.get("userId") or "", "upn": e.get("userPrincipalName") or "", "name": e.get("userDisplayName") or "", "t": e.get("createdDateTime") or "", "code": int(st.get("errorCode") or 0),
            "app": e.get("appDisplayName") or "", "home": e.get("homeTenantId") or "", "homeName": e.get("homeTenantName") or "", "client": e.get("clientAppUsed") or "",
            "inter": bool(e.get("isInteractive")), "why": (st.get("failureReason") or "")[:240], "req": e.get("authenticationRequirement") or ""}


class Acc:
    """Events folded in one at a time, so a month of them never sits in memory as raw sign-ins."""

    def __init__(self):
        self.users, self.n = {}, 0
        self.reasons, self.req, self.client, self.home = Counter(), Counter(), Counter(), {}

    def add(self, ev):
        ts = _ts(ev["t"])
        key = ev["id"] or ev["upn"].lower()
        if not ts or not key or ev["code"] not in CODES:
            return
        u = self.users.setdefault(key, {"id": ev["id"], "upn": ev["upn"], "name": ev["name"], "home": "", "t": [], "apps": Counter()})
        u["t"].append((ts, ev["code"]))
        u["apps"][ev["app"] or "Unknown"] += 1
        if ev["home"] and not u["home"]:
            u["home"] = ev["home"]
        if ev["home"]:
            self.home.setdefault(ev["home"], ev["homeName"] or "")
        self.reasons[(ev["code"], ev["why"])] += 1
        self.req[ev["req"] or "unknown"] += 1
        self.client[ev["client"] or "Unknown"] += 1
        self.n += 1


def _episodes(times):
    out, last = [], None
    for ts in sorted(t for t, _ in times):
        if last is None or (ts - last).total_seconds() > EPISODE_GAP:
            out.append(ts)
        last = ts
    return out


def _pct(vals, p):
    vals = sorted(vals)
    return vals[min(len(vals) - 1, int(round((len(vals) - 1) * p)))] if vals else None


def nearest_interval(hours, p25=None, p75=None):
    """The interval an administrator most likely set, when the observed gap is close to one (within a fifth) and the middle half of the gaps is tight around it; else None."""
    if not hours:
        return None
    if p25 is not None and p75 is not None and not (p25 >= 0.5 * hours and p75 <= 2 * hours):
        return None
    best = min(INTERVALS, key=lambda i: abs(i - hours))
    return best if abs(best - hours) <= 0.2 * best else None


def finish(acc, days, window_from, window_to, notes=()):
    """The stored result: totals, trend, concentration, the implied interval and one row per affected person."""
    people, per_day, per_app, per_home, per_code, hours = [], defaultdict(lambda: [0, set()]), defaultdict(lambda: [0, set()]), defaultdict(lambda: [0, set()]), defaultdict(lambda: [0, set()]), Counter()
    gaps_all, episodes_all = [], 0
    for key, u in acc.users.items():
        eps = _episodes(u["t"])
        gaps = [(b - a).total_seconds() / 3600 for a, b in zip(eps, eps[1:])]
        gaps_all += gaps
        episodes_all += len(eps)
        day_set = {t.date().isoformat() for t, _ in u["t"]}
        per_ep_day = Counter(e.date().isoformat() for e in eps)
        for t, code in u["t"]:
            d = t.date().isoformat()
            per_day[d][0] += 1
            per_day[d][1].add(key)
            per_code[code][0] += 1
            per_code[code][1].add(key)
            hours[t.hour] += 1
        for app, n in u["apps"].items():
            per_app[app][0] += n
            per_app[app][1].add(key)
        if u["home"]:
            per_home[u["home"]][0] += len(u["t"])
            per_home[u["home"]][1].add(key)
        people.append({"id": u["id"], "upn": u["upn"], "name": u["name"], "home": acc.home.get(u["home"]) or (u["home"][:8] if u["home"] else ""), "events": len(u["t"]), "episodes": len(eps),
                       "days": len(day_set), "maxPerDay": max(per_ep_day.values()) if per_ep_day else 0, "medianGapH": round(statistics.median(gaps), 1) if gaps else None,
                       "first": min(t for t, _ in u["t"]).strftime("%Y-%m-%dT%H:%M:%SZ"), "last": max(t for t, _ in u["t"]).strftime("%Y-%m-%dT%H:%M:%SZ"), "apps": [a for a, _ in u["apps"].most_common(3)]})
    people.sort(key=lambda p: (-p["episodes"], -p["events"], p["name"] or p["upn"]))
    n_people = len(people)
    med = round(statistics.median(gaps_all), 1) if gaps_all else None
    top = lambda d, k=12: [{"name": a, "events": v[0], "people": len(v[1])} for a, v in sorted(d.items(), key=lambda kv: (-kv[1][0], kv[0]))[:k]]  # noqa: E731
    total = acc.n or 1
    heavy = sum(p["events"] for p in people[:max(1, n_people // 10)]) if people else 0
    return {"days": days, "from": window_from, "to": window_to, "events": acc.n, "episodes": episodes_all, "people": n_people,
            "perDay": [{"date": d, "events": v[0], "people": len(v[1])} for d, v in sorted(per_day.items())],
            "byApp": top(per_app), "byClient": [{"name": k, "events": n} for k, n in acc.client.most_common(6)],
            "byHome": [{"id": k, "name": acc.home.get(k) or k[:8], "events": v[0], "people": len(v[1])} for k, v in sorted(per_home.items(), key=lambda kv: (-kv[1][0], kv[0]))[:15]],
            "byCode": [{"code": c, "events": v[0], "people": len(v[1]), "meaning": CODES[c]} for c, v in sorted(per_code.items())],
            "byHour": [hours.get(h, 0) for h in range(24)],
            "gap": {"medianH": med, "p25H": round(_pct(gaps_all, 0.25), 1) if gaps_all else None, "p75H": round(_pct(gaps_all, 0.75), 1) if gaps_all else None, "samples": len(gaps_all), "likelyIntervalH": nearest_interval(med, _pct(gaps_all, 0.25), _pct(gaps_all, 0.75)),
                    "buckets": [{"label": lab, "count": sum(1 for g in gaps_all if (g < lim and (i == 0 or g >= BUCKETS[i - 1][0])))} for i, (lim, lab) in enumerate(BUCKETS)]},
            "repeat": {"threeDays": sum(1 for p in people if p["days"] >= 3), "sevenDays": sum(1 for p in people if p["days"] >= 7), "topTenthShare": round(heavy / total, 2)},
            "reasons": [{"code": c, "text": t, "events": n} for (c, t), n in acc.reasons.most_common(4)], "requirement": [{"name": k, "events": n} for k, n in acc.req.most_common(3)],
            "list": people[:MAX_PEOPLE], "listCapped": n_people > MAX_PEOPLE, "notes": list(notes),
            "counts": {"guests affected": n_people, "forced sign-ins": episodes_all, "events": acc.n}}


def demo(now=None):
    """A believable week for the demo server: guests made to sign in again about once a day, most of them in Teams."""
    now = now or datetime.now(timezone.utc)
    acc = Acc()
    names = ["Avery Partner", "Blake Vendor", "Casey Consultant", "Devon Contractor", "Emery Auditor", "Finley Analyst", "Gray Supplier", "Harper Advisor"]
    for i, name in enumerate(names):
        uid = f"00000000-0000-4000-8000-0000000000{i:02d}"
        for d in range(7):
            for k in range(1 + (i % 3 == 0)):
                t = (now - timedelta(days=d, hours=3 * k + i)).strftime("%Y-%m-%dT%H:%M:%SZ")
                acc.add({"id": uid, "upn": name.replace(" ", ".").lower() + "_partner.example#EXT#@demo.onmicrosoft.com", "name": name + " (DEMO)", "t": t, "code": 70043 if k == 0 else 70044,
                         "app": "Microsoft Teams" if i % 4 else "SharePoint Online", "home": "48a9054c-0000-4000-8000-00000000000" + str(i % 3), "homeName": ["Partner One", "Partner Two", "Partner Three"][i % 3],
                         "client": "Mobile Apps and Desktop clients", "inter": k > 0, "why": "The refresh token has expired or is invalid due to sign-in frequency checks by conditional access.", "req": "multiFactorAuthentication"})
    return finish(acc, 7, (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ"), now.strftime("%Y-%m-%dT%H:%M:%SZ"), ["Demo data."])
