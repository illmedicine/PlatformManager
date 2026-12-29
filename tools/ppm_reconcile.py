"""Reconcile: votes on licence decisions by checking them against live tenant telemetry.

A renewal workbook records what a manager, a VP or the renewal system decided, and the
evidence that was available at the time. This module re-checks each of those decisions
against what the tenant shows now and returns a verdict with a confidence score and the
evidence behind it, so a reviewer can see which decisions still hold and which do not.

Pure functions: the caller supplies the ingested rows and the live licensing data.
"""
import re
from datetime import datetime, timezone

import ppm_signins

AGREE, DISAGREE, UNVERIFIED = "agree", "disagree", "unverified"

# Column names vary between sheets in the same workbook, so each field has candidates.
FIELDS = {
    "upn": ("upn", "user principal name", "email", "username"),
    "employee": ("employee", "name", "display name", "user"),
    "license": ("license", "licence", "sku", "product"),
    "decision": ("decision", "current answer", "system recommends", "answer", "action"),
    "cost": ("annual cost", "cost", "spend", "annual spend"),
    "stage": ("stage (saved vs final)", "stage", "status"),
    "source": ("answer came from", "set by", "source"),
    "decided_by": ("decided by", "finalized by", "set by", "line manager"),
    "manager": ("line manager", "manager"),
    "title": ("job title", "title"),
    "business": ("line of business", "division name", "division"),
    "days_since": ("days since use", "days since", "days inactive"),
    "reason": ("why (system reason)", "why the system recommended this", "what the evidence shows", "signal"),
    "usage_text": ("copilot usage", "usage", "usage status", "usage evidence"),
    "account_type": ("e5 account type", "account type"),
}

# How many days without a sign-in before the licence looks unused.
STALE_DAYS = 90
KEEP_WORDS = ("keep", "retain", "renew", "required")
REMOVE_WORDS = ("remove", "drop", "reclaim", "cancel", "delete")


def _norm(s):
    return str(s or "").strip().lower()


def resolve_columns(columns):
    """Map our field names onto whichever headings this sheet actually uses."""
    low = {_norm(c): i for i, c in enumerate(columns)}
    out = {}
    for field, names in FIELDS.items():
        for n in names:
            if n in low:
                out[field] = low[n]
                break
    return out


def _get(row, idx, field):
    i = idx.get(field)
    if i is None or i >= len(row):
        return ""
    return row[i]


def classify_decision(value):
    """'Keep' / 'Remove' / '' from free text."""
    v = _norm(value)
    if not v:
        return ""
    if any(w in v for w in REMOVE_WORDS):
        return "Remove"
    if any(w in v for w in KEEP_WORDS):
        return "Keep"
    return ""


ACTIVE_DAYS = 30
IDLE, ACTIVE, LOW, UNKNOWN = "idle", "active", "low", "unknown"


def usage_state(usage_text, days_value, idle_days=365):
    """What the workbook itself says about use of one licence.

    Returns (state, days, label). `idle` means the workbook records no use for at least
    `idle_days`, or no activity at all. `unknown` means it holds no usage evidence, which is
    never treated as proof of non-use.
    """
    t = _norm(usage_text)
    try:
        days = float(days_value) if str(days_value).strip() != "" else None
    except (TypeError, ValueError):
        days = None
    never = "never used" in t or "no activity" in t
    if days is None:
        # Bucketed labels such as "Unused 365+ days" carry a lower bound only.
        if "365+" in t:
            days = 365.0
        elif "90+" in t:
            days = 90.0
    if never:
        return IDLE, None, "No activity on record"
    if days is not None:
        d = int(days)
        if days >= idle_days:
            return IDLE, d, f"No use for {d} days"
        if days <= ACTIVE_DAYS:
            return ACTIVE, d, f"Used {d} days ago"
        return LOW, d, f"Last used {d} days ago"
    if t in ("active", "entra: active"):
        return ACTIVE, None, "Active"
    if "light use" in t:
        return LOW, None, "Light use"
    return UNKNOWN, None, str(usage_text or "").strip() or "No usage data"


def days_since(iso, now=None):
    if not iso:
        return None
    try:
        t = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return ((now or datetime.now(timezone.utc)) - t).days


def index_live(licensing):
    """UPN -> live licensing record."""
    out = {}
    for u in (licensing or {}).get("users", []):
        upn = _norm(u.get("upn"))
        if upn:
            out[upn] = u
    return out


