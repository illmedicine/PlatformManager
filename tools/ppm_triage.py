"""Triage an issue someone is having: read it, find the person, read what the tenant shows about them, and rank the likely causes with the evidence for each.

Everything here is read-only Microsoft Graph. A source the app is not allowed to read (conditional access, cross-tenant policy) is reported as not checked,
never guessed: a cause is "confirmed" only when the evidence shows it and "ruled out" only when the evidence shows the opposite.

`parse` and `diagnose` are pure functions; `gather` does the reading. Nothing read is stored: the result goes back to the one administrator who asked.
"""
import difflib
import re
import urllib.parse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import ppm_guestauth
import ppm_http
from ppm_http import ApiError, HOSTS, get_json, paged

PRODUCTS = {
    "teams": {"label": "Microsoft Teams", "words": r"\bteams\b|meetings?|chat and channels", "resources": ("teams", "skype", "ic3", "chat aggregator", "presence")},
    "outlook": {"label": "Outlook and Exchange", "words": r"outlook|exchange|mailbox|calendar|\bemail\b|\bmail\b", "resources": ("exchange", "outlook")},
    "sharepoint": {"label": "SharePoint and OneDrive", "words": r"sharepoint|onedrive|one ?note|document library|\bsite\b|folders?", "resources": ("sharepoint", "onedrive", "onenote")},
    "powerbi": {"label": "Power BI", "words": r"power ?bi|dashboard|report", "resources": ("power bi", "analysis services")},
    "powerapps": {"label": "Power Apps", "words": r"power ?apps?|canvas app|model-driven", "resources": ("power apps", "powerapps")},
    "powerautomate": {"label": "Power Automate", "words": r"power ?automate|\bflow\b", "resources": ("flow", "power automate", "logic apps")},
    "copilot": {"label": "Microsoft Copilot", "words": r"copilot", "resources": ("copilot", "m365 chat", "microsoft 365 chat")},
    "dynamics": {"label": "Dynamics 365", "words": r"dynamics|dataverse", "resources": ("dynamics", "dataverse", "common data service")},
}
SYMPTOMS = {
    "guest": r"\bguest\b|external user|b2b|other (?:company|organi[sz]ation|tenant)|partner",
    "never-loads": r"never loads?|won'?t load|not loading|blank|spinner|spinning|stuck|hangs?|keeps loading|trouble loading|can'?t (?:load|open|access) (?:the )?page|page (?:doesn'?t|does not|never) load",
    "denied": r"access denied|denied|forbidden|not authori[sz]ed|no access|permission|blocked|refused|rejected|\b403\b",
    "signin": r"sign.?in|log.?in|can'?t (?:get in|sign)|credentials|password|authentication",
    "mfa": r"\bmfa\b|multi-?factor|verification|authenticator|security challenge|prompt",
    "licence": r"licen[sc]e|subscription|seat",
    "missing": r"missing|not (?:receiving|getting|seeing)|don'?t (?:receive|get|see)|no longer",
    "switch": r"switch(?:ing)?\b.{0,40}\b(?:account|org|tenant|organi[sz]ation)",
    "tenant-error": r"tenant (?:error|mismatch|not found)|wrong tenant|tenant\b.{0,20}\b(?:error|issue|problem)|doesn'?t exist in tenant",
    "intermittent": r"sometimes|half the time|other times|intermittent|on and off|comes and goes|randomly",
    "gcch": r"gcc ?h|gcc high|government cloud|\bgcc\b|azure government",
    "many": r"several|team members?|my team|multiple (?:users|people)|everyone|other (?:users|people)|whole team|myself and",
    "reauth": r"re-?auth|sign.?in frequency|asked to sign in again|keeps? (?:asking|prompting|signing)|sign(?:ed)? out (?:again|repeatedly|constantly)|re-?sign|session expired|token expired|refresh token|\b7004[34]\b",
    "ca": r"conditional access|\bca polic|\bca setting",
    "idle": r"\bidle\b|time-?outs?|timed? out|inactiv|session (?:time|life|expir)|keep me signed in|stay signed in|\bkmsi\b|auto(?:matic(?:ally)?)? sign(?:ed)? out",
}
STOP = {"user", "users", "teams", "team", "microsoft", "corporate", "guest", "account", "attempted", "the", "web", "page", "power", "bi", "apps", "app", "automate", "sharepoint", "onedrive",
        "outlook", "exchange", "dynamics", "copilot", "when", "after", "while", "also", "has", "had", "was", "were", "who", "that", "this", "they", "their", "issue", "problem", "problems",
        "meeting", "meetings", "chat", "chats", "channel", "channels", "customer", "employee", "contractor", "vendor", "partner", "org", "azure", "entra", "windows", "edge", "chrome", "cgs", "pgba",
        "one", "note", "onenote", "gcc", "gcch", "tenant", "corp", "folders", "folder", "sign", "impacted", "secondary", "contact", "description", "short", "location", "opened", "assign", "create", "resolve", "save", "overview", "details", "related", "records", "summary", "cannot", "myself", "sometimes", "other", "times", "conditional", "access", "policy", "policies", "error", "errors", "logs", "log", "show", "list", "tell", "guests", "accounts", "reauthentication", "evidence", "how", "many"}

# Common Entra sign-in error codes: what they mean, whether they are a failure that blocks work or an ordinary step, and what to do.
CODES = {
    50158: ("External security challenge not satisfied: the sign-in was sent to another provider (a guest's home tenant, or federated MFA) to finish.", "step", "Normal for a guest whose home organisation does the multi-factor step. Only a problem when it is NOT followed by a success a few seconds later."),
    50076: ("Multi-factor authentication is required and was not completed.", "step", "The person must finish the MFA prompt; check they have a method registered."),
    50074: ("Strong authentication is required.", "step", "Part of the MFA prompt; check it is followed by a success."),
    50072: ("The person must enrol for multi-factor authentication.", "block", "Ask them to register an authentication method at https://aka.ms/mysecurityinfo."),
    50079: ("The person must enrol for multi-factor authentication.", "block", "Ask them to register an authentication method at https://aka.ms/mysecurityinfo."),
    53000: ("Blocked by conditional access: the device is not compliant.", "block", "Use a compliant device, or review the conditional access policy named in the sign-in."),
    53001: ("Blocked by conditional access: the device is not domain joined.", "block", "Use a joined device or review the policy."),
    53003: ("Blocked by conditional access.", "block", "Open the sign-in in Entra, Conditional Access tab, to see which policy blocked it."),
    53004: ("Proof-up for multi-factor authentication is required.", "block", "Complete registration of an authentication method."),
    530032: ("Blocked by conditional access on security policy.", "block", "Review the policy named in the sign-in."),
    50105: ("The signed-in user is not assigned to a role for the application.", "block", "Assign the person (or a group they are in) to the application, or turn off assignment required."),
    50020: ("The account is from another organisation and is not allowed here (user account does not exist in this tenant).", "block", "Invite the person as a guest, or check cross-tenant access settings."),
    50034: ("The account does not exist in this tenant.", "block", "Check the spelling of the address, or invite them as a guest."),
    50053: ("The account is locked after too many sign-in attempts.", "block", "Wait for the lockout to end or reset the password."),
    50055: ("The password has expired.", "block", "Reset the password."),
    50057: ("The account is disabled.", "block", "Enable the account if it should be in use."),
    50126: ("Wrong user name or password.", "block", "Ask them to retry or reset the password."),
    50133: ("The session is no longer valid because of a password change or revocation.", "block", "Sign in again."),
    50097: ("Device authentication is required.", "block", "Use a registered device."),
    50131: ("Blocked by conditional access: the sign-in location or device state is not allowed.", "block", "Review the conditional access policy named in the sign-in."),
    50140: ("The person was asked 'Stay signed in?'. Not an error.", "step", "Nothing to fix."),
    65001: ("The person or an administrator has not consented to the application.", "block", "An administrator can grant consent, or the person can accept the prompt."),
    70000: ("The request was not valid (invalid grant).", "block", "Clear the browser's site data and sign in again."),
    70043: ("The refresh token expired because of a sign-in frequency policy.", "step", "Sign in again."),
    90072: ("The account from another organisation must sign in with that organisation first.", "block", "Sign in with the home account, then open the resource using the tenant link."),
    90095: ("An administrator consent is required.", "block", "An administrator must consent to the application."),
    130500: ("An application error occurred while processing the sign-in.", "block", "Retry; if repeated, open a Microsoft support case with the correlation id."),
    500011: ("The resource was not found in the tenant.", "block", "The service is not available in this tenant for the account."),
    700016: ("The application was not found in the tenant.", "block", "Check the application is registered."),
    9002341: ("The request was not valid for the sign-in endpoint (cross-cloud).", "block", "Use the tenant-specific link for the resource."),
}
KINDS = ("confirmed", "likely", "unverified", "ruled-out")
WEIGHT = {"confirmed": 3, "likely": 2, "unverified": 1, "ruled-out": 0}
CLOUDS = {"ExternalAzureADGovernment": "Microsoft Azure Government (GCC High or DoD)", "ExternalAzureADChina": "Microsoft Azure operated by 21Vianet"}


# ------------------------------------------------------------------ reading the report

