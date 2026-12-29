"""Azure Fabric capacities: whether each one is running, and the one change Platform Manager may make to them, pausing or resuming.

Reading needs the Reader role on the subscription. Pausing and resuming are off unless `fabricControl.enabled` is true in the configuration, work only on the
capacities named in `fabricControl.capacities` and only in the subscriptions named in `fabricControl.subscriptions`, are for administrators only, need the capacity's name typed to confirm, and are recorded in the audit trail.
They are two Azure Resource Manager actions (POST .../suspend and .../resume): the application's own Azure role has to allow them, and a custom role scoped to the
one resource group is enough. Nothing else about a capacity (its size, its administrators, its workspaces) is changed here.
"""
import re

from ppm_http import ApiError, HOSTS, paged, post_json

API = "2023-11-01"
ID_RE = re.compile(r"^/subscriptions/[0-9a-fA-F-]{36}/resourceGroups/[\w.()-]{1,90}/providers/Microsoft\.Fabric/capacities/[A-Za-z0-9]{3,63}$")
ON = {"active", "succeeded", "running"}
RG_RE = re.compile(r"^[\w.()-]{1,90}$")
OFF = {"paused", "suspended"}
CHANGING = {"pausing", "suspending", "resuming", "starting", "provisioning", "updating", "scaling", "preparing"}
ACTIONS = ("suspend", "resume")
ROLE_HINT = ("The application's Azure role does not allow this. Give it a role that includes Microsoft.Fabric/capacities/suspend/action and resume/action on that resource group "
             "(a custom role is enough), then try again.")


def phase(state):
    """on, off, changing or problem, from the state Azure reports."""
    s = str(state or "").lower()
    if s in ON:
        return "on"
    if s in OFF:
        return "off"
    if s in CHANGING:
        return "changing"
    return "problem" if s else "unknown"


def row(raw, allow, enabled, allow_subs=frozenset()):
    p = raw.get("properties") or {}
    rid = str(raw.get("id") or "")
    m = re.search(r"/subscriptions/([^/]+)/resourceGroups/([^/]+)/", rid, re.I)
    state = p.get("state") or p.get("provisioningState") or ""
    name = str(raw.get("name") or "")
    sub = m.group(1).lower() if m else ""
    return {"id": rid, "name": name, "sub": sub, "rg": m.group(2) if m else "", "location": raw.get("location") or "",
            "sku": str((raw.get("sku") or {}).get("name") or ""), "state": str(state), "phase": phase(state),
            "control": bool(enabled and name.lower() in allow and sub in allow_subs and ID_RE.match(rid))}


def allowed_subscriptions(cfg):
    return frozenset(str(s).strip().lower() for s in (cfg.get("subscriptions") or []) if str(s).strip())


def read(subs, tok, cfg):
    """Every Fabric capacity in the subscriptions, with its state and whether Platform Manager may pause or resume it. Subscriptions that cannot be read are listed, not hidden."""
    allow = {str(n).strip().lower() for n in (cfg.get("capacities") or [])}
    allow_subs = allowed_subscriptions(cfg)
    enabled = bool(cfg.get("enabled"))
    out, errors = [], []
    groups = [g for g in (str(x).strip() for x in (cfg.get("resourceGroups") or [])) if RG_RE.match(g)]
    for sid in subs:
        # A role scoped to a resource group cannot list at subscription level, so with resourceGroups named each one is read directly.
        urls = [f"{HOSTS['arm']}/subscriptions/{sid}/resourceGroups/{g}/providers/Microsoft.Fabric/capacities?api-version={API}" for g in groups] if groups and sid.lower() in allow_subs \
            else [f"{HOSTS['arm']}/subscriptions/{sid}/providers/Microsoft.Fabric/capacities?api-version={API}"]
        for url in urls:
            try:
                for raw in paged(url, tok):
                    out.append(row(raw, allow, enabled, allow_subs))
            except ApiError as e:
                if not re.search(r"NotRegistered|MissingSubscriptionRegistration", str(e)):  # a subscription that never used Fabric simply has none
                    errors.append({"sub": sid, "error": str(e)[:200]})
    out.sort(key=lambda r: (r["phase"] != "on", r["name"].lower()))
    found = {c["name"].lower() for c in out}
    missing = [str(n).strip() for n in (cfg.get("capacities") or []) if str(n).strip() and str(n).strip().lower() not in found]
    return {"enabled": enabled, "capacities": out, "errors": errors, "missing": missing}


def act(tok, rid, action, confirm, cfg):
    """Pause or resume one capacity after every check. Raises ApiError with the reason when anything is not allowed."""
    if not cfg.get("enabled"):
        raise ApiError(403, "Pausing and resuming from Platform Manager is switched off (fabricControl.enabled in the configuration).")
    if action not in ACTIONS:
        raise ApiError(400, "The action must be suspend or resume.")
    rid = str(rid or "")
    if not ID_RE.match(rid):
        raise ApiError(400, "That is not a Fabric capacity resource id.")
    name = rid.rsplit("/", 1)[-1]
    allow_subs = allowed_subscriptions(cfg)
    if rid.split("/")[2].lower() not in allow_subs:
        raise ApiError(403, "Platform Manager may pause and resume capacities only in the subscription named in fabricControl.subscriptions, and this one is not in it.")
    if name.lower() not in {str(n).strip().lower() for n in (cfg.get("capacities") or [])}:
        raise ApiError(403, f"{name} is not on the list of capacities Platform Manager may pause or resume (fabricControl.capacities).")
    if str(confirm or "").strip().lower() != name.lower():
        raise ApiError(400, f"Type the capacity name ({name}) to confirm.")
    try:
        post_json(f"{HOSTS['arm']}{rid}/{action}?api-version={API}", tok, {})
    except ApiError as e:
        raise ApiError(e.status, f"{e}. {ROLE_HINT}" if e.status in (401, 403) else str(e)) from None
    return {"name": name, "action": action}