def index_directory(directory):
    """UPN -> Entra directory record.

    The licensing collector only returns users holding Power Platform plans, so most
    rows in a tenant-wide workbook have no licensing match. The directory covers every
    account, which is enough to prove an account is disabled or gone.
    """
    out = {}
    for u in (directory or {}).values():
        upn = _norm(u.get("upn"))
        if upn:
            out[upn] = u
    return out


def _last_activity(live):
    """(timestamp, explanation) of an account's last sign-in activity.

    lastSuccessfulSignInDateTime covers successful interactive and non-interactive sign-ins. The other two fields
    record attempts, which can include failed ones (for example, against a disabled account), so they are only a
    fallback.
    """
    succ = live.get("lastSuccessful")
    if succ:
        return succ, f"Last successful sign-in {succ} (interactive or non-interactive)."
    last_int, last_non = live.get("lastInteractive"), live.get("lastNonInteractive")
    last = max([x for x in (last_int, last_non, live.get("lastSignIn")) if x], default=None)
    if "lastInteractive" in live or "lastNonInteractive" in live:
        tail = f"Last interactive sign-in {last_int or 'none on record'}; last non-interactive {last_non or 'none on record'}."
    else:
        tail = f"Last sign-in {last}."
    return last, tail + (" These are attempts and may include failed sign-ins." if last else "")


def _live_evidence(live, now, suite=True, label=""):
    """Turn a live user record into weighted evidence for Keep or Remove.

    Weight is signed: positive supports Keep, negative supports Remove. A sign-in to any Microsoft 365
    service says nothing about a product-specific licence, so for those (suite=False) a recent sign-in
    carries no weight. A dormant or disabled account still counts against any licence.
    """
    ev, weight = [], 0
    if not live.get("enabled", True):
        ev.append({"signal": "Account disabled", "detail": "The Entra account is disabled, so the licence cannot be used.", "weight": -60})
        weight -= 60
    # Interactive and non-interactive sign-ins both count as activity.
    last, tail = _last_activity(live)
    d = days_since(last, now)
    if d is None:
        ev.append({"signal": "No sign-in on record", "detail": "Entra reports no interactive or non-interactive sign-in for this account.", "weight": -35})
        weight -= 35
    elif d >= 180:
        ev.append({"signal": f"No sign-in for {d} days", "detail": tail, "weight": -45})
        weight -= 45
    elif d >= STALE_DAYS:
        ev.append({"signal": f"No sign-in for {d} days", "detail": tail, "weight": -30})
        weight -= 30
    elif not suite:
        ev.append({"signal": f"Signed in {d} days ago, not evidence of use",
                   "detail": f"{tail} A sign-in to any Microsoft 365 service does not show the person used {label or 'this licence'}.", "weight": 0})
    elif d <= 30:
        ev.append({"signal": f"Signed in {d} days ago", "detail": tail, "weight": 45})
        weight += 45
    else:
        ev.append({"signal": f"Signed in {d} days ago", "detail": tail, "weight": 20})
        weight += 20
    return ev, weight


# Suite licences include mail, Teams and the Office apps, so a sign-in is a fair proxy for use of them.
_SUITE_RE = re.compile(r"\b(e3|e5|f1|f3|office 365|microsoft 365 (e|f|business)|business premium)\b", re.I)


def licence_kind(name):
    """('suite', None) or ('product', source key). A source key means a sign-in log can show use of it."""
    n = str(name or "")
    if not n.strip() or _SUITE_RE.search(n):
        return "suite", None
    return "product", ppm_signins.product_for("", n)


def _product_evidence(src, upn, now):
    """Evidence from a product's own sign-in log: did this person sign in to the service?"""
    label = src["label"]
    u = src["users"].get(upn)
    span = f"{(src.get('from') or '')[:10]} to {(src.get('to') or '')[:10]}"
    if u:
        d = days_since(u["last"], now)
        via = f" via {u['app']}" if u.get("app") else ""
        detail = f"{u['count']} successful sign-ins between {span}; last {u['last']}{via}. Source: {src.get('source', '')}."
        if d is not None and d > 30:
            return [{"signal": f"Last {label} sign-in {d} days ago", "detail": detail, "weight": 20}], 20
        return [{"signal": f"Signed in to {label} {d if d is not None else '?'} days ago", "detail": detail, "weight": 45}], 45
    window = src["windowDays"]
    w = -30 if window >= ppm_signins.WINDOW_FULL else -15
    return [{"signal": f"No {label} sign-in in the {window} days covered",
             "detail": f"The log covers {span} ({src.get('source', '')}). Use before that is not visible, so this is weaker than a long idle period.",
             "weight": w}], w