def parse(text):
    """What a typed report mentions: people (as written), addresses, products, and symptoms. Pure."""
    t = text or ""
    low = t.lower()
    emails = sorted({m.lower() for m in re.findall(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", t)})
    names = []
    for seq in re.findall(r"\b[A-Z][a-zA-Z'-]+(?:\s+(?:[A-Z][a-zA-Z'-]+|[A-Z]\.)){1,3}", t):
        words = [w.rstrip(".") for w in seq.split()]
        for i in range(len(words) - 1):
            pair = words[i:i + 2]
            if not any(w.lower() in STOP for w in pair):
                n = " ".join(pair)
                if n not in names:
                    names.append(n)
    products = [k for k, v in PRODUCTS.items() if re.search(v["words"], low)]
    symptoms = [k for k, rx in SYMPTOMS.items() if re.search(rx, low)]
    return {"emails": emails, "names": names[:4], "products": products, "symptoms": symptoms, "raw": t[:4000]}


# ------------------------------------------------------------------ finding the person

SELECT = "id,displayName,userPrincipalName,mail,userType,accountEnabled,companyName,department,jobTitle,externalUserState"


def _ratio(a, b):
    return difflib.SequenceMatcher(None, re.sub(r"[^a-z ]", "", a.lower()), re.sub(r"[^a-z ]", "", b.lower())).ratio()


def _score(name, display):
    """How well a directory name fits a typed one; 'David A' fits any David whose surname starts with A."""
    parts, dparts = name.split(), (display or "").split()
    if len(parts) == 2 and len(parts[1]) == 1:
        ok = len(dparts) >= 2 and dparts[0].lower() == parts[0].lower() and dparts[-1][:1].lower() == parts[1].lower()
        return 0.85 if ok else 0.0
    return _ratio(name, display or "")


def find_people(tok, parsed, fetch=get_json):
    """Candidate accounts for what was typed, best first: [{..., score, for}]. `for` is the typed name or address that found it. Misspelt surnames still match (Shultz finds Schultz)."""
    found = {}
    hdr = {"ConsistencyLevel": "eventual"}
    for e in parsed["emails"][:2]:
        q = f"{HOSTS['graph']}/v1.0/users?$filter=" + urllib.parse.quote(f"mail eq '{e}' or userPrincipalName eq '{e}'") + "&$select=" + SELECT
        try:
            for u in fetch(q, tok).get("value", []):
                found[u["id"]] = {**u, "score": 1.0, "for": e}
        except ApiError:
            pass
    for name in parsed["names"][:3]:
        first, last = name.split()[0], name.split()[-1]
        for term in ((first,) if len(last) == 1 else (first, last)):
            q = f"{HOSTS['graph']}/v1.0/users?$search=" + urllib.parse.quote(f'"displayName:{term}"') + "&$count=true&$top=100&$select=" + SELECT
            try:
                for u in fetch(q, tok, headers=hdr).get("value", []):
                    s = _score(name, u.get("displayName"))
                    if s >= 0.8 and s > found.get(u["id"], {}).get("score", 0):
                        found[u["id"]] = {**u, "score": round(s, 2), "for": name}
            except ApiError:
                continue
    return sorted(found.values(), key=lambda u: (-u["score"], u.get("userType") != "Member"))


def resolve(cands):
    """Split candidates by the name or address that found them: ([the one clear account for each], [the names that matched several accounts, as lists])."""
    groups = {}
    for c in cands:
        groups.setdefault(c.get("for", ""), []).append(c)
    chosen, unclear = [], []
    for g in groups.values():
        p = pick(g)
        if p:
            chosen.append(p)
        else:
            unclear.append(g)
    return chosen[:3], unclear


def pick(candidates):
    """The one clear match, or None when the administrator should choose (several people, or accounts of one person)."""
    if not candidates:
        return None
    if len(candidates) == 1 or candidates[0]["score"] - candidates[1]["score"] >= 0.08:
        return candidates[0]
    return None


# ------------------------------------------------------------------ reading the tenant

def _event(s):
    st, dev = s.get("status") or {}, s.get("deviceDetail") or {}
    return {"t": s.get("createdDateTime") or "", "app": s.get("appDisplayName") or "", "resource": s.get("resourceDisplayName") or "", "err": int(st.get("errorCode") or 0),
            "reason": (st.get("failureReason") or "")[:200], "interactive": s.get("isInteractive") is not False, "ca": s.get("conditionalAccessStatus") or "",
            "policies": [p.get("displayName") for p in (s.get("appliedConditionalAccessPolicies") or []) if p.get("result") in ("failure", "unknownFutureValue")][:4],
            "browser": dev.get("browser") or "", "os": dev.get("operatingSystem") or "", "managed": dev.get("isManaged"), "compliant": dev.get("isCompliant"),
            "country": (s.get("location") or {}).get("countryOrRegion") or "", "home": s.get("homeTenantId") or "", "resourceTenant": s.get("resourceTenantId") or "", "cross": s.get("crossTenantAccessType") or ""}


def gather(tok, user_id, days=30, fetch=paged, get=get_json):
    """Everything the tenant shows about one account: profile, groups, sign-ins (interactive and background) and which reads were not allowed."""
    g, reads = HOSTS["graph"], []

    def read(name, fn):
        try:
            out = fn()
            reads.append({"name": name, "state": "ok"})
            return out
        except ApiError as e:
            reads.append({"name": name, "state": "forbidden" if e.status in (401, 403) else "error", "detail": str(e)[:140]})
            return None
    uid = urllib.parse.quote(user_id)
    prof = read("Account", lambda: get(f"{g}/v1.0/users/{uid}?$select=id,displayName,userPrincipalName,mail,userType,accountEnabled,externalUserState,externalUserStateChangeDateTime,createdDateTime,companyName,department,jobTitle,usageLocation,identities,assignedLicenses,signInActivity", tok)) or {}
    mem = read("Groups and teams", lambda: get(f"{g}/v1.0/users/{uid}/memberOf?$select=id,displayName,resourceProvisioningOptions&$top=100", tok)) or {}
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with ThreadPoolExecutor(max_workers=2) as ex:  # the two feeds are independent and the slower one sets the time
        f_inter = ex.submit(read, "Sign-ins (interactive)", lambda: list(fetch(f"{g}/v1.0/auditLogs/signIns?$filter=" + urllib.parse.quote(f"userId eq '{user_id}' and createdDateTime ge {since}") + "&$top=100", tok, limit=300)))
        f_bg = ex.submit(read, "Sign-ins (background)", lambda: list(fetch(f"{g}/beta/auditLogs/signIns?$filter=" + urllib.parse.quote(f"userId eq '{user_id}' and createdDateTime ge {since} and signInEventTypes/any(t: t eq 'nonInteractiveUser')") + "&$top=300", tok, limit=900)))
        inter, bg = f_inter.result() or [], f_bg.result() or []
    events = sorted([_event(s) for s in inter] + [_event(s) for s in bg], key=lambda e: e["t"], reverse=True)
    read("Conditional access policies", lambda: get(f"{g}/v1.0/identity/conditionalAccess/policies?$select=displayName,state&$top=5", tok))
    read("Cross-tenant access settings", lambda: get(f"{g}/v1.0/policies/crossTenantAccessPolicy/partners", tok))
    groups = mem.get("value", []) if isinstance(mem, dict) else []
    ident = [i.get("issuer") for i in prof.get("identities", []) if i.get("signInType") == "federated"]
    return {"profile": {"id": prof.get("id") or user_id, "name": prof.get("displayName") or "", "upn": prof.get("userPrincipalName") or "", "mail": prof.get("mail") or "", "type": prof.get("userType") or "",
                        "enabled": prof.get("accountEnabled"), "inviteState": prof.get("externalUserState") or "", "inviteChanged": prof.get("externalUserStateChangeDateTime") or "", "created": prof.get("createdDateTime") or "",
                        "company": prof.get("companyName") or "", "licences": len(prof.get("assignedLicenses") or []), "homeIssuer": ident[0] if ident else "", "lastSignIn": (prof.get("signInActivity") or {}).get("lastSignInDateTime") or "",
                        "lastSuccess": (prof.get("signInActivity") or {}).get("lastSuccessfulSignInDateTime") or ""},
            "groups": {"count": len(groups), "teams": [x.get("displayName") for x in groups if "Team" in (x.get("resourceProvisioningOptions") or [])][:10], "names": [x.get("displayName") for x in groups][:12]},
            "events": events[:1200], "days": days, "reads": reads}


# ------------------------------------------------------------------ working out the likely causes

def _is(ev, product):
    res = PRODUCTS[product]["resources"]
    return any(r in (ev["resource"] + " " + ev["app"]).lower() for r in res)


def summarize(evidence, products, now=None):
    """Counts the diagnosis and the page both use. Pure."""
    now = now or datetime.now(timezone.utc)
    ev = evidence["events"]
    rel = [e for e in ev if any(_is(e, p) for p in products)] if products else ev
    ok = [e for e in rel if e["err"] == 0]
    bad = [e for e in rel if e["err"] != 0]
    codes = Counter(e["err"] for e in bad)
    # an error followed by a success for the same app within 90 seconds is a step in the sign-in, not a failure
    stepped = sum(1 for e in bad if _followed(e, ev))
    loose = [e for e in bad if e["err"] != 50140 and not _followed(e, ev)]
    blocking = [e for e in loose if e["err"] not in STEP]
    reauth = [e for e in loose if e["err"] in STEP and e["err"] != 50158]  # the person had to sign in again by hand
    gaps = []
    for e in reauth:
        t, nxt = _ts(e["t"]), _next_ok(e, ev)
        gaps.append(round((nxt - t).total_seconds() / 60) if (t and nxt) else None)
    done = [g for g in gaps if g is not None]
    ca_fail = [e for e in rel if e["ca"] == "failure" and e["err"] not in STEP and not _followed(e, ev)]
    daily = Counter(e["t"][:10] for e in ok)
    days = [(now - timedelta(days=i)).date() for i in range(13, -1, -1)]
    work = [d for d in days if d.weekday() < 5]
    active = sorted(daily.get(d.isoformat(), 0) for d in work if daily.get(d.isoformat(), 0))
    median = active[len(active) // 2] if active else 0
    quiet = [d.isoformat() for d in work if median and daily.get(d.isoformat(), 0) < 0.25 * median and d < now.date() + timedelta(days=1)]
    newest = _ts(ev[0]["t"]) if ev else None
    return {"total": len(ev), "relevant": len(rel), "ok": len(ok), "failed": len(bad), "stepped": stepped, "blocking": len(blocking), "caFailures": len(ca_fail),
            "lastOk": ok[0]["t"] if ok else "", "lastBlocked": blocking[0]["t"] if blocking else "", "codes": [{"code": c, "count": n, "meaning": CODES.get(c, ("Unrecognised code", "", ""))[0]} for c, n in codes.most_common(6)],
            "byResource": [{"name": k, "count": n} for k, n in Counter(e["resource"] for e in rel).most_common(8)],
            "browsers": [{"name": k, "count": n} for k, n in Counter(f"{e['browser']} on {e['os']}".strip() for e in rel if e["browser"]).most_common(4)],
            "interactiveOk": sum(1 for e in ok if e["interactive"]), "interactiveFailed": sum(1 for e in bad if e["interactive"]),
            "reauth": {"count": len(reauth), "codes": sorted({e["err"] for e in reauth}), "stillOut": sum(1 for g in gaps if g is None), "longestMinutes": max(done) if done else None, "over30": sum(1 for g in done if g > 30), "latest": reauth[0]["t"] if reauth else ""},
            "daily": [{"day": d.isoformat(), "count": daily.get(d.isoformat(), 0)} for d in days], "quietDays": quiet,
            "silentHours": round((now - newest).total_seconds() / 3600) if newest else None, "newest": ev[0]["t"] if ev else "",
            "blockingEvents": [{k: e[k] for k in ("t", "app", "resource", "err", "reason", "policies", "browser")} for e in blocking[:5]]}


STEP = {c for c, v in CODES.items() if v[1] == "step"} | {70043}


def _ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def _followed(e, events):
    t = _ts(e["t"])
    if not t:
        return False
    return any(o["app"] == e["app"] and o["err"] == 0 and (_ts(o["t"]) or t) >= t and ((_ts(o["t"]) or t) - t).total_seconds() <= 90 for o in events)


def _next_ok(e, events):
    t = _ts(e["t"])
    later = [_ts(o["t"]) for o in events if o["app"] == e["app"] and o["err"] == 0 and t and (_ts(o["t"]) or t) > t]
    return min(later) if later else None


def diagnose(evidence, parsed, now=None):
    """Ranked likely causes: [{id, title, verdict, why[], evidence[], fix[]}], plus what could not be checked and what to ask. Pure."""
    p, grp = evidence["profile"], evidence["groups"]
    products = parsed.get("products") or []
    sym = set(parsed.get("symptoms") or [])
    s = summarize(evidence, products, now)
    label = ", ".join(PRODUCTS[x]["label"] for x in products) or "the tenant"
    denied = {r["name"] for r in evidence["reads"] if r["state"] != "ok"}
    out = []

    def add(id_, title, verdict, why, ev=(), fix=()):
        out.append({"id": id_, "title": title, "verdict": verdict, "why": list(why), "evidence": list(ev), "fix": list(fix)})

    guest = p["type"] == "Guest"
    cloud = CLOUDS.get(p["homeIssuer"], "")

    # the account itself
    problems = []
    if p["enabled"] is False:
        problems.append("The account is disabled.")
    if guest and p["inviteState"] == "PendingAcceptance":
        problems.append("The guest invitation has not been accepted.")
    if problems:
        add("account", "The account cannot sign in at all", "confirmed", problems, [f"Account state: enabled={p['enabled']}, invitation {p['inviteState'] or 'n/a'}"],
            ["Enable the account." if p["enabled"] is False else "Resend the invitation and ask them to redeem it with the same address the invitation went to."])
    else:
        add("account", "The account cannot sign in at all", "ruled-out", ["The account is enabled" + (f" and the invitation was accepted ({p['inviteChanged'][:10]})." if guest and p["inviteState"] == "Accepted" else ".")],
            [f"{p['type'] or 'Account'} {p['upn']}, created {p['created'][:10]}"])

    # sign-in blocked by policy or errors
    if s["relevant"] == 0:
        add("no-attempts", f"The sign-in never reached this tenant for {label}", "likely",
            [f"No sign-ins for {label} were recorded for this account in {evidence['days']} days.", "So nothing in this tenant can have blocked it: the person is probably signing in to the wrong organisation, or the request fails before it gets here.",
             "Their last sign-in of any kind here was " + (p["lastSignIn"][:10] or "never") + "."],
            [f"{s['total']} sign-in events of any kind in {evidence['days']} days"],
            ["Ask them exactly which address they type and what the sign-in page says.", "Give them the tenant link for the app so the sign-in starts in this tenant."])
    elif s["blocking"]:
        top = s["blockingEvents"][0]
        meaning = CODES.get(top["err"], ("", "", ""))
        add("blocked", f"Sign-in is being rejected ({label})", "confirmed",
            [f"{s['blocking']} sign-in(s) for {label} failed with a blocking error; the latest was {top['t'][:16].replace('T', ' ')} UTC.", meaning[0] or f"Error {top['err']}: {top['reason']}"],
            [f"Error {e['err']} on {e['app']} -> {e['resource']}" + (f" (policy: {', '.join(e['policies'])})" if e["policies"] else "") for e in s["blockingEvents"]],
            [meaning[2] or "Open the sign-in in Entra, Sign-in logs, and read the failure reason and the Conditional Access tab."])
    else:
        add("blocked", f"Sign-in is being rejected ({label})", "ruled-out",
            [f"{s['ok']} of {s['relevant']} recent sign-in events for {label} succeeded, the latest at {s['lastOk'][:16].replace('T', ' ')} UTC." + (f" {s['failed']} did not succeed, but none was a rejection by policy or by the account (see the sign-in prompts below)." if s["failed"] else ""),
             "No conditional access failure or blocking error was recorded."],
            [f"{s['ok']} succeeded, {s['failed']} interrupted, {s['caFailures']} conditional access failures"])

    # signed out again and again: the refresh token ends (sign-in frequency) and the person has to sign in by hand
    ra = s["reauth"]
    if ra["count"]:
        mean = CODES.get(ra["codes"][0], ("", "", ""))[0]
        why = [f"{ra['count']} background token request(s) for {label} were refused with error {', '.join(str(c) for c in ra['codes'])} ({mean}) and the person then had to sign in again by hand; the latest was {ra['latest'][:16].replace('T', ' ')} UTC."]
        if ra["longestMinutes"] is not None:
            why.append(f"Service came back only after more than 30 minutes {ra['over30']} time(s); the longest wait was {ra['longestMinutes'] // 60} h {ra['longestMinutes'] % 60} min. A meeting that starts in that time is missed.")
        if ra["stillOut"]:
            why.append(f"{ra['stillOut']} request(s) have not been followed by a success at all.")
        if s["quietDays"]:
            why.append("Activity was far below this account's normal level on " + ", ".join(d[5:] for d in s["quietDays"]) + ".")
        add("reauth", f"{label} keeps asking the person to sign in again", "confirmed" if ra["stillOut"] else "likely", why,
            [f"{ra['count']} x {', '.join(str(c) for c in ra['codes'])}, {ra['over30']} longer than 30 minutes"],
            ["Have them fully sign out of Teams and every browser session, then sign in once to the desktop app and wait for chats to load.",
             "If the re-sign-in prompt appears behind another window or never completes, use a clean Edge profile that has only the guest account in it.",
             "Check the conditional access sign-in frequency setting that applies to guests (Entra admin center, Conditional Access, session controls): a short frequency for guests causes this, most painfully for cross-cloud guests."])
    silent = s["silentHours"]
    if silent is not None and silent > 24:
        add("silent", "Nothing from this account has reached the tenant recently", "likely",
            [f"The newest sign-in event of any kind is {silent // 24} day(s) old ({s['newest'][:16].replace('T', ' ')} UTC).",
             "If the person tried today, the attempt never reached this tenant's sign-in log: it stopped before authentication (the other cloud's login page, blocked cookies, the wrong tenant or a proxy), or the log is behind (it can lag up to about two hours)."],
            [f"{silent} hours since the newest event"],
            ["Ask the person to try once more while you watch: run this triage again straight after and see whether a new event appears.", "If still nothing appears, the failure is before Entra: use a clean Edge profile and the tenant link, and look at the browser's network log."])

    # the usual step, 50158
    n158 = sum(1 for e in evidence["events"] if e["err"] == 50158)
    if n158:
        loose = sum(1 for e in evidence["events"] if e["err"] == 50158 and not _followed(e, evidence["events"]))
        add("external-challenge", "Error 50158 in the sign-in log", "likely" if loose else "ruled-out",
            [f"{n158} sign-in(s) show 50158 ({CODES[50158][0]})", CODES[50158][2]], [f"{n158} x 50158, {n158 - loose} followed by a success within 90 seconds, {loose} not"],
            ["Nothing to fix when each is followed by a success." if not loose else "Some were not followed by a success: the home organisation's MFA step may be failing, so ask their administrator."])

    # a guest from another Microsoft cloud
    if guest and cloud:
        sev = "likely" if ({"never-loads", "switch", "guest", "tenant-error", "intermittent", "gcch", "signin"} & sym) else "unverified"
        add("cross-cloud", "A guest whose home organisation is in another Microsoft cloud", sev,
            [f"Their identity comes from {cloud}, not the commercial cloud this tenant is in.", "Cross-cloud guests can sign in (B2B collaboration between clouds is supported) but sign-in goes through the other cloud's login service, so browser cookie, cache and account-switching problems are more common, and some apps behave differently."],
            [f"Federated identity issuer: {p['homeIssuer']}"],
            ["Open the resource with this tenant's own address so the sign-in starts here: a SharePoint or OneNote link on this tenant's SharePoint domain, or https://teams.microsoft.com/?tenantId=<this tenant id> for Teams. From a general sign-in page, choose Sign-in options, then Sign in to an organization, and type this organisation's name (Microsoft documents both for cross-cloud guests).", "Use a separate Edge profile for this account, so the home (Government) account and the guest account are never signed in in the same browser.",
             "Check the guest's mail address here equals their UPN at home: Microsoft builds the sign-in hint from the mail attribute for cross-cloud guests, and a mismatch causes extra prompts or failed sign-in." + (f" Here it is {p['mail']}." if p["mail"] else "")])

    # token is fine but the app will not load
    if "intermittent" in sym and ({"signin", "tenant-error"} & sym):
        add("session-conflict", "The browser's sign-in for this tenant keeps being replaced or expiring", "likely",
            ["The resource opens and the folders show, then later asks to sign in again or shows a tenant error. That is the pattern of a session that works until something replaces it: the person has sessions for more than one organisation in the same browser, or a short sign-in lifetime ends it.",
             "A guest holds a separate sign-in for each organisation, and links that do not name the tenant make the browser guess which one to use; on a guess it gets wrong, a tenant error or a sign-in prompt appears."] +
            (["Private windows are blocked for this person, which removes the usual way of keeping the sessions apart."] if re.search(r"incognito|in-?private|private (?:window|tab)", parsed.get("raw", ""), re.I) else []),
            [f"{s['total']} sign-in events of any kind in {evidence['days']} days"],
            ["Give them links that name the tenant (the full SharePoint address on this tenant's domain) and have them open the notebook from that link, not from a bookmark made on another organisation's site.", "Use one dedicated Edge profile for this tenant only (profiles are usually still allowed when private windows are not), and sign in to nothing else in it.",
             "Allow cookies for [*.]sharepoint.com, [*.]microsoftonline.com and [*.]microsoftonline.us in that profile, and clear the site data once.", "Ask for the exact wording and the AADSTS code on the tenant error: it names the cause directly."])
    if "many" in sym:
        add("partner-wide", "Something that applies to the whole partner organisation", "likely" if cloud else "unverified",
            ["Several people from the same group report it, so a setting that covers all of them is more likely than one person's browser.", "For guests from another organisation the settings that do this are cross-tenant access (inbound B2B collaboration and whether our tenant trusts their MFA), conditional access policies that include guests, and the sign-in frequency those policies set."],
            ["Reported by more than one person"],
            ["Run this triage for a second affected person: the same errors for both point to a shared setting, different ones to their devices.", "Review the cross-tenant access settings for the partner and the conditional access policies that include guests (see what could not be checked)."])

    # token is fine but the app will not load
    if s["relevant"] and not s["blocking"] and ({"never-loads", "switch", "missing"} & sym):
        recent_ok = s["lastOk"]
        stale = s["silentHours"] is not None and s["silentHours"] > 24
        add("client-side", f"Sign-in works but {label} does not load for the person (browser or app)", "unverified" if stale else "likely",
            [f"Earlier tokens for {label} were issued successfully ({s['ok']} events, latest {recent_ok[:16].replace('T', ' ')} UTC), so the service accepts the account." + (" Nothing newer is recorded, so this cannot be confirmed for the attempt that was reported." if stale else ""),
             "When a page never loads after a successful sign-in, the usual causes are on the person's device: stale site data, blocked third-party cookies, or two accounts signed in to the same browser session."] +
            ([f"The background token refreshes from the Teams app came from {s['browsers'][0]['name']}, which is a working client."] if products == ["teams"] and s["browsers"] and not s["interactiveFailed"] and s["ok"] > s["interactiveOk"] else []),
            [f"{s['interactiveOk']} interactive and {s['ok'] - s['interactiveOk']} background successes"] + [f"Seen from: {b['name']} ({b['count']})" for b in s["browsers"][:3]],
            ["Try the web client in a new InPrivate window, going straight to the tenant link, after signing out of every account.", "In Edge, allow third-party cookies for [*.]microsoftonline.com, [*.]microsoftonline.us, [*.]teams.microsoft.com and [*.]cloud.microsoft, then clear the site data for them.",
             "Use a separate Edge profile for this account.", "If the desktop app works, use it for meetings while the web problem is fixed.", "If it still fails, capture the browser's network log (F12, Network, Preserve log) while it hangs and look for the failing request."])

    # access to the thing itself
    if "Teams" in label and guest:
        if grp["teams"]:
            add("team-membership", "The guest is not a member of any team", "ruled-out", [f"Member of {len(grp['teams'])} team(s): {', '.join(grp['teams'][:5])}."], [f"{grp['count']} groups, {len(grp['teams'])} teams"])
        elif "Groups and teams" not in denied:
            add("team-membership", "The guest is not a member of any team", "likely", ["The account belongs to no team in this tenant, so Teams has nothing to show after it loads."], [f"{grp['count']} groups, 0 teams"],
                ["Add the guest to the team or channel they need, or send them a link to the meeting or channel."])
    if not guest and p["licences"] == 0 and products and not (set(products) <= {"powerbi"}):
        add("licence", "The person has no licence", "likely", ["No licence is assigned to this account, and members need one to use " + label + "."], ["0 licences"], ["Assign the licence (or add them to the licensing group)."])

    # what could not be checked
    not_checked = []
    if "Conditional access policies" in denied:
        not_checked.append({"what": "Conditional access policies", "why": "The app is not allowed to read them (needs Policy.Read.All).", "how": "Entra admin center, Protection, Conditional Access: look for policies that include guests or the app, or use What If with this account."})
    if "Cross-tenant access settings" in denied:
        not_checked.append({"what": "Cross-tenant access settings", "why": "The app is not allowed to read them (needs Policy.Read.All).", "how": "Entra admin center, External Identities, Cross-tenant access settings: the organisation's inbound B2B collaboration must allow this user and the app" + (", and Microsoft cloud settings must enable the other cloud." if cloud else ".")})
    if "SharePoint" in label:
        not_checked.append({"what": "SharePoint external sharing and the notebook's permissions", "why": "Site and library sharing settings are not readable with the app's permissions.", "how": "SharePoint admin center, Policies, Sharing: check guests are allowed and the site's sharing level; on the site, check the guest (or a group holding them) has access to the library the notebook is in."})
    if "Teams" in label:
        not_checked.append({"what": "Teams guest access and meeting settings", "why": "Teams admin settings are not readable with the app's permissions.", "how": "Teams admin center, Users, Guest access: guest access must be on, and the meeting policy must allow guests to join."})
    for r in evidence["reads"]:
        if r["state"] == "error":
            not_checked.append({"what": r["name"], "why": r.get("detail", "The read failed."), "how": "Run the triage again."})
    ask = ["What exactly is on the screen, and does it ever load if they wait several minutes?", "Which address do they type to sign in, and does it equal the mail address shown here (" + (p["mail"] or "n/a") + ")?"]
    if "Teams" in label:
        ask += ["Does the Teams desktop app work for the same account?", "Which browser and profile do they use, and is their home account signed in to the same browser?"]
    if {"tenant-error", "signin"} & sym:
        ask += ["What is the exact wording of the error, with its AADSTS code and the request or correlation id at the bottom of the page? That finds the exact sign-in in the log."]
    if "many" in sym:
        ask += ["Who else is affected (names or addresses)? Run the triage for one more of them and compare."]
    out.sort(key=lambda h: -WEIGHT[h["verdict"]])
    return {"hypotheses": out, "summary": s, "notChecked": not_checked, "ask": ask}


# ------------------------------------------------------------------ an issue with a system or environment, not a person

SERVICE_WORDS = {"teams": r"teams", "outlook": r"exchange|outlook", "sharepoint": r"sharepoint|onedrive", "powerbi": r"power bi", "powerapps": r"power apps|power platform",
                 "powerautomate": r"power automate|power platform|\bflow\b", "copilot": r"copilot", "dynamics": r"dynamics|dataverse"}
HEALTHY_ENV = {"", "ready", "running", "notspecified"}
NOISE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|\d+", re.I)


def service_health(tok, fetch=get_json):
    """Microsoft's open service issues for the tenant (Graph serviceAnnouncement; needs ServiceHealth.Read.All, unverified here). Never raises: a refusal is reported as not checked."""
    url = f"{HOSTS['graph']}/v1.0/admin/serviceAnnouncement/issues?$filter=" + urllib.parse.quote("isResolved eq false") + "&$top=100"
    try:
        items = fetch(url, tok).get("value", [])
    except ApiError as e:
        return {"issues": None, "read": {"name": "Microsoft service health", "state": "forbidden" if e.status in (401, 403) else "error", "detail": str(e)[:140]}}
    issues = [{"id": i.get("id") or "", "title": (i.get("title") or "")[:160], "service": i.get("service") or "", "status": i.get("status") or "", "classification": i.get("classification") or "",
               "start": i.get("startDateTime") or "", "impact": (i.get("impactDescription") or "")[:300]} for i in items]
    return {"issues": issues, "read": {"name": "Microsoft service health", "state": "ok"}}


def _frequency(sc):
    f = (sc or {}).get("signInFrequency") or {}
    if not f.get("isEnabled"):
        return ""
    if f.get("frequencyInterval") == "everyTime":
        return "every time"
    return f"every {f.get('value')} {f.get('type')}" if f.get("value") else ""


def normalise_policy(p):
    """One conditional access policy cut to what matters for a guest who keeps being asked to sign in again. Pure."""
    cond = p.get("conditions") or {}
    u, apps = cond.get("users") or {}, cond.get("applications") or {}
    inc, g = u.get("includeUsers") or [], u.get("includeGuestsOrExternalUsers") or {}
    sc, gc = p.get("sessionControls") or {}, p.get("grantControls") or {}
    inc_apps = apps.get("includeApplications") or []
    return {"id": p.get("id") or "", "name": p.get("displayName") or "", "state": p.get("state") or "", "guests": bool(g) or "GuestsOrExternalUsers" in inc or "All" in inc,
            "guestTypes": str(g.get("guestOrExternalUserTypes") or ""), "excludesGuests": bool(u.get("excludeGuestsOrExternalUsers")),
            "apps": "All applications" if "All" in inc_apps else (f"{len(inc_apps)} application(s)" if inc_apps else "Other targets"),
            "grant": list(gc.get("builtInControls") or []), "signInFrequency": _frequency(sc),
            "frequencyScope": (sc.get("signInFrequency") or {}).get("authenticationType") or "" if _frequency(sc) else "",
            "persistentBrowser": (sc.get("persistentBrowser") or {}).get("mode") or "" if (sc.get("persistentBrowser") or {}).get("isEnabled") else "", "modified": (p.get("modifiedDateTime") or "")[:10]}


def read_policies(tok, fetch=get_json):
    """The conditional access policies (Graph, Policy.Read.All). Never raises: a refusal is reported as not checked."""
    try:
        items = fetch(f"{HOSTS['graph']}/v1.0/identity/conditionalAccess/policies", tok).get("value", [])
    except ApiError as e:
        return {"policies": None, "read": {"name": "Conditional access policies (full)", "state": "forbidden" if e.status in (401, 403) else "error", "detail": str(e)[:140]}}
    return {"policies": [normalise_policy(p) for p in items], "read": {"name": "Conditional access policies (full)", "state": "ok"}}


def wants_guest_auth(parsed):
    """True when the report is about guests, conditional access, being asked to sign in again or sessions timing out."""
    sym = set(parsed.get("symptoms") or [])
    return bool({"reauth", "ca", "idle"} & sym or ("guest" in sym and {"signin", "mfa", "denied", "never-loads", "intermittent", "switch", "missing", "tenant-error"} & sym))


PLATFORM_WORDS = re.compile(r"\bflows?\b|power ?automate|power ?apps?|canvas app|model-driven|connectors?|connections?\b|environments?\b|\bdlp\b|data (?:loss|polic)|dataverse|suspended|automations?\b|run history|\bsolutions?\b", re.I)


def read_idle(tok, fetch=get_json):
    """SharePoint's idle session sign-out setting (Graph admin/sharepoint/settings; needs SharePointTenantSettings.Read.All, unverified here). Never raises: a refusal is reported as not checked."""
    try:
        j = fetch(f"{HOSTS['graph']}/v1.0/admin/sharepoint/settings", tok)
    except ApiError as e:
        return {"idle": None, "read": {"name": "SharePoint idle session sign-out", "state": "forbidden" if e.status in (401, 403) else "error", "detail": str(e)[:140]}}
    i = j.get("idleSessionSignOut") or {}
    return {"idle": {"enabled": bool(i.get("isEnabled")), "warnMinutes": round((i.get("warnAfterInSeconds") or 0) / 60), "signOutMinutes": round((i.get("signOutAfterInSeconds") or 0) / 60)},
            "read": {"name": "SharePoint idle session sign-out", "state": "ok"}}


def _named(low, name):
    n = (name or "").strip().lower()
    return len(n) >= 4 and n in low


def targets(text, platform):
    """The environments, flows, apps and connectors a report names (by name, id, or 'default environment'). Pure."""
    low = (text or "").lower()
    flat = re.sub(r"[^a-z0-9]", "", low)
    envs = [e for e in platform.get("environments") or [] if _named(low, e["name"]) or (e["id"] or "").lower() in low or (e.get("isDefault") and "default environment" in low)]
    flows = [f for f in platform.get("flows") or [] if _named(low, f["name"]) or (f["id"] or "").lower() in low]
    apps = [a for a in platform.get("apps") or [] if _named(low, a["name"]) or (a["id"] or "").lower() in low]
    stems = {}
    for x in ((platform.get("connections") or []) + (platform.get("flows") or []) + (platform.get("apps") or [])) if re.search(r"flow|connector|connection|automate|power ?apps?|\bapp\b|automation|environment", low) else []:
        for c in ([x["connector"]] if x.get("connector") else x.get("connectors") or []):
            stem = re.sub(r"(online|v\d+)$", "", c.replace("shared_", "").lower())
            if len(stem) >= 5 and stem in flat:
                stems[c] = stem
    return {"environments": envs[:5], "flows": flows[:5], "apps": apps[:5], "connectors": sorted(stems)[:5]}


def _error_key(msg):
    return re.sub(r"\s+", " ", NOISE.sub("#", msg or "")).strip()[:80]


def _span(h):
    return f"{h:g} h" if h < 48 else f"{h / 24:.1f} days"


def add_guest_auth(add, ga, plist, related=False):
    """The cause and the evidence for guests being made to sign in again, from the collected sign-in frequency refusals. With `related` the report was about something else (idle timeouts), so this is only the nearest evidence. Pure."""
    g, rep = ga["gap"], ga["repeat"]
    why = (["The report is about idle timeouts. The sign-in log does not record idle timeouts as such; the nearest thing it records is guests refused for sign-in frequency, below."] if related else [])
    why += [f"In the last {ga['days']} days {ga['people']} guest(s) were refused {ga['events']:,} times with error 70043 or 70044. The sign-in log words both as an expired token or session \"due to sign-in frequency checks by conditional access\".",
           f"That is {ga['episodes']:,} separate forced sign-ins (refusals within 30 minutes of each other count as one). {rep['threeDays']} guest(s) were hit on 3 or more different days and {rep['sevenDays']} on 7 or more."]
    if g["medianH"] is not None:
        why.append(f"The time between one forced sign-in and the next is {_span(g['medianH'])} in the middle (half of the gaps are between {_span(g['p25H'])} and {_span(g['p75H'])}), "
                   + (f"close to a {g['likelyIntervalH']}-hour sign-in frequency. " if g["likelyIntervalH"] else "which is too spread out to be one simple interval, so more than one control or different app behaviour is probably involved. ") + "This is an estimate from the log, not the policy's setting.")
    if ga["byApp"] and ga["events"] and ga["byApp"][0]["events"] / ga["events"] >= 0.5:
        a = ga["byApp"][0]
        why.append(f"{a['name']} accounts for {round(100 * a['events'] / ga['events'])}% of the refusals, {a['people']} guest(s).")
    if rep["topTenthShare"] >= 0.3:
        why.append(f"The most affected tenth of the guests account for {round(100 * rep['topTenthShare'])}% of all refusals.")
    peak = max(ga["perDay"], key=lambda d: d["events"]) if ga["perDay"] else None
    ev = [f"{c['events']:,} x {c['code']} for {c['people']} guest(s)" for c in ga["byCode"]]
    if peak:
        ev.append(f"Busiest day {peak['date']}: {peak['events']:,} refusals, {peak['people']} guest(s)")
    ev += [f"{p['name'] or p['upn']}: {p['episodes']} forced sign-ins on {p['days']} day(s)" for p in ga["list"][:5]]
    ev += [f"{h['name']}: {h['people']} guest(s), {h['events']:,} refusals" for h in ga["byHome"][:3]]
    fix = ["Find the conditional access policy that includes guests and sets Session, Sign-in frequency (Entra admin center, Protection, Conditional Access). The counts and the list of affected guests on this page are the evidence for changing it.",
           "If the interval is shorter than guests' normal working pattern, lengthen it" + (f" (the log suggests about {g['likelyIntervalH']} hours now)." if g["likelyIntervalH"] else "."),
           "Or narrow the policy: exclude guests of partner organisations you already trust, or apply the frequency only to the sensitive applications, so background refreshes (Teams) are not interrupted.",
           "In cross-tenant access settings, check that inbound trust of the partner's MFA claims is on, so their own MFA satisfies the requirement.",
           "Run this triage again after the change: the refusals per day should fall."]
    add("guest-reauth", "The nearest evidence in the sign-in log: guests refused for sign-in frequency" if related else "Guests are being made to sign in again by a conditional access sign-in frequency check", "unverified" if related else "confirmed", why, ev, fix)
    if len(ga["byHome"]) >= 1 and ga["people"] >= 3 and ga["byHome"][0]["people"] / ga["people"] >= 0.4 and len(ga["byHome"]) > 1:
        h = ga["byHome"][0]
        add("partner-concentration", f"{h['name']} guests are a large share of those affected", "unverified", [f"{h['people']} of the {ga['people']} affected guests come from {h['name']}."], [f"{h['people']} guest(s), {h['events']:,} refusals"],
            ["Check the cross-tenant access settings for that organisation (trust of MFA and device claims) and whether a policy targets its users specifically."])


def add_policy(add, plist):
    active = [p for p in plist if p["state"] == "enabled" and p["guests"]]
    withf = [p for p in active if p["signInFrequency"]]
    if withf:
        add("ca-policy", "The conditional access policy that sets the guests' sign-in frequency", "confirmed",
            [f"'{p['name']}' includes guests and requires sign-in {p['signInFrequency']}" + (f" ({p['frequencyScope']})" if p["frequencyScope"] else "") + f" for {p['apps']}" + (f", grant: {', '.join(p['grant'])}" if p["grant"] else "") + (f". Last changed {p['modified']}." if p["modified"] else ".") for p in withf[:5]],
            [f"{len(plist)} policies read, {len(active)} enabled and including guests, {len(withf)} with a sign-in frequency"],
            [f"Entra admin center, Protection, Conditional Access, '{withf[0]['name']}': Session, Sign-in frequency. Lengthen the interval, or exclude the guests or applications that should not be asked so often."])
    else:
        add("ca-policy", "The conditional access policy that sets the guests' sign-in frequency", "unverified",
            [f"{len(plist)} policies were read, {len(active)} enabled and including guests, but none sets a sign-in frequency.", "The log still reports sign-in frequency refusals, so look at report-only policies, policies that target guests by home organisation, and the partner's own tenant."],
            [f"{len(plist)} policies read"], ["Check the policies that are report-only or target guests by type in Entra admin center, Conditional Access."])


def system_diagnose(parsed, data, status, health, now=None, person=False, policies=None, idle=None):
    """Ranked likely causes for an issue with a system, an environment, a flow, an app or a connector, from what Platform Manager already collected plus Microsoft's service health. Pure.

    With `person` (the report is about someone) the tenant-wide checks are left out unless the report names a platform item or product; Microsoft's own incident check always stays.
    """
    now = now or datetime.now(timezone.utc)
    plat = data.get("platform") or {}
    products, sym = parsed.get("products") or [], set(parsed.get("symptoms") or [])
    low = (parsed.get("raw") or "").lower()
    tg = targets(parsed.get("raw") or "", plat)
    scope_env = {e["id"] for e in tg["environments"]}
    named_flows = {f["id"] for f in tg["flows"]}
    inside = lambda x: not scope_env or x.get("env") in scope_env  # noqa: E731
    envs, flows, apps, conns = (plat.get(k) or [] for k in ("environments", "flows", "apps", "connections"))
    flows_s = [f for f in flows if inside(f)]
    conns_s = [c for c in conns if inside(c)]
    wants = wants_guest_auth(parsed)
    flowish = bool({"powerautomate", "powerapps", "dynamics"} & set(products)) or any(tg.values()) or bool(PLATFORM_WORDS.search(low))
    out = []

    def add(id_, title, verdict, why, ev=(), fix=()):
        out.append({"id": id_, "title": title, "verdict": verdict, "why": list(why), "evidence": list(ev), "fix": list(fix)})

    # Microsoft's own report of an incident
    issues = health.get("issues")
    if issues is not None and (products or not (person or wants)):
        hit = [i for i in issues if any(re.search(SERVICE_WORDS[p], (i["service"] + " " + i["title"]).lower()) for p in products)] if products else issues
        label = ", ".join(PRODUCTS[p]["label"] for p in products) or "any service"
        if hit:
            add("incident", f"Microsoft reports an open service issue for {label}", "likely" if products else "unverified",
                [f"{len(hit)} open issue(s): " + "; ".join(f"{i['id']} {i['title']}" for i in hit[:3]) + ("." if len(hit) <= 3 else f" and {len(hit) - 3} more."), *[i["impact"] for i in hit[:2] if i["impact"]]],
                [f"{i['id']}: {i['service']}, {i['status']}, since {i['start'][:16].replace('T', ' ')} UTC" for i in hit[:5]],
                ["Open the Microsoft 365 admin center, Health, Service health, and read the issue's latest update before changing anything.", "If the timing matches, tell the reporter it is a Microsoft issue and wait for the update."])
        else:
            add("incident", f"Microsoft reports an open service issue for {label}", "ruled-out", [f"No open service issue was found for {label} ({len(issues)} open for the tenant in total)."], [f"{len(issues)} open issues overall"])

    # an environment that is not healthy
    bad_env = [e for e in envs if inside(e) and (e.get("state") or "").lower() not in HEALTHY_ENV] if flowish else []
    if bad_env:
        add("environment-state", "An environment is not in a normal state", "confirmed" if scope_env else "likely",
            [f"{e['name']} is in the state '{e['state']}'." for e in bad_env[:5]], [f"{len(bad_env)} environment(s) not Ready"],
            ["Open the Power Platform admin center, Environments, and read the environment's state and the operations history; a disabled, locked or restoring environment stops its apps and flows."])
    elif tg["environments"]:
        add("environment-state", "An environment is not in a normal state", "ruled-out", [f"{e['name']} is {e['state'] or 'Ready'}." for e in tg["environments"]], [f"{len(tg['environments'])} named environment(s) Ready"])

    # flows named in the report
    for f in tg["flows"]:
        err = f.get("lastError") or ""
        bits = [f"State: {f['state']}" + (f" ({f['suspensionReason']})" if f.get("suspensionReason") else "") + "."]
        if f.get("failed28"):
            bits.append(f"{f['failed28']}{'+' if f.get('failed28Capped') else ''} failed run(s) in 28 days, the latest {str(f.get('lastFailed') or '')[:16].replace('T', ' ')} UTC.")
        if err:
            bits.append("Latest error: " + err)
        if f.get("ownerState") in ("disabled", "missing"):
            bits.append("Its owner's account is " + f["ownerState"] + ".")
        modified = str(f.get("modified") or "")[:10]
        if modified and (now.date() - datetime.fromisoformat(modified).date()).days <= 3:
            bits.append(f"It was changed on {modified}, very recently.")
        broken = f["state"] == "Suspended" or f.get("failed28") or f.get("ownerState") in ("disabled", "missing")
        add("flow-" + str(f["id"])[:8], f"The flow '{f['name']}' is not healthy" if broken else f"The flow '{f['name']}' looks healthy", "confirmed" if broken else ("ruled-out" if f.get("runHealth") == "No failures" else "unverified"),
            bits, [f"{f['envName']}, {f['state']}, run health: {f.get('runHealth') or 'not read'}"],
            ["Open the flow's run history in Power Automate and read the failing action's error.", "Resubmit a failed run after fixing the cause." if f.get("failed28") else "Turn the flow on once the reason is fixed." if f["state"] == "Suspended" else "Nothing to fix from the data collected."] if broken else [])

    # suspended flows
    susp = [f for f in flows_s if f["state"] == "Suspended" and f["id"] not in named_flows]
    if flowish and susp:
        why = [f"{len(susp)} flow(s) are suspended" + (f" in {', '.join(e['name'] for e in tg['environments'])}" if scope_env else "") + "."]
        for reason, n in Counter(f.get("suspensionReason") or "No reason given" for f in susp).most_common(4):
            why.append(f"{n} suspended for: {reason}.")
        add("suspended", "Flows have been switched off by the service", "likely", why, [f"{f['name']} ({f['envName']})" for f in susp[:6]],
            ["Open each flow, read the banner that says why it stopped (a connection that needs signing in again, a licence, a policy), fix it and turn the flow on."])

    # failing flows, and whether one error is shared
    failing = sorted((f for f in flows_s if (f.get("failed28") or 0) > 0 and f["id"] not in named_flows), key=lambda f: -f["failed28"])
    if flowish and failing:
        groups = Counter(_error_key(f.get("lastError")) for f in failing if f.get("lastError"))
        shared = [(k, n) for k, n in groups.most_common(3) if n >= 2 and k]
        if shared:
            k, n = shared[0]
            add("shared-error", f"{n} flows fail with the same error", "likely", [f"The error reads: {k}", "Several flows breaking the same way points at one shared cause (a connection, a service, a setting) rather than at the flows."],
                [f"{f['name']} ({f['envName']}), {f['failed28']} failed" for f in failing if _error_key(f.get("lastError")) == k][:6],
                ["Fix the shared cause once (usually the connection the flows use), then resubmit the failed runs."])
        add("failing", "Flows have failed runs", "likely" if scope_env or not shared else "unverified", [f"{len(failing)} flow(s) had failed runs in the last 28 days; the worst is '{failing[0]['name']}' with {failing[0]['failed28']}."],
            [f"{f['name']} ({f['envName']}): {f['failed28']}{'+' if f.get('failed28Capped') else ''} failed, latest {str(f.get('lastFailed') or '')[:10]}" for f in failing[:6]],
            ["Open the failing flows' run history, newest first, and read the action that failed."])
    unread = sum(1 for f in flows_s if f.get("runHealth") == "Not checked" and f["state"] in ("Started", "Suspended"))
    perday = (data.get("dataverse") or {}).get("perDay") or []
    if len(perday) >= 3:
        *before, last = perday[-8:]
        avg = sum(d["failed"] for d in before) / len(before) if before else 0
        if last["failed"] >= 10 and last["failed"] >= 2 * max(avg, 1):
            add("failure-spike", "Failed runs jumped recently", "likely", [f"On {last['date']} there were {last['failed']} failed runs in Dataverse, against about {avg:.0f} a day before."], [f"{last['failed']} failed of {last['runs']} runs on {last['date']}"],
                ["Look at what changed that day: a deployment, a connection that expired, a Microsoft incident."])

    # connections that are broken
    wanted = set(tg["connectors"])
    bad_conn = [c for c in conns_s if c["status"] == "Error" and (not wanted or c["connector"] in wanted)]
    if (flowish or wanted) and bad_conn:
        by = Counter((c["connector"], c["errorKind"] or "other") for c in bad_conn)
        why, fix = [], []
        for (con, kind), n in by.most_common(4):
            users = sum(1 for f in flows_s if con in (f.get("connectors") or []) and f["state"] == "Started")
            why.append(f"{n} {con} connection(s) are in an error state" + (" (the sign-in expired from inactivity)" if kind == "inactive-token" else " (the sign-in is no longer authorised)" if kind == "unauthorized" else "") + f"; {users} running flow(s) use that connector.")
        if any(k == "inactive-token" for _, k in by):
            fix.append("The owner of each connection opens Power Automate, Data, Connections, and chooses Fix connection to sign in again.")
        fix.append("Where the owner has left, create a new connection with a service account and update the flows that used it.")
        add("connections", "Connections the flows depend on are broken", "confirmed" if wanted else "likely", why, [f"{c['connector']} in {c['envName']}, created by {c['createdBy'] or 'unknown'}" for c in bad_conn[:6]], fix)
    elif wanted and conns_s:
        add("connections", "Connections the flows depend on are broken", "ruled-out", ["No connection for " + ", ".join(sorted(wanted)) + " is in an error state."], [])

    # flows whose owner is gone
    orphan = [f for f in flows_s if f["state"] == "Started" and f.get("ownerState") in ("disabled", "missing") and f["id"] not in named_flows]
    if flowish and orphan:
        also = [f for f in orphan if (f.get("failed28") or 0) > 0]
        add("owners-gone", "Running flows belong to people who have left", "likely" if also else "unverified",
            [f"{len(orphan)} running flow(s) have an owner whose account is disabled or gone" + (f"; {len(also)} of them are failing." if also else ".")], [f"{f['name']} ({f['envName']})" for f in (also or orphan)[:6]],
            ["Add an owner to each flow and move its connections to a service account: connections made by a departed person stop working."])

    # data loss prevention
    if flowish and ({"denied"} & sym or re.search(r"\bdlp\b|data loss|policy|blocked", low)):
        pols = []
        for p in plat.get("dlp") or []:
            ids, sc = set(p.get("environmentIds") or []), (p.get("scope") or "").lower()
            if (not scope_env) or ("except" in sc and not (ids & scope_env)) or ("only" in sc and ids & scope_env) or ("except" not in sc and "only" not in sc):
                pols.append(p)
        blocked = [p for p in pols if wanted & set((p.get("groups") or {}).get("Blocked", []))]
        if blocked:
            add("dlp", "A data policy blocks the connector", "likely", [f"'{p['name']}' lists {', '.join(sorted(wanted & set(p['groups']['Blocked'])))} as Blocked." for p in blocked[:3]], [f"{len(pols)} policies apply"],
                ["Power Platform admin center, Policies, Data policies: move the connector, or exempt the environment, after the owner of the policy agrees."])
        elif pols:
            add("dlp", "A data policy blocks the connector or mixes connectors", "unverified", [f"{len(pols)} data policy(ies) apply" + (" to the named environment." if scope_env else " in the tenant.") + " Platform Manager reads their connector groups, but not which pair of connectors a flow mixes."],
                [f"{p['name']} ({p.get('scope') or 'scope not read'})" for p in pols[:5]], ["Open the flow in Power Automate: a data policy violation is shown as a banner on the flow, with the two groups that clash."])

    population, plist, reads = None, None, [health["read"]]
    ga = data.get("guestauth")
    if wants:
        if policies:
            plist = policies.get("policies")
            reads.append(policies["read"])
        if ga and ga.get("events"):
            population = {**{k: v for k, v in ga.items() if k != "list"}, "list": ga["list"][:300], "listTotal": ga["people"]}
            gp = population["gap"]
            population["gap"] = {**gp, "likelyIntervalH": ppm_guestauth.nearest_interval(gp["medianH"], gp["p25H"], gp["p75H"])}
            add_guest_auth(add, population, plist, related=not ({"reauth", "ca", "guest"} & sym))
        elif ga:
            add("guest-reauth", "Guests being made to sign in again", "ruled-out", [f"No guest was refused for sign-in frequency in the {ga['days']} days read (70043 and 70044)."], ["0 events"])
        if plist is not None:
            add_policy(add, plist)
    if "idle" in sym:
        i = (idle or {}).get("idle")
        if i is not None:
            reads.append(idle["read"])
            add("idle-setting", "SharePoint and OneDrive idle session sign-out", "confirmed" if i["enabled"] else "ruled-out",
                [f"Idle session sign-out is on: people are warned after {i['warnMinutes']} minutes of no activity and signed out after {i['signOutMinutes']} minutes." if i["enabled"] else "Idle session sign-out is off for SharePoint and OneDrive."],
                [f"enabled={i['enabled']}, warn {i['warnMinutes']} min, sign out {i['signOutMinutes']} min"],
                ["SharePoint admin center, Policies, Access control, Idle session sign-out: change the minutes, or turn it off if it is not required."] if i["enabled"] else [])

    out.sort(key=lambda h: -WEIGHT[h["verdict"]])
    not_checked = []
    if wants and not ga:
        not_checked.append({"what": "Guest sign-in frequency evidence", "why": "The guestauth module has not collected anything yet.", "how": "Switch it on in modules.guestauth and run it from Data sources (a few minutes)."})
    if wants and plist is None:
        r = (policies or {}).get("read") or {}
        not_checked.append({"what": "The conditional access policies themselves", "why": ("The app is not allowed to read them: it needs the Graph application permission Policy.Read.All with admin consent. The sign-in log does not name the policy or its interval without it." if r.get("state") == "forbidden" else "The read failed: " + (r.get("detail") or "not attempted")),
                            "how": "Entra admin center, Protection, Conditional Access, Policies: open each policy that includes guests and read Session, Sign-in frequency."})
    if "idle" in sym and (idle or {}).get("idle") is None:
        r = (idle or {}).get("read") or {}
        not_checked.append({"what": "The idle timeout settings", "why": ("The app is not allowed to read SharePoint's idle session sign-out: it needs the Graph application permission SharePointTenantSettings.Read.All with admin consent." if r.get("state") == "forbidden" else "The read failed: " + (r.get("detail") or "not attempted")),
                            "how": "SharePoint admin center, Policies, Access control, Idle session sign-out. Outlook on the web has its own idle timeout (Exchange Online, Set-OrganizationConfig, the ActivityBasedAuthenticationTimeout settings), and Entra conditional access can end sessions too (Session, Sign-in frequency and Persistent browser session)."})
    if health.get("issues") is None and (products or not (person or wants)):
        r = health["read"]
        not_checked.append({"what": "Microsoft service health", "why": "The app is not allowed to read it (needs ServiceHealth.Read.All)." if r["state"] == "forbidden" else "The read failed: " + r.get("detail", ""), "how": "Microsoft 365 admin center, Health, Service health."})
    if not plat and flowish:
        not_checked.append({"what": "Power Platform inventory", "why": "The platform module has not collected anything yet.", "how": "Run it from Data sources."})
    if unread:
        not_checked.append({"what": "Run history", "why": f"{unread} running or suspended flow(s) in scope have no run history read yet.", "how": "Run the flow run history module from Data sources, then triage again."})
    for mid in ("platform", "dataverse", "flowhistory"):
        st = status.get(mid) or {}
        if st.get("enabled") and st.get("state") in ("error", "warn"):
            not_checked.append({"what": f"Collected {mid} data", "why": f"The last read ended as {st['state']}: {str(st.get('detail') or '')[:160]}", "how": "Open Data sources and read the message."})
    not_checked.append({"what": "Network, firewall and the user's device", "why": "Platform Manager does not see them.", "how": "If one site or one device is affected and the data above is healthy, test from another network or device."})
    stamp = max((s.get("lastSync") for s in status.values() if s.get("enabled") and s.get("lastSync")), default=None)
    perrun = (data.get("dataverse") or {}).get("perDay") or []
    summary = {"environments": len(envs), "environmentsNotReady": len([e for e in envs if (e.get("state") or "").lower() not in HEALTHY_ENV]), "flows": len(flows), "suspended": sum(1 for f in flows if f["state"] == "Suspended"),
               "failing": sum(1 for f in flows if (f.get("failed28") or 0) > 0), "apps": len(apps), "connectionsInError": sum(1 for c in conns if c["status"] == "Error"),
               "relevant": flowish, "incidents": None if issues is None else len(issues), "runs7d": sum(d["runs"] for d in perrun[-7:]), "failedRuns7d": sum(d["failed"] for d in perrun[-7:]), "dataAsOf": stamp}
    ask = ["Which environment, flow, app or site is affected, and since when?", "What changed just before it started: a deployment, a person leaving, a connection or licence change?", "Is it every user or some, and is it every environment or one?",
           "What is the exact error text, and the correlation or run id shown with it?"]
    named = [x["name"] for k in ("environments", "flows", "apps") for x in tg[k]] + tg["connectors"]
    return {"hypotheses": out, "summary": summary, "notChecked": not_checked, "ask": ask, "targets": named, "reads": reads, "population": population, "policies": plist}


# ------------------------------------------------------------------ the whole run

def _brief(c):
    return {k: c.get(k) for k in ("id", "displayName", "userPrincipalName", "mail", "userType", "companyName", "score", "for")}


def run(tok, text, user_id=None, fetch_people=find_people, gather_fn=gather, system_fn=None, known=()):
    """One triage for whatever was typed: every person it names (up to three), the platform items and products it mentions, Microsoft's service health and the guest sign-in evidence, merged into one ranked list.

    A name that matches several accounts never stops the triage: the rest is answered and the matches are offered as `candidates`. `known` are platform names (flows,
    environments) that look like a person's name but are not. `system_fn(parsed, has_person)` returns the system side.
    """
    parsed = parse(text)
    if known:
        keep = {k.lower() for k in known}
        parsed["names"] = [n for n in parsed["names"] if not any(n.lower() in k or k in n.lower() for k in keep)]
    note, chosen, unclear = "", [], []
    if user_id:
        chosen = [{"id": user_id}]
    else:
        looked = bool(parsed["emails"] or parsed["names"])
        cands = fetch_people(tok, parsed) if looked else []
        chosen, unclear = resolve(cands)
        if not system_fn and not chosen:
            return {"parsed": parsed, "candidates": [_brief(c) for c in cands[:8]], "state": "choose" if cands else "none"}
        if looked and not chosen and not unclear:
            note = "No account matching a name or address in the report was found, so only the systems were checked."
    out = {"parsed": parsed, "state": "done", "person": {}, "note": note, "groups": None, "days": None, "summary": None, "system": None, "targets": [], "reads": [], "hypotheses": [], "notChecked": [], "ask": [],
           "population": None, "policies": None, "candidates": [_brief(c) for g in unclear for c in g[:6]], "others": []}
    if chosen:
        with ThreadPoolExecutor(max_workers=len(chosen)) as ex:
            evs = list(ex.map(lambda c: gather_fn(tok, c["id"]), chosen))
        out.update(person=evs[0]["profile"], groups=evs[0]["groups"], reads=evs[0]["reads"], days=evs[0]["days"], **diagnose(evs[0], parsed))
        for ev in evs[1:]:
            d = diagnose(ev, parsed)
            out["others"].append({"person": ev["profile"], "summary": d["summary"], "reads": ev["reads"], "top": [{k: h[k] for k in ("id", "title", "verdict")} for h in d["hypotheses"] if h["verdict"] != "ruled-out"][:3]})
    if system_fn:
        s = system_fn(parsed, bool(chosen))
        out["hypotheses"] = sorted(out["hypotheses"] + s["hypotheses"], key=lambda h: -WEIGHT[h["verdict"]])
        out["notChecked"] += s["notChecked"]
        out["ask"] += [a for a in s["ask"] if a not in out["ask"]]
        out["reads"] += s["reads"]
        out["system"], out["targets"], out["population"], out["policies"] = s["summary"], s["targets"], s.get("population"), s.get("policies")
        if not chosen and not any(h["verdict"] != "ruled-out" for h in out["hypotheses"]):
            out["note"] = out["note"] or "Nothing Platform Manager collects points at a cause for this report. The checks that ran are listed below; anything the AI adds is general guidance, not evidence from this tenant."
    return out


DEMO_PERSON = {"id": "00000000-0000-4000-8000-0000000000b5", "displayName": "Brandon Schultz", "userPrincipalName": "Brandon.Schultz_partner.example#EXT#@demo.onmicrosoft.com", "mail": "Brandon.Schultz@partner.example",
               "userType": "Guest", "companyName": "Partner Co", "score": 0.93}


def demo_people(tok, parsed):
    """The demo directory has one person to find, so the page can be tried with no tenant connected."""
    words = " ".join(parsed["names"]).lower() + " " + " ".join(parsed["emails"])
    return [DEMO_PERSON] if any(w in words for w in ("brandon", "schultz", "shultz")) else []


def demo_gather(tok, user_id):
    now = datetime.now(timezone.utc)
    iso = lambda m: (now - timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    ev = lambda m, app, res, err=0, inter=False: {"t": iso(m), "app": app, "resource": res, "err": err, "reason": "", "interactive": inter, "ca": "success" if not err else "failure", "policies": [],  # noqa: E731
                                                 "browser": "Edge 157.0.0" if inter else "Edge 18.26200", "os": "Windows10", "managed": False, "compliant": True, "country": "US", "home": "48a9054c-0000-4000-8000-000000000001", "resourceTenant": "d560165e-0000-4000-8000-000000000002", "cross": ""}
    events = [ev(60 * i + 3, "Microsoft Teams", res) for i, res in enumerate(["Microsoft Teams Services", "Microsoft Graph", "IC3 Gateway", "Microsoft Teams Chat Aggregator"] * 6)]
    events += [ev(60 * 30, "Microsoft Teams Web Client", "Microsoft Teams Services", 0, True)]
    for d in range(1, 12):
        events += [ev(1440 * d, "Secret Server SSO", "Windows Azure Active Directory", 50158, True), ev(1440 * d - 1, "Secret Server SSO", "Windows Azure Active Directory", 0, True)]
    return {"profile": {"id": user_id or DEMO_PERSON["id"], "name": DEMO_PERSON["displayName"], "upn": DEMO_PERSON["userPrincipalName"], "mail": DEMO_PERSON["mail"], "type": "Guest", "enabled": True, "inviteState": "Accepted",
                        "inviteChanged": "2025-12-08T15:03:24Z", "created": "2025-12-06T18:36:54Z", "company": "Partner Co", "licences": 0, "homeIssuer": "ExternalAzureADGovernment", "lastSignIn": iso(1440), "lastSuccess": iso(60)},
            "groups": {"count": 3, "teams": ["B2B Collaboration (DEMO)"], "names": ["B2B Collaboration (DEMO)", "Dynamic Guests (DEMO)", "Partner guests (DEMO)"]},
            "events": sorted(events, key=lambda e: e["t"], reverse=True), "days": 30,
            "reads": [{"name": "Account", "state": "ok"}, {"name": "Groups and teams", "state": "ok"}, {"name": "Sign-ins (interactive)", "state": "ok"}, {"name": "Sign-ins (background)", "state": "ok"},
                      {"name": "Conditional access policies", "state": "forbidden", "detail": "HTTP 403"}, {"name": "Cross-tenant access settings", "state": "forbidden", "detail": "HTTP 403"}]}


def demo_policies():
    return {"policies": [normalise_policy({"id": "demo-1", "displayName": "DEMO: Guests need MFA and a fresh sign-in", "state": "enabled", "modifiedDateTime": "2026-06-01T00:00:00Z",
                                           "conditions": {"users": {"includeUsers": ["GuestsOrExternalUsers"], "includeGuestsOrExternalUsers": {"guestOrExternalUserTypes": "b2bCollaborationGuest"}}, "applications": {"includeApplications": ["All"]}},
                                           "grantControls": {"builtInControls": ["mfa"]}, "sessionControls": {"signInFrequency": {"isEnabled": True, "type": "hours", "value": 8, "frequencyInterval": "timeBased", "authenticationType": "primaryAndSecondaryAuthentication"}}})],
            "read": {"name": "Conditional access policies (full)", "state": "ok"}}


def demo_idle():
    return {"idle": {"enabled": True, "warnMinutes": 25, "signOutMinutes": 30}, "read": {"name": "SharePoint idle session sign-out", "state": "ok"}}


def demo_health():
    return {"issues": [{"id": "DEMO-PP1", "title": "Some Power Automate flows may be delayed (DEMO)", "service": "Power Automate", "status": "serviceDegradation", "classification": "advisory",
                        "start": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "impact": "Demo data: cloud flow triggers may start late."}], "read": {"name": "Microsoft service health", "state": "ok"}}


def redacted(result, kb=None):
    """The finding without anything that names the person (or who made a connection), for a model's reasoning step; `kb` are earlier cases with their notes."""
    name = (result.get("person") or {}).get("name") or "\0"
    scrub = lambda v: re.sub(r"[A-Za-z0-9._%+'#-]+@[A-Za-z0-9.-]+", "the user's address", re.sub(r"created by [^;,.]*", "created by a user", re.sub(re.escape(name), "the user", v))) if isinstance(v, str) else [scrub(i) for i in v] if isinstance(v, list) else v  # noqa: E731
    out = {"products": result["parsed"]["products"], "symptoms": result["parsed"]["symptoms"], "evidenceFound": any(x["verdict"] != "ruled-out" for x in result["hypotheses"]),
           "hypotheses": [{k: scrub(x[k]) for k in ("title", "verdict", "why", "evidence", "fix")} for x in result["hypotheses"][:8]], "notChecked": [n["what"] for n in result["notChecked"]]}
    if not (result["parsed"]["names"] or result["parsed"]["emails"]):  # a report that names nobody is safe to quote; one that does is not
        out["report"] = scrub((result["parsed"].get("raw") or "")[:600])
    if result.get("person"):
        out["accountType"] = result["person"].get("type")
        out["signIns"] = {k: result["summary"][k] for k in ("relevant", "ok", "failed", "stepped", "blocking", "caFailures")}
    if result.get("system") and result["system"].get("relevant"):
        out["platform"] = {k: v for k, v in result["system"].items() if k not in ("dataAsOf", "relevant")}
    for hyp in out["hypotheses"]:  # the affected guests' names are for the administrator, never the model
        hyp["evidence"] = [e for e in hyp["evidence"] if "forced sign-ins on" not in e]
    if result.get("population"):
        pop = result["population"]
        out["guestSignInFrequency"] = {k: pop[k] for k in ("days", "events", "episodes", "people", "gap", "repeat", "byApp", "byCode", "perDay")}
    if result.get("policies"):
        out["conditionalAccessPolicies"] = [{k: p[k] for k in ("name", "state", "guests", "signInFrequency", "apps", "grant")} for p in result["policies"][:20]]
    if kb:
        out["earlierCases"] = [{"cause": scrub(k.get("cause") or ""), "status": k.get("status"), "whatFixedIt": scrub((k.get("note") or "")[:400])} for k in kb[:5]]
    return out