def _best_usage(workbook, live, suite, src, upn, now, idle_days, workbook_source="Workbook"):
    """The usage figure to show for one row, from the most relevant source that has it.

    A product's own sign-in log first, then the account's last sign-in for suite licences (which include mail
    and Teams), then whatever the workbook recorded. A tenant sign-in is not shown for product licences.
    """
    def from_days(d, label_source):
        if d is None:
            return None
        state = ACTIVE if d <= ACTIVE_DAYS else IDLE if d >= idle_days else LOW
        return {"state": state, "days": d, "label": f"Used {d} days ago" if d <= ACTIVE_DAYS else f"Last used {d} days ago",
                "text": "", "source": label_source}
    if src:
        u = src["users"].get(upn)
        if u:
            got = from_days(days_since(u["last"], now), f"{src['label']} sign-ins")
            if got:
                return got
        return {"state": UNKNOWN, "days": None, "label": f"No sign-in in the {src['windowDays']} days covered",
                "text": "", "source": f"{src['label']} sign-ins"}
    if live and suite:
        last, _ = _last_activity(live)
        got = from_days(days_since(last, now), "Entra sign-in, interactive or not")
        if got:
            got["label"] = f"Last sign-in {got['days']} days ago"
            return got
        return {"state": IDLE, "days": None, "label": "No sign-in on record", "text": "", "source": "Entra sign-in, interactive or not"}
    return {**workbook, "source": workbook_source}


# Days of use that count as Keep, by licence. Copilot: any use in the last 90 days. Visio: removed only after 12 months unused.
KEEP_WINDOWS = (("copilot", 90), ("visio", 365))
DEFAULT_KEEP_WINDOW = 90
_CITED = re.compile(r"Source: ([^.]+)\.")


def keep_window(license_name):
    n = _norm(license_name)
    return next((w for key, w in KEEP_WINDOWS if key in n), DEFAULT_KEEP_WINDOW)


def _workbook_evidence(usage, license_name, source):
    """Vote from the usage the workbook records for a product licence (for example the Microsoft 365 usage report)."""
    state, d = usage["state"], usage["days"]
    if state == UNKNOWN:
        return [], 0
    win = keep_window(license_name)
    tail = f"{usage['label']}. Source: {source}."
    if d is None and state == IDLE:
        return [{"signal": "No recorded use", "detail": tail, "weight": -45}], -45
    if d is None:
        w = 35 if state == ACTIVE else 20
        return [{"signal": f"Use recorded: {usage['label']}", "detail": tail, "weight": w}], w
    # A bucket such as "Unused 90+ days" only gives a lower bound, so it is never inside the window.
    if d <= win and "+" not in str(usage.get("text", "")):
        w = 50 if d <= ACTIVE_DAYS else 35
        return [{"signal": f"Used {d} days ago, inside the {win}-day window", "detail": tail, "weight": w}], w
    return [{"signal": f"No use for {d} days, outside the {win}-day window", "detail": tail, "weight": -45}], -45


def _termination(live, entry, directory_loaded, license_name):
    """('Disabled' or 'Not in Entra', evidence, reason) for an account that is gone, else None.

    A disabled Entra account, or no account at all, means the person has left, so the licence is not needed.
    A dormant account does not count. 'Not in Entra' needs the full Entra user list, and is skipped for GCC
    licences because those accounts live in another tenant this app cannot see.
    """
    if (live is not None and not live.get("enabled", True)) or (entry is not None and not entry.get("enabled", True)):
        return ("Disabled", {"signal": "Entra account disabled",
                           "detail": "The account is disabled in Entra, which marks the person as no longer with the company.", "weight": -80},
                "the Entra account is disabled")
    if directory_loaded and live is None and entry is None and "gcc" not in _norm(license_name):
        return ("Not in Entra", {"signal": "No Entra account",
                              "detail": "No user with this UPN exists in Entra, so the account was deleted. Check the UPN if the person is still here.", "weight": -65},
                "there is no Entra account for this UPN")
    return None


def reconcile_row(row, idx, live_by_upn, now=None, dir_by_upn=None, idle_days=365, usage_index=None, cited=None):
    """Vote on one decision row."""
    now = now or datetime.now(timezone.utc)
    dir_by_upn = dir_by_upn or {}
    upn = _norm(_get(row, idx, "upn"))
    decision = classify_decision(_get(row, idx, "decision"))
    try:
        cost = float(_get(row, idx, "cost") or 0)
    except (TypeError, ValueError):
        cost = 0.0
    rec = {
        "upn": _get(row, idx, "upn"),
        "employee": _get(row, idx, "employee"),
        "license": _get(row, idx, "license"),
        "manager": _get(row, idx, "manager"),
        "title": _get(row, idx, "title"),
        "business": _get(row, idx, "business"),
        "decision": decision or str(_get(row, idx, "decision") or ""),
        "stage": _get(row, idx, "stage"),
        "source": _get(row, idx, "source"),
        "decidedBy": _get(row, idx, "decided_by"),
        "statedReason": _get(row, idx, "reason"),
        "annualCost": cost,
    }
    state, u_days, u_label = usage_state(_get(row, idx, "usage_text"), _get(row, idx, "days_since"), idle_days)
    rec["usage"] = {"state": state, "days": u_days, "label": u_label, "text": str(_get(row, idx, "usage_text") or "")}
    rec["accountType"] = _get(row, idx, "account_type")
    live = live_by_upn.get(upn)
    kind, pkey = licence_kind(rec["license"])
    suite = kind == "suite"
    src = (usage_index or {}).get(pkey) if pkey else None
    # Name where the workbook's own usage figure came from: the row's cited source, else the licence's most common one.
    m = _CITED.search(str(_get(row, idx, "reason")) or "")
    cite = m.group(1) if m else (cited or {}).get(_norm(rec["license"]), "")
    wb_source = f"Workbook, citing {cite}" if cite else "Workbook"
    wb_usage = rec["usage"]
    rec["usage"] = _best_usage(wb_usage, live, suite, src, upn, now, idle_days, wb_source)
    wb_ev, wb_w = ([], 0) if (suite or src) else _workbook_evidence(wb_usage, rec["license"], wb_source)
    term = _termination(live, dir_by_upn.get(upn), bool(dir_by_upn), rec["license"])
    rec["entraState"] = term[0] if term else ("Active" if (live or dir_by_upn.get(upn)) else "Not visible")
    if term:
        # Entra flags these people as gone, so the licence is not needed whatever the last usage said.
        # The usage evidence stays on the row but carries no weight.
        live_ev, _ = _live_evidence(live, now, suite, rec["license"]) if live else ([], 0)
        p_ev, _ = _product_evidence(src, upn, now) if src else ([], 0)
        others = [dict(e, weight=0, detail=e["detail"] + " Not counted: the account is not active in Entra.")
                  for e in live_ev + p_ev + wb_ev if e["signal"] != "Account disabled"]
        ev, weight = [term[1]] + others, term[1]["weight"]
    else:
        if not live and not src and not wb_ev:
            return _without_licensing(rec, decision, upn, dir_by_upn, cost)
        live_ev, live_w = _live_evidence(live, now, suite, rec["license"]) if live else ([], 0)
        p_ev, p_w = _product_evidence(src, upn, now) if src else ([], 0)
        if wb_w > 0 or p_w > 0:
            # Recorded use of the licence itself outweighs a dormant account; the reviewer still sees both.
            for e in live_ev:
                if e["signal"].startswith("No sign-in"):
                    live_w -= e["weight"]
                    e["weight"] = 0
                    e["detail"] += " Recent recorded use outweighs this; sign-in data may be incomplete."
        ev, weight = live_ev + p_ev + wb_ev, live_w + p_w + wb_w

    # The workbook's own usage figure, used only to corroborate the live signal.
    try:
        stated = int(float(_get(row, idx, "days_since")))
    except (TypeError, ValueError):
        stated = None
    live_days = days_since(live.get("lastSignIn"), now) if live and suite and not term else None
    if stated is not None and live_days is not None:
        if abs(stated - live_days) <= 14:
            ev.append({"signal": "Workbook usage agrees with live data",
                       "detail": f"Workbook recorded {stated} days; live data shows {live_days}.", "weight": 10})
            weight += 10 if weight >= 0 else -10
        else:
            ev.append({"signal": "Workbook usage is out of date",
                       "detail": f"Workbook recorded {stated} days; live data now shows {live_days}.", "weight": 0})

    if weight == 0:
        # Nothing here shows use or non-use of this licence, so say so rather than guess.
        if not src and not suite and not wb_ev:
            ev.append({"signal": "No usage source for this licence",
                       "detail": "Entra sign-ins cover the account, not this product. Load a usage source for it to check this decision.", "weight": 0})
        rec.update(verdict=UNVERIFIED, confidence=0, expected="", evidence=ev)
        rec["suggested"] = "Confirm manually; there is no usage evidence for this licence."
        return rec
    expected = "Keep" if weight > 0 else "Remove"
    confidence = max(0, min(100, int(abs(weight) * 1.15)))
    if not decision:
        rec.update(verdict=UNVERIFIED, confidence=confidence, expected=expected, evidence=ev)
        rec["suggested"] = (f"No decision recorded. {term[2]}: recommend Remove." if term else
                            f"No decision recorded. Live evidence points to {expected}.")
        return rec
    verdict = AGREE if decision == expected else DISAGREE
    if verdict == DISAGREE and _norm(rec["stage"]).startswith("finalized"):
        ev.append({"signal": "Decision is already finalized",
                   "detail": "This was locked in, so changing it needs the renewal team.", "weight": 0})
    rec.update(verdict=verdict, confidence=confidence, expected=expected, evidence=ev)
    if term:
        rec["suggested"] = (f"Live evidence supports Remove: {term[2]}." if verdict == AGREE else
                            f"Remove: {term[2]}. This person is no longer with the company, so the licence is not needed whatever the last usage. Saving ${cost:,.0f} a year.")
    elif verdict == AGREE:
        rec["suggested"] = f"Live evidence supports {decision}."
    elif decision == "Keep":
        rec["suggested"] = f"Review: marked Keep but the account looks unused. Saving ${cost:,.0f} a year if removed."
    else:
        rec["suggested"] = "Review: marked Remove but the account is in active use. Removing it may break a working user."
    return rec


def _without_licensing(rec, decision, upn, dir_by_upn, cost):
    """Decide what can still be said when the licensing collector has no row.

    The licensing module only covers users with Power Platform plans, so most rows in a
    tenant-wide workbook land here. The Entra directory still proves whether the account
    exists and whether it is enabled, which is enough to judge a Keep.
    """
    entry = dir_by_upn.get(upn)
    if entry and not entry.get("enabled", True):
        ev = [{"signal": "Account disabled", "detail": "The Entra account is disabled, so the licence cannot be used.", "weight": -60}]
        verdict = AGREE if decision == "Remove" else (DISAGREE if decision else UNVERIFIED)
        rec.update(verdict=verdict, confidence=70, expected="Remove", evidence=ev)
        rec["suggested"] = ("Live evidence supports Remove." if verdict == AGREE else
                            f"Review: marked Keep but the account is disabled. Saving ${cost:,.0f} a year if removed."
                            if decision == "Keep" else "No decision recorded. The account is disabled.")
        return rec
    if entry:
        rec.update(verdict=UNVERIFIED, confidence=0, expected="", evidence=[{
            "signal": "Account is active but usage is not visible",
            "detail": ("The account exists and is enabled in Entra, but this licence has no Power Platform plans, "
                       "so no sign-in history is collected for it."),
            "weight": 0}])
        rec["suggested"] = "Confirm manually; this licence type has no usage telemetry here."
        return rec
    missing = ("This account is not in the licensing or directory data this tool reads. Accounts in a separate "
               "tenant, or already deleted, will not appear here.")
    if dir_by_upn:
        rec.update(verdict=UNVERIFIED, confidence=0, expected="Remove", evidence=[{
            "signal": "Not found in Entra", "detail": missing, "weight": 0}])
        rec["suggested"] = "Confirm manually: the account was not found in this tenant."
    else:
        rec.update(verdict=UNVERIFIED, confidence=0, expected="", evidence=[{
            "signal": "Not found in live data", "detail": missing, "weight": 0}])
        rec["suggested"] = "Confirm manually; live telemetry cannot see this account."
    return rec


_VERDICT_RANK = {DISAGREE: 0, UNVERIFIED: 1, AGREE: 2}


def prioritise(rows, top):
    """Most actionable first: disagreements, then by confidence, then by money."""
    ordered = sorted(rows, key=lambda r: (_VERDICT_RANK.get(r["verdict"], 3),
                                          -int(r.get("confidence") or 0),
                                          -float(r.get("annualCost") or 0)))
    return ordered[:top] if top else ordered


def reconcile(sheet, licensing, now=None, limit=None, directory=None, top=1000, idle_days=365, usage_index=None):
    """Vote on every decision row in an ingested sheet.

    The summary always covers every row. `top` trims the returned rows to the ones worth
    looking at, so a tenant-sized sheet does not ship megabytes of agreeing rows to the page.
    """
    idx = resolve_columns(sheet.get("columns", []))
    if "upn" not in idx or "decision" not in idx:
        raise ValueError("That sheet needs a UPN column and a decision column to be checked.")
    live_by_upn = index_live(licensing)
    dir_by_upn = index_directory(directory)
    rows = sheet.get("rows", [])
    if limit:
        rows = rows[:limit]
    # The source each licence's usage figures usually cite, so rows without their own citation still name one.
    tally = {}
    for r in rows:
        m = _CITED.search(str(_get(r, idx, "reason")) or "")
        if m:
            tally.setdefault(_norm(_get(r, idx, "license")), {}).setdefault(m.group(1), 0)
            tally[_norm(_get(r, idx, "license"))][m.group(1)] += 1
    cited = {k: max(v, key=v.get) for k, v in tally.items()}
    out = [reconcile_row(r, idx, live_by_upn, now, dir_by_upn, idle_days, usage_index, cited) for r in rows if _norm(_get(r, idx, "upn"))]
    shown = prioritise(out, top)
    return {"rows": shown, "summary": summarise(out), "sources": usage_sources(out), "liveAccounts": len(live_by_upn),
            "directoryAccounts": len(dir_by_upn), "checked": len(out), "returned": len(shown),
            "truncated": len(shown) < len(out)}


def usage_sources(rows):
    """Which source each licence's Usage figure came from, and how many rows it actually had data for."""
    tally = {}
    for r in rows:
        u = r.get("usage") or {}
        t = tally.setdefault((str(r.get("license") or ""), u.get("source", "")), [0, 0])
        t[0] += 1
        t[1] += 1 if u.get("state") != UNKNOWN else 0
    return [{"license": k[0], "source": k[1], "rows": v[0], "withData": v[1]}
            for k, v in sorted(tally.items(), key=lambda kv: (kv[0][0], -kv[1][0]))]


def summarise(rows):
    """Totals a reviewer acts on: where the money is and where the risk is."""
    s = {
        "total": len(rows),
        "agree": 0, "disagree": 0, "unverified": 0,
        "keepButUnused": {"count": 0, "annualCost": 0.0},
        "removeButActive": {"count": 0, "annualCost": 0.0},
        "unverifiedCost": 0.0,
        "agreedCost": 0.0,
        "highConfidenceDisagreements": 0,
    }
    for r in rows:
        v = r["verdict"]
        s[v] = s.get(v, 0) + 1
        cost = r.get("annualCost") or 0.0
        if v == DISAGREE:
            if r["decision"] == "Keep":
                s["keepButUnused"]["count"] += 1
                s["keepButUnused"]["annualCost"] += cost
            else:
                s["removeButActive"]["count"] += 1
                s["removeButActive"]["annualCost"] += cost
            if r.get("confidence", 0) >= 60:
                s["highConfidenceDisagreements"] += 1
        elif v == UNVERIFIED:
            s["unverifiedCost"] += cost
        else:
            s["agreedCost"] += cost
    s["potentialSaving"] = round(s["keepButUnused"]["annualCost"], 2)
    gone = [r for r in rows if r.get("entraState") in ("Disabled", "Not in Entra")]
    kept = [r for r in gone if r.get("decision") == "Keep"]
    s["noEntra"] = {"count": len(gone), "keepCount": len(kept), "keepCost": round(sum(r.get("annualCost") or 0 for r in kept), 2),
                    "disabled": sum(1 for r in gone if r["entraState"] == "Disabled"),
                    "deleted": sum(1 for r in gone if r["entraState"] == "Not in Entra")}
    s["riskExposure"] = round(s["removeButActive"]["annualCost"], 2)
    for k in ("keepButUnused", "removeButActive"):
        s[k]["annualCost"] = round(s[k]["annualCost"], 2)
    s["unverifiedCost"] = round(s["unverifiedCost"], 2)
    s["agreedCost"] = round(s["agreedCost"], 2)
    return s
