"""Hub: runs collectors, keeps the latest data in memory, derives governance insights and history."""
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import ppm_analyzer
import ppm_correlate
import ppm_access
import ppm_agent
import ppm_analytics
import ppm_ai
import ppm_collect as C
import ppm_copilot
import ppm_copilot_import
import ppm_demo
import ppm_devices
import ppm_dlp
import ppm_e7
import ppm_fabric
import ppm_fabriccap
import ppm_flowhistory
import ppm_foundry
import ppm_ingest
import ppm_query
import ppm_reconcile
import ppm_insights
import ppm_latest
import ppm_labels
import ppm_pbisources
import ppm_tags
import ppm_mine
import ppm_findpeople
import ppm_people
import ppm_peopleviews
import ppm_pulls
import ppm_groups
import ppm_groupfind
import ppm_groupinsights
import ppm_signins
import ppm_snapshot
import ppm_remediate
import ppm_roster
import ppm_tableauinv
import ppm_trace
import ppm_triage
import ppm_triagestore
import ppm_vscode
import ppm_workspace
from ppm_http import ApiError, Auth, GUID_RE, HOSTS

log = logging.getLogger("ppm.hub")

MODULES = [
    # Licensing first: the Validate screen and the Entra user list depend on it, and the platform module is slow.
    ("licensing", "Microsoft Graph: licences and users", True),
    ("productusage", "Microsoft Graph: Dynamics / Dataverse sign-ins (per user)", False),
    ("platform", "Power Platform admin (environments, flows, apps, connections, DLP)", True),
    ("capacity", "Power Platform admin: Dataverse storage by environment", False),
    ("costmgmt", "Azure Cost Management: Power Platform and Copilot pay-as-you-go", False),
    ("servicenow", "ServiceNow: ticket analytics and contract records (read only)", False),
    ("tableau", "Tableau: users, workbooks and data sources (read only, for the Fabric planner)", False),
    ("usage", "Microsoft Graph: Power Platform sign-ins", True),
    ("powerbi", "Power BI admin", True),
    ("pbisources", "Power BI data sources: what each model reads from (admin API, read in steps)", False),
    ("pbigateways", "Power BI gateways and connections: who holds access, what is idle or duplicated (Fabric API)", False),
    ("purview", "Purview: audit feed and Data Map", False),
    ("labels", "Purview sensitivity labels: definitions and labelled groups (Microsoft Graph)", False),
    ("azuretags", "Azure resource tags and classification (Azure Resource Manager)", False),
    ("azure", "Azure overview: resource groups, Advisor and cost by resource group (Azure Resource Manager)", False),
    ("dataverse", "Dataverse: flow runs (experimental)", False),
    # After the platform module (it needs the flow list) and after Dataverse (the two run sources are combined when read).
    ("flowhistory", "Power Automate: failed runs for every flow (28 days)", True),
    ("guestauth", "Microsoft Graph: guests made to sign in again by conditional access (sign-in frequency errors)", False),
    ("datalake", "Data Lake: snapshot history", False),
]
HISTORY_MAX = 2000
COLLECT_REV = 4  # bump when a collector starts storing something new, so an older snapshot is shown but refreshed at once


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _age_days(ts):
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(ts.replace("Z", "+00:00"))).days
    except (ValueError, AttributeError):
        return None


class Hub:
    def __init__(self, cfg, data_dir, env_get=os.environ.get, demo=False):
        self.cfg = cfg
        self.data_dir = data_dir
        ppm_trace.configure(cfg, None if demo else data_dir)
        self.lock = threading.Lock()
        self.data, self.status = {}, {}
        self.auth = None
        self.error = None
        self.demo = demo
        self._env_get = env_get
        self._provider = None
        self._last_ai = 0.0
        self._ai_last = {}  # signed-in person -> time of their last AI request, so one person's request never makes another wait
        self._mine_cache = (None, None)  # (identity of the datasets it was built from, per-person activity index)
        self._tables = None
        self._group_cache = {}
        self._jobs, self._job_lock = {}, threading.Lock()  # triage id -> its running or finished AI investigation
        self._group_locks = {}
        self._device_cache = {}
        self._tenant_cache = None  # (key of the datasets it was built from, ppm_correlate.Tenant)
        self._an_cache, self._lock_an = {}, threading.Lock()  # Insights Analyzer: the last few opened files
        self._gstat_cache, self._gmem_cache = {}, {}
        self._import_cache = (None, None)  # ((import file time, audit detail id), the detail with imported Copilot histories applied)
        self.snapshot = None  # {savedAt, current}: set when the last sync was loaded from disk or saved to it
        self.schedule = None  # {daily, time, timezone}: set by the server when it starts the sync loop
        self.pulls = {}  # source -> {state, detail, progress} of a one-time pull that is running or has just failed
        self.access = ppm_access.AccessLog(None if demo else os.path.join(data_dir, "access.json"))
        if demo:
            self.access.seed(ppm_demo.access_clients())
        t = cfg.get("tenant") or {}
        if not demo:
            self.auth = Auth(t, env_get)
            self.error = self.auth.validate()
        for mid, label, default in MODULES:
            enabled = bool(cfg.get("modules", {}).get(mid, {}).get("enabled", default))
            self.status[mid] = {"id": mid, "label": label, "state": "demo" if demo and mid != "datalake" else "never",
                                "enabled": enabled and not (demo and mid == "datalake"), "lastSync": None, "durationMs": None,
                                "detail": "", "counts": {}}
        if demo:
            self.data = ppm_demo.generate()
            for mid, d in self.data.items():
                if mid.startswith("_"):
                    continue  # internal per-person datasets are not modules
                self.status[mid].update(state="demo", enabled=True, lastSync=_iso(datetime.now(timezone.utc)),
                                        counts=d.get("counts", {}), detail="Demo data")
        else:
            self._load_snapshot()
        self._history = self._load_history()
        self.foundry = ppm_foundry.Foundry(self, None if demo else os.path.join(data_dir, "foundry"))
        self.triage_store = ppm_triagestore.Store(None if demo else os.path.join(data_dir, "triage"))
        self.vscode = ppm_vscode.Bridge(self)

    # ---- sync
    def sync(self, only=None):
        if self.demo:
            return
        if self.error:
            raise ApiError(400, self.error)
        if not self.lock.acquire(blocking=False):
            raise ApiError(409, "A sync is already running.")
        try:
            ctx = C.Ctx(self.auth, self.cfg, self.data, progress=self._progress)
            for mid, _, _ in MODULES:
                st = self.status[mid]
                if not st["enabled"] or (only and mid != only):
                    continue
                if mid == "datalake":
                    self.data["_summary"] = self.summary()
                t0 = time.time()
                st.update(state="running", detail="")
                try:
                    d = C.COLLECTORS[mid](ctx)
                    self.data[mid] = d
                    warns = d.get("warnings") or []
                    st.update(state="warn" if warns else "ok", detail="; ".join(warns)[:600], counts=d.get("counts", {}))
                    if mid == "purview":  # a sweep replaces the audit numbers, so pulls that were asked for every time are redone
                        for src in (ctx.mod("purview").get("pullOnSync") or []):
                            if src in C.PULLS:
                                try:
                                    self._do_pull(src)
                                except ApiError as e:
                                    log.warning("pull %s: %s", src, e)
                except ApiError as e:
                    st.update(state="error", detail=str(e))
                except Exception as e:  # keep one broken module from stopping the rest
                    log.exception("module %s failed", mid)
                    st.update(state="error", detail=f"{type(e).__name__}: {e}")
                st.pop("progress", None)
                st.pop("fromSnapshot", None)
                st.update(lastSync=_iso(datetime.now(timezone.utc)), durationMs=int((time.time() - t0) * 1000))
            self._record_history()
            self._save_snapshot()
            self._group_cache.clear()  # group sizes and members are re-read against the fresh sync
            self._gstat_cache.clear()
            self._gmem_cache.clear()
        finally:
            self.lock.release()

    # ---- snapshot: the last sync kept on disk (encrypted) so a restart or a new build needs no full sync
    def _snapshot_on(self):
        return not self.demo and (self.cfg.get("snapshot") or {}).get("enabled", True) is not False

    def _save_snapshot(self):
        if not self._snapshot_on():
            return
        keep = {k: v for k, v in self.data.items() if k != "_summary"}
        status = {m: {k: st.get(k) for k in ("state", "lastSync", "durationMs", "detail", "counts")} for m, st in self.status.items() if m in keep}
        saved = ppm_snapshot.save(self.data_dir, {"version": 1, "rev": COLLECT_REV, "tenantId": (self.cfg.get("tenant") or {}).get("tenantId", ""),
                                                  "data": keep, "status": status})
        if saved:
            self.snapshot = {"savedAt": saved, "current": True}

    def _load_snapshot(self):
        if not self._snapshot_on():
            return
        snap = ppm_snapshot.load(self.data_dir)
        if not snap or snap.get("version") != 1 or snap.get("tenantId") != (self.cfg.get("tenant") or {}).get("tenantId", ""):
            return
        enabled = {m for m, st in self.status.items() if st["enabled"]}
        for key, d in (snap.get("data") or {}).items():
            if key.startswith("_") or key in enabled:
                self.data[key] = d
        for m, st in (snap.get("status") or {}).items():
            if m in enabled and m in self.data:
                self.status[m].update(state=st.get("state") if st.get("state") in ("ok", "warn", "error") else "ok", lastSync=st.get("lastSync"),
                                      durationMs=st.get("durationMs"), detail=st.get("detail") or "", counts=st.get("counts") or {}, fromSnapshot=True)
        self.snapshot = {"savedAt": snap.get("savedAt"), "current": snap.get("rev") == COLLECT_REV}
        log.info("Loaded the saved snapshot from %s", snap.get("savedAt"))

    def missing_modules(self):
        """Enabled modules with no data: switched on after the snapshot was saved, or failed on the last sync."""
        return [m for m, st in self.status.items() if st["enabled"] and m != "datalake" and m not in self.data]

    def next_sync_in(self, refresh_minutes):
        """Seconds until the next sync is due: now when there is no current snapshot, otherwise when the saved data reaches its refresh age."""
        if not self.snapshot or not self.snapshot.get("current"):
            return 0
        try:
            saved = datetime.fromisoformat(self.snapshot["savedAt"].replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            return 0
        return max(0, refresh_minutes * 60 - (datetime.now(timezone.utc) - saved).total_seconds())

    def _progress(self, module, done, total, label):
        self.status[module]["progress"] = {"done": done, "total": total, "label": label}

    # ---- one-time pulls: one product read on its own, merged into what the last full sync produced
    def pull_status(self):
        """Each pull that has run (kept with the saved data) overlaid by one that is running or has just failed."""
        saved = (((self.data.get("purview") or {}).get("audit")) or {}).get("pulls") or {}
        out = {k: {**v, "state": "ok"} for k, v in saved.items()}
        for k, live in self.pulls.items():
            out[k] = {**out.get(k, {}), **live}
        return out

    def _do_pull(self, source):
        state = self.pulls[source] = {"state": "running", "detail": ""}
        ctx = C.Ctx(self.auth, self.cfg, self.data, progress=lambda m, d, t, label: state.update(progress={"done": d, "total": t, "label": label}))
        try:
            res = C.pull_audit(ctx, source)
            ppm_pulls.apply(self.data, res, _iso(datetime.now(timezone.utc)))
            self.pulls.pop(source, None)  # the result now lives in the data, and is saved with it
            self._save_snapshot()
            self._group_cache.clear()
            if res["failed"] or res["truncated"]:
                self.pulls[source] = {"state": "warn", "detail": (f"{res['failed']} blobs could not be read ({res['firstError']}). " if res["failed"] else "")
                                      + (f"Stopped at the {res['read']}-blob limit; raise modules.purview.pull.maxBlobs for the rest." if res["truncated"] else "")}
        except ApiError as e:
            state.update(state="error", detail=str(e))
            raise
        finally:
            state.pop("progress", None)

    def check_pull(self, source, wait=False):
        if self.demo:
            raise ApiError(400, "Demo mode makes no network calls.")
        if self.error:
            raise ApiError(400, self.error)
        if source not in C.PULLS:
            raise ApiError(400, "Choose one of: " + ", ".join(C.PULLS))
        if self.lock.locked() and not wait:
            raise ApiError(409, "A sync or another pull is already running.")

    def pull(self, source, wait=False):
        self.check_pull(source, wait)
        if wait:
            self.pulls.setdefault(source, {"state": "queued", "detail": "Waiting for the running sync or pull to finish."})
            self.lock.acquire()
        elif not self.lock.acquire(blocking=False):
            raise ApiError(409, "A sync or another pull is already running.")
        try:
            self._do_pull(source)
        finally:
            self.lock.release()

    def manual_sync_allowed(self):
        """False when `manualSync` is false in the config: only the daily sync (and the deep reads that run with it) may read from Microsoft."""
        return self.cfg.get("manualSync", True) is not False

    def describe(self):
        t = self.cfg.get("tenant") or {}
        return {
            "mode": "demo" if self.demo else "live",
            "manualSync": self.manual_sync_allowed(),
            "tenant": {"tenantId": t.get("tenantId", ""), "clientId": t.get("clientId", ""), "auth": t.get("auth", "secret"),
                       "user": getattr(self.auth, "user", None), "configError": self.error,
                       "signedIn": bool(self.auth and self.auth.signed_in and not self.error)},
            "refreshMinutes": self.cfg.get("refreshMinutes", 0),
            "syncing": self.lock.locked(),
            "snapshot": self.snapshot,
            "pulls": self.pull_status(),
            "schedule": self.schedule,
            "modules": list(self.status.values()),
        }

    # ---- derived
    def insights(self):
        p, lic = self.data.get("platform"), self.data.get("licensing")
        out = []

        def add(i, sev, title, detail, items, page):
            if items:
                out.append({"id": i, "severity": sev, "title": title, "detail": detail, "count": len(items),
                            "items": items[:25], "page": page})
        if p:
            fl = p["flows"]
            add("suspended", "high", "Suspended flows", "Flows turned off by the platform; usually a broken connection or licence.",
                [{"name": f["name"], "env": f["envName"], "info": f["suspensionReason"] or "Suspended"} for f in fl if f["state"] == "Suspended"], "flows")
            recent = [f for f in fl if f.get("failed28") and (_age_days(f.get("lastFailed")) or 0) <= 7]
            older = [f for f in fl if f.get("failed28") and f not in recent]
            describe = lambda f: {"name": f["name"], "env": f["envName"], "info": f"{f.get('owner') or f.get('ownerUpn') or 'unknown owner'}: "
                                  f"{f['failed28']}{'+' if f.get('failed28Capped') else ''} failed runs, latest {(f['lastFailed'] or '')[:10]}"
                                  + (f" ({f['lastError']})" if f.get("lastError") else "")}
            add("failing-flows", "high", "Flows with failed runs in the last 7 days",
                "The Power Automate service recorded a failure. Contact the owner: the flow may have stopped doing its job.",
                [describe(f) for f in sorted(recent, key=lambda f: -(f["failed28"] or 0))], "flows")
            add("failed-before", "medium", "Flows with failed runs 8 to 28 days ago",
                "Failed earlier in the 28 days the service keeps. Check whether the work they do was missed and whether the cause was fixed.",
                [describe(f) for f in sorted(older, key=lambda f: -(f["failed28"] or 0))], "flows")
            add("orphaned", "high", "Flows with a disabled or deleted owner",
                "Nobody can maintain these; connections may stop working. Reassign ownership.",
                [{"name": f["name"], "env": f["envName"], "info": f"owner {f['ownerState']}"} for f in fl if f["ownerState"] in ("disabled", "missing")], "flows")
            add("orphan-apps", "high", "Apps with a disabled or deleted owner", "Reassign ownership before the owner's data is purged.",
                [{"name": a["name"], "env": a["envName"], "info": f"owner {a['ownerState']}"} for a in p["apps"] if a["ownerState"] in ("disabled", "missing")], "apps")
            add("conn-errors", "medium", "Connections in error (other causes)", "Flows and apps using these connections will fail.",
                [{"name": c["connector"], "env": c["envName"], "info": c["createdBy"]} for c in p["connections"]
                 if c["status"] not in ("Connected", "Unknown") and c.get("errorKind") != "inactive-token"], "connections")
            add("stale-connections", "low", "Stale connections (sign-in expired from 90+ days of inactivity)",
                "Nothing has used these connections for months. Safe cleanup candidates once the owner confirms; they also hold stored credentials.",
                [{"name": c["connector"], "env": c["envName"], "info": c["createdBy"]} for c in p["connections"] if c.get("errorKind") == "inactive-token"], "connections")
            add("stopped-old", "low", "Flows stopped for 90+ days", "Candidates for cleanup.",
                [{"name": f["name"], "env": f["envName"], "info": f"{_age_days(f['modified'])} days"} for f in fl
                 if f["state"] == "Stopped" and (_age_days(f["modified"]) or 0) >= 90], "flows")
            add("stale-apps", "low", f"Apps not modified in {C.STALE_APP_DAYS}+ days", "Check usage before retiring.",
                [{"name": a["name"], "env": a["envName"], "info": f"{_age_days(a['modified'])} days"} for a in p["apps"]
                 if (_age_days(a["modified"]) or 0) >= C.STALE_APP_DAYS], "apps")
            default_ids = {e["id"] for e in p["environments"] if e["isDefault"]}
            sprawl = [f for f in fl if f["env"] in default_ids] + [a for a in p["apps"] if a["env"] in default_ids]
            add("default-env", "info", "Assets in the default environment", "Personal and shared work lands here; consider moving to managed environments.",
                [{"name": x["name"], "env": x["envName"], "info": x["owner"] or x.get("ownerUpn", "")} for x in sprawl], "flows")
            dlp = ppm_dlp.analyze(p)
            if dlp:
                seen = {}
                for v in dlp["violations"]:
                    k = (v["kind"], v["id"])
                    seen.setdefault(k, {"name": v["name"], "env": v["envName"], "info": f"{v['policy']}: {v['reason']} ({', '.join(c.replace('shared_', '') for c in v['connectors'][:3])})"})
                add("dlp-violations", "high", "Flows and apps that break a DLP policy",
                    "They use a blocked connector or mix Business and Non-business connectors under a policy that applies to their environment.",
                    list(seen.values()), "dlp")
                add("dlp-uncovered", "high", "Environments with no DLP policy", "No policy applies, so any connector combination is allowed.",
                    [{"name": e["name"], "env": e["type"], "info": ""} for e in dlp["coverage"]["uncovered"]], "dlp")
        if lic and lic.get("signInActivity"):
            add("inactive-lic", "medium", "Licensed users with no sign-in in 90 days", "Reclaim candidates (Premium / add-on first).",
                sorted(({"name": u["name"], "env": "", "info": f"{u['tier']}; last {u['lastSignIn'] or 'never'}"} for u in lic["users"] if u["inactive"]),
                       key=lambda x: "Premium" not in x["info"]), "licensing")
        order = {"high": 0, "medium": 1, "low": 2, "info": 3}
        return sorted(out, key=lambda i: order[i["severity"]])

    # ---- analytics and AI
    def analytics(self):
        return ppm_analytics.analyze(self.data, self.cfg.get("pricing"))

    def ai_status(self):
        ai = self.cfg.get("ai") or {}
        return {"enabled": bool(self.demo or ai.get("enabled")), "provider": "demo" if self.demo else ai.get("provider", "azure-openai"),
                "deployment": None if self.demo else (ai.get("model") if ai.get("provider") == "local" else ai.get("deployment")), "includePersonalData": bool(ai.get("includePersonalData")),
                "demo": self.demo}

    def provider(self, who=None, agent=None):
        """The model for one request. With `agent` it carries that agent's settings, knowledge and limits and counts the request; without, it is the plain shared model."""
        if agent:
            self.foundry.check(agent, who)
        if self._provider is None:
            self._provider = ppm_ai.make_provider(self.cfg.get("ai") or {}, self.auth, self._env_get, demo=self.demo)
        if self._provider is None:
            raise ApiError(400, 'AI is off. Set "ai": {"enabled": true, "endpoint": ..., "deployment": ...} in config/powerplatform.json.')
        now = time.time()
        last = self._ai_last.get(who, 0.0) if who else self._last_ai
        if now - last < 3:
            raise ApiError(429, "Please wait a few seconds between AI requests.")
        if who:
            if len(self._ai_last) > 5000:
                self._ai_last.clear()
            self._ai_last[who] = now
        else:
            self._last_ai = now
        return self.foundry.provider_for(agent, self._provider, who) if agent else self._provider

    def triage(self, text, user_id=None, who=None, save_id=None):
        """One triage for whatever was typed. It reads what the report points at (the person it names, the flows, environments and products it mentions, Microsoft's service health), all read only, and ranks the likely causes with their evidence. Every finished triage is saved (ppm_triagestore); the AI's reasoning is added afterwards by triage_ai."""
        text = str(text or "").strip()
        if not 8 <= len(text) <= 4000:
            raise ApiError(400, "Describe the issue in 8 to 4000 characters.")
        if user_id and not GUID_RE.match(str(user_id)) and not self.demo:
            raise ApiError(400, "That person was not recognised.")
        if self.vscode.enabled:  # VS Code does the investigating: the question is only saved here, and queued when the page asks for the investigation
            parsed = ppm_triage.parse(text)
            return self._saved({"engine": "vscode", "parsed": parsed, "state": "done", "person": {}, "note": "", "groups": None, "days": None, "summary": None, "system": None, "targets": [], "names": parsed["names"],
                                "reads": [], "hypotheses": [], "notChecked": [], "ask": [], "population": None, "policies": None, "candidates": [], "others": []}, text, who, save_id)
        plat = self.data.get("platform") or {}
        known = [x["name"] for k in ("environments", "flows", "apps") for x in plat.get(k) or [] if len(x.get("name") or "") >= 4]
        if self.demo:
            health = ppm_triage.demo_health()
            system = lambda parsed, person: ppm_triage.system_diagnose(parsed, self.data, self.status, health, person=person, policies=ppm_triage.demo_policies() if ppm_triage.wants_guest_auth(parsed) else None, idle=ppm_triage.demo_idle() if "idle" in parsed["symptoms"] else None)  # noqa: E731
            out = ppm_triage.run(None, text, user_id, ppm_triage.demo_people, ppm_triage.demo_gather, system, known)
        else:
            if self.error:
                raise ApiError(400, self.error)
            tok = C.Ctx(self.auth, self.cfg, self.data).tok("graph")
            health = ppm_triage.service_health(tok)
            system = lambda parsed, person: ppm_triage.system_diagnose(parsed, self.data, self.status, health, person=person, policies=ppm_triage.read_policies(tok) if ppm_triage.wants_guest_auth(parsed) else None, idle=ppm_triage.read_idle(tok) if "idle" in parsed["symptoms"] else None)  # noqa: E731
            out = ppm_triage.run(tok, text, user_id, system_fn=system, known=known)
        return self._saved(out, text, who, save_id)

    def _saved(self, out, text, who, save_id):
        if out.get("state") == "done":
            st = self.triage_store
            rec = st.replace_result(save_id, dict(out)) if save_id and save_id in st.mem else st.add(who, text, dict(out))
            out["saved"] = {k: rec[k] for k in ("id", "createdAt", "createdBy", "status", "cause", "causeTitle", "ticket", "note")}
            out["similar"] = st.similar(out, exclude=rec["id"], text=text)
        return out

    @staticmethod
    def _job_view(job):
        return {k: job.get(k) for k in ("state", "steps", "final", "error", "aliases", "startedAt", "seconds")}

    def investigate(self, rid, who=None):
        """Start the AI investigation of a saved triage: the model chooses read-only checks, reads their results and ends with areas of concern (ppm_agent). It runs in the background; the page polls `investigation`."""
        st = self.triage_store
        rec = st.get(rid)
        if self.vscode.enabled:
            return self.vscode.enqueue(rid, rec["text"])
        if not self.ai_status()["enabled"]:
            return {"state": "off", "steps": [], "final": None, "error": "AI is off.", "aliases": {}}
        with self._job_lock:
            job = self._jobs.get(rid)
            if job and job["state"] == "running":
                return self._job_view(job)
            if sum(1 for j in self._jobs.values() if j["state"] == "running") >= 2:
                raise ApiError(429, "Two investigations are already running. Try again in a minute.")
            prov = self.provider(who, "triage")
            prov.record = False
            tok = None if self.demo else C.Ctx(self.auth, self.cfg, self.data).tok("graph")
            env = ppm_agent.Env(self, tok, st, rec["text"], rid)
            kb = [s for s in st.similar(rec["result"], exclude=rid, text=rec["text"]) if s["note"] or s["status"] == "resolved"]
            red = ppm_triage.redacted(rec["result"], kb)
            findings = json.loads(env.aliases.scrub(json.dumps({"evidenceFound": red["evidenceFound"], "earlierCases": red.get("earlierCases", []), "notChecked": red["notChecked"][:6],
                                                               "hypotheses": [{"title": h["title"], "verdict": h["verdict"], "why": [w[:200] for w in h["why"][:2]]} for h in red["hypotheses"][:6]]})))
            job = self._jobs[rid] = {"state": "running", "steps": [], "final": None, "error": "", "aliases": {}, "startedAt": ""}
        deadline = time.time() + max(30, min(float((self.cfg.get("triage") or {}).get("agentSeconds", 420)), 1800))

        def work():
            try:
                ppm_agent.investigate(env, prov, findings, deadline, lambda j: None, job)
            except Exception as e:  # the triage itself is already saved; the investigation just ends
                log.exception("investigation failed")
                job.update(state="failed", error=f"{type(e).__name__}: {str(e)[:160]}")
            try:
                st.set_agent(rid, self._job_view(job))
            except ApiError:
                pass  # the triage was deleted while the investigation ran
        threading.Thread(target=work, daemon=True).start()
        return self._job_view(job)

    def investigation(self, rid):
        if self.vscode.enabled and self.vscode.view(rid):
            return self.vscode.view(rid)
        job = self._jobs.get(rid)
        if job:
            return self._job_view(job)
        saved = self.triage_store.get(rid)["result"].get("agent")
        return saved or {"state": "none", "steps": [], "final": None, "error": "", "aliases": {}}

    def ai_insights(self):
        a = self.analytics()
        if not a:
            raise ApiError(404, "No platform data yet.")
        return ppm_ai.insights(self.provider(agent="insights"), a, bool((self.cfg.get("ai") or {}).get("includePersonalData")))

    def generate_flow(self, description, env_id, who=None):
        p = self.data.get("platform")
        if not p:
            raise ApiError(404, "No platform data yet.")
        env = next((e for e in p["environments"] if e["id"] == env_id), None)
        if not env:
            raise ApiError(400, "Choose an environment from the list.")
        used = {c for f in p["flows"] if f["env"] == env_id for c in f["connectors"]}
        prov = self.provider(who, "flowbuilder")
        prov.ask = str(description or "").strip()
        out = ppm_ai.generate_flow(prov, description, env, used)
        return {**out, "interactionId": prov.last_id}

    def assist(self, product, description, who=None):
        """A draft from the AI Builder agent that specialises in one product (script, query or design); drafts only, nothing is run."""
        if product not in ppm_ai.SPECIALISTS:
            raise ApiError(400, "Choose a product from the list.")
        prov = self.provider(who, product)
        prov.ask = str(description or "").strip()
        out = ppm_ai.assist(prov, product, description)
        return {**out, "interactionId": prov.last_id}

    def builder_environments(self):
        """Just enough of the environment list for the Power Automate agent's picker: no owners, counts or settings."""
        p = self.data.get("platform")
        if not p:
            raise ApiError(404, "No platform data yet.")
        return [{"id": e["id"], "name": e["name"], "type": e["type"]} for e in p["environments"]]

    def data_as_of(self):
        """The newest successful read of any enabled source, for a page that only needs to say how fresh its data is."""
        return max((st["lastSync"] for st in self.status.values() if st["enabled"] and st.get("lastSync")), default=None)

    # ---- DLP and remediation
    def dlp(self):
        return ppm_dlp.analyze(self.data.get("platform"))

    def _directory(self):
        d = self.data.get("_directory")
        if d:
            return d
        return {u["id"]: {"name": u["name"], "upn": u["upn"], "enabled": u["enabled"]} for u in (self.data.get("licensing") or {}).get("users", [])}

    def directory_search(self, q):
        q = (q or "").strip().lower()
        if len(q) < 2:
            return []
        out = [{"id": i, "name": u["name"], "upn": u["upn"]} for i, u in self._directory().items()
               if u["enabled"] and (q in u["name"].lower() or q in u["upn"].lower())]
        return sorted(out, key=lambda u: u["name"])[:10]

    def group_search(self, q):
        if self.demo:
            return ppm_demo.group_search(q)
        if not self.auth or self.error:
            raise ApiError(409, "Platform Manager is not connected to the tenant, so groups cannot be searched.")
        return ppm_groupfind.search(C.Ctx(self.auth, self.cfg, self.data), q)

    def group_detail(self, gid, nested=False):
        if self.demo:
            try:
                return ppm_demo.group_detail(str(gid), self._directory())
            except ValueError:
                raise ApiError(404, "That group does not exist.") from None
        if not self.auth or self.error:
            raise ApiError(409, "Platform Manager is not connected to the tenant, so groups cannot be read.")
        return ppm_groupfind.detail(C.Ctx(self.auth, self.cfg, self.data), gid, self._directory(), nested)

    def group_insights(self, ids, who=None):
        """Rule findings for up to ten groups, plus the AI's read of them when the AI is on. Counts and settings only: no member names reach the model."""
        ids = [str(i) for i in (ids if isinstance(ids, list) else [])][:10]
        if not ids or not all(GUID_RE.match(i) for i in ids):
            raise ApiError(400, "Choose one to ten groups to review.")
        if not self.demo and (not self.auth or self.error):
            raise ApiError(409, "Platform Manager is not connected to the tenant, so groups cannot be reviewed.")
        ctx = None if self.demo else C.Ctx(self.auth, self.cfg, self.data)

        def facts_for(gid):
            if self.demo:
                try:
                    return ppm_groupinsights.facts_from_detail(ppm_demo.group_detail(gid, self._directory()), ppm_demo.group_stats([gid]).get(gid))
                except ValueError:
                    raise ApiError(404, "That group does not exist.") from None
            props, counts, owners = ppm_groupfind.scan(ctx, gid)
            return ppm_groupinsights.facts_from(props, counts, owners, C.group_stats(ctx, [gid]).get(gid))
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = [ppm_groupinsights.row(f) for f in pool.map(facts_for, ids)]
        try:
            ai = {"available": True, **ppm_groupinsights.review(self.provider(who, "groups"), rows)}
        except ApiError as e:
            ai = {"available": False, "reason": str(e)}
        return {"groups": rows, "ai": ai}

    # ---- who can be given a role on the Users & roles page: enabled, non-guest people in our own mail domains (sso.rosterDomains, default example.com)
    def _roster_domains(self):
        d = (self.cfg.get("sso") or {}).get("rosterDomains") or []
        return [str(x).strip().lower().lstrip("@") for x in d if str(x).strip()]

    def _roster_entry(self, i, u):
        """{id, name, upn (the company address), mail, dept, title} for a person who may be given a role, else None."""
        if not u or u.get("enabled") is False or u.get("guest"):
            return None
        pair = [str(u.get("upn") or "").strip().lower(), str(u.get("mail") or "").strip().lower()]
        domains = self._roster_domains()  # none listed: any non-guest address in the directory
        ok = [a for a in pair if a and "#ext#" not in a and (not domains or any(a.endswith("@" + d) for d in domains))]
        if not ok:
            return None
        return {"id": i, "name": u.get("name", ""), "upn": ok[0], "mail": next((a for a in pair if a and a != ok[0]), ""), "dept": u.get("dept", ""), "title": u.get("title", "")}

    def roster_search(self, q):
        q = (q or "").strip().lower()
        if len(q) < 2:
            return []
        out = []
        for i, u in self._directory().items():
            if q in f"{u.get('name', '')} {u.get('upn', '')} {u.get('mail', '')}".lower():
                e = self._roster_entry(i, u)
                if e:
                    out.append(e)
        return sorted(out, key=lambda e: e["name"].lower())[:10]

    def directory_managers(self):
        """{lower-case sign-in or mail address: manager's name} for everyone in the directory whose manager has been read (empty until the managers are read at a sync)."""
        out = {}
        for u in self._directory().values():
            boss = str(u.get("mgrName") or "").strip()
            if boss:
                for a in (u.get("upn"), u.get("mail")):
                    if a:
                        out[str(a).strip().lower()] = boss
        return out

    def roster_person(self, upn):
        """The directory entry for exactly this company address, or ApiError: only a real, enabled person in the directory can be given a role."""
        directory = self._directory()
        if not directory:
            raise ApiError(409, "The directory has not been read yet, so Platform Manager cannot check who this is. Wait for the next sync.")
        key = str(upn or "").strip().lower()
        if not key:
            raise ApiError(400, "Choose a person first.")
        for i, u in directory.items():
            e = self._roster_entry(i, u)
            if e and key in (e["upn"], e["mail"]):
                return {**e, "also": self._windows_names(e["id"])}
        raise ApiError(404, "That person is not an enabled, non-guest user with a company address in the directory.")

    def _windows_names(self, uid):
        """The Windows names this person signs in with (on-premises sign-in name and DOMAIN\\account), read live so a Windows sign-in is matched to the roster whatever their cloud address is. Empty when Graph cannot say."""
        if self.demo or not self.auth or self.error or not GUID_RE.match(str(uid or "")):
            return []
        try:
            u = C.get_json(f"{HOSTS['graph']}/v1.0/users/{uid}?$select=onPremisesSamAccountName,onPremisesUserPrincipalName,onPremisesDomainName", C.Ctx(self.auth, self.cfg, self.data).tok("graph"))
        except ApiError:
            return []
        return ppm_roster.windows_names(u)

    def directory_names(self):
        names = {}
        for u in self._directory().values():
            for a in (u.get("upn"), u.get("mail")):
                if a:
                    names[str(a).lower()] = u.get("name", "")
        return names

    def remediation_summary(self):
        p = self.data.get("platform")
        if not p:
            raise ApiError(404, "No platform data yet.")
        return ppm_remediate.summary(p)

    def remediation_script(self, kind, env_ids, new_owner):
        p = self.data.get("platform")
        if not p:
            raise ApiError(404, "No platform data yet.")
        if new_owner:
            u = self._directory().get(new_owner)
            if self._directory() and (not u or not u["enabled"]):
                raise ApiError(400, "The new owner must be an enabled user in Entra.")
        try:
            return ppm_remediate.build(p, kind, [str(e) for e in (env_ids or [])][:200], new_owner)
        except ValueError as e:
            raise ApiError(400, str(e)) from None

    def summary(self):
        p, lic, us, pur = (self.data.get(k) or {} for k in ("platform", "licensing", "usage", "purview"))
        fl = p.get("flows", [])
        return {"ts": _iso(datetime.now(timezone.utc)), "environments": len(p.get("environments", [])), "flows": len(fl),
                "flowsStarted": sum(f["state"] == "Started" for f in fl), "flowsSuspended": sum(f["state"] == "Suspended" for f in fl),
                "apps": len(p.get("apps", [])), "connections": len(p.get("connections", [])),
                "connectionsError": sum(c["status"] not in ("Connected", "Unknown") for c in p.get("connections", [])),
                "licensedUsers": len(lic.get("users", [])), "inactiveLicensed": sum(u["inactive"] for u in lic.get("users", [])),
                "signIns": us.get("signIns", 0), "auditEvents": (pur.get("audit") or {}).get("events", 0)}

    # ---- history (counts only, no personal data)
    def _history_path(self):
        return os.path.join(self.data_dir, "history.jsonl")

    def _load_history(self):
        try:
            with open(self._history_path(), encoding="utf-8") as f:
                return [json.loads(l) for l in f if l.strip()][-HISTORY_MAX:]
        except OSError:
            return []

    def _record_history(self):
        if not self.data.get("platform"):
            return
        s = self.summary()
        self._history.append(s)
        self._history = self._history[-HISTORY_MAX:]
        os.makedirs(self.data_dir, exist_ok=True)
        with open(self._history_path(), "a", encoding="utf-8") as f:
            f.write(json.dumps(s) + "\n")

    def history(self):
        lake = (self.data.get("datalake") or {}).get("trend")
        if lake:
            return {"source": "datalake", "points": lake}
        if self.demo:
            base = self.summary()
            pts = []
            for i in range(30, -1, -1):
                k = 1 - i * 0.004
                pts.append({**base, "ts": _iso(datetime.now(timezone.utc) - timedelta(days=i)),
                            "flows": int(base["flows"] * k), "apps": int(base["apps"] * k), "flowsSuspended": max(0, base["flowsSuspended"] + (i % 3) - 1)})
            return {"source": "demo", "points": pts}
        return {"source": "local", "points": self._history}

    # ---- uploaded exports: ingest, search in plain English, check decisions
    def ingest_upload(self, filename, blob):
        try:
            ds = ppm_ingest.ingest(filename, blob)
        except ValueError as e:
            raise ApiError(400, str(e)) from None
        except Exception as e:
            log.exception("ingest failed")
            raise ApiError(400, f"That file could not be read: {type(e).__name__}") from None
        ppm_ingest.save(self.data_dir, ds)
        self._tables = None
        return ppm_ingest.summarise(ds)

    def datasets(self):
        return [ppm_ingest.summarise(d) for d in ppm_ingest.load_all(self.data_dir)]

    def dataset(self, ds_id, sheet=None, offset=0, limit=100):
        ds = ppm_ingest.load(self.data_dir, ds_id)
        if not ds:
            raise ApiError(404, "That upload is no longer available.")
        if sheet is None:
            return ppm_ingest.summarise(ds)
        s = ds["sheets"].get(sheet)
        if not s:
            raise ApiError(404, "That sheet is not in this upload.")
        off = max(0, int(offset or 0))
        lim = max(1, min(int(limit or 100), 500))
        return {"dataset": ds["id"], "name": ds["name"], "sheet": sheet, "columns": s["columns"],
                "rowCount": s["rowCount"], "offset": off, "rows": s["rows"][off:off + lim]}

    def delete_dataset(self, ds_id):
        if not ppm_ingest.delete(self.data_dir, ds_id):
            raise ApiError(404, "That upload is no longer available.")
        self._tables = None
        return {"deleted": True}

    # ---- Insights Analyzer (Microsoft 365 > People): any Excel or CSV export an administrator uploads, profiled, searched in plain English and read by the AI; kept in data/analyzer
    def _an_dir(self):
        return os.path.join(self.data_dir, "analyzer")

    def _an_ctx(self):
        return {"people": self._people_by_address(), "own": self._own_domains()}

    def analyzer_upload(self, filename, blob):
        try:
            ds = ppm_ingest.ingest(filename, blob, compact=False)
        except ValueError as e:
            raise ApiError(400, str(e)) from None
        except Exception as e:
            log.exception("analyzer ingest failed")
            raise ApiError(400, f"That file could not be read: {type(e).__name__}") from None
        ppm_ingest.save(self._an_dir(), ds)
        return {"id": ds["id"], "name": ds["name"], "uploaded": ds["uploaded"], "sheets": [{"name": n, "rows": s["rowCount"], "columns": len(s["columns"])} for n, s in ds["sheets"].items()]}

    def analyzer_list(self):
        os.makedirs(self._an_dir(), exist_ok=True)
        return [{"id": d["id"], "name": d["name"], "uploaded": d["uploaded"], "bytes": d.get("bytes", 0), "rowCount": d.get("rowCount", 0),
                 "sheets": [{"name": n, "rows": s["rowCount"], "columns": len(s["columns"])} for n, s in d["sheets"].items()]} for d in ppm_ingest.load_all(self._an_dir())]

    def _an_table(self, ds_id, sheet=None):
        """(dataset, Table) for one sheet; the few most recently used tables stay in memory so each question does not re-read the file."""
        with self._lock_an:
            hit = self._an_cache.get(str(ds_id))
        if hit is None:
            ds = ppm_ingest.load(self._an_dir(), str(ds_id))
            if not ds:
                raise ApiError(404, "That file is no longer available.")
            hit = {"ds": ds, "tables": {}}
            with self._lock_an:
                if len(self._an_cache) >= 3:
                    self._an_cache.pop(next(iter(self._an_cache)))
                self._an_cache[str(ds_id)] = hit
        name = sheet if sheet in hit["ds"]["sheets"] else next(iter(hit["ds"]["sheets"]))
        if name not in hit["tables"]:
            hit["tables"][name] = ppm_analyzer.Table(name, hit["ds"]["sheets"][name])
        return hit["ds"], hit["tables"][name]

    def _tenant(self):
        """Indexes over the live tenant data for matching an uploaded file to it; None until a sync has read the directory or the Power Platform inventory."""
        d = self.data
        directory = self._directory()
        if not directory and not d.get("platform"):
            return None
        key = (id(d.get("_directory")), id(d.get("licensing")), id(d.get("_usage_users")), id(d.get("_audit_users")), id(d.get("_pbi_users")), id(d.get("platform")), ppm_signins._cache.get("key"), datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        hit = self._tenant_cache
        if hit and hit[0] == key:
            return hit[1]
        t = ppm_correlate.Tenant(directory, (d.get("licensing") or {}).get("users"), d.get("_usage_users"), d.get("_audit_users"), d.get("_pbi_users"), self.usage_index(), d.get("platform"))
        self._tenant_cache = (key, t)
        return t

    def _an_joined(self, ds_id, sheet, join=""):
        """(dataset, table as uploaded, table with `Tenant ...` columns when matched, tenant info). `join` is '' for the best match, 'none', or 'Column::entity'."""
        ds, plain = self._an_table(ds_id, sheet)
        tenant = self._tenant()
        info = {"available": tenant is not None, "joins": [], "applied": None, "insights": [], "asOf": self.data_as_of(), "join": "none"}
        if tenant is None:
            info["reason"] = "Platform Manager has no live tenant data yet, so the file cannot be compared with it. A sync reads it."
            return ds, plain, plain, info
        with self._lock_an:
            joins = plain._arr.get(("detect", id(tenant)))
            if joins is None:
                joins = plain._arr[("detect", id(tenant))] = ppm_correlate.detect(plain, tenant)
        info["joins"] = joins
        join = str(join or "")
        if join == "none":
            return ds, plain, plain, info
        if join:
            col, _, entity = join.partition("::")
        else:
            best = next((j for j in joins if j["matchPct"] >= 30), None)
            if not best:
                return ds, plain, plain, info
            col, entity = best["column"], best["entity"]
        try:
            with self._lock_an:
                got = plain._arr.get(("enrich", col, entity, id(tenant)))
                if got is None:
                    t, stats = ppm_correlate.enrich(plain, col, entity, tenant)
                    got = plain._arr[("enrich", col, entity, id(tenant))] = (t, stats, ppm_correlate.insights(t, stats, tenant, plain))
        except ValueError as e:
            raise ApiError(400, str(e)) from None
        t, stats, found = got
        info.update(applied=stats, insights=found, join=f"{stats['column']}::{entity}")
        return ds, plain, t, info

    def analyzer_view(self, ds_id, sheet=None, join=""):
        ds, plain, t, info = self._an_joined(ds_id, sheet, join)
        return {"id": ds["id"], "name": ds["name"], "uploaded": ds["uploaded"], "sheet": plain.name, "sheets": [{"name": n, "rows": s["rowCount"], "columns": len(s["columns"])} for n, s in ds["sheets"].items()],
                **ppm_analyzer.overview(t, self._an_ctx(), plain), "tenant": info}

    def analyzer_rows(self, ds_id, sheet, offset=0, limit=100, q="", join=""):
        return ppm_analyzer.rows_page(self._an_joined(ds_id, sheet, join)[2], offset, limit, q)

    def analyzer_column(self, ds_id, sheet, column, join=""):
        try:
            return ppm_analyzer.column_view(self._an_joined(ds_id, sheet, join)[2], column)
        except ValueError as e:
            raise ApiError(400, str(e)) from None

    def analyzer_ask(self, ds_id, sheet, question, join=""):
        return ppm_analyzer.ask(self._an_joined(ds_id, sheet, join)[2], str(question or "")[:500])

    def analyzer_ai(self, ds_id, sheet, question, review=False, who=None, join=""):
        """The model plans read-only queries, Platform Manager runs them over the whole table, and the model writes up the results. People's values reach it only as person-N unless ai.includePersonalData is on."""
        _, plain, t, info = self._an_joined(ds_id, sheet, join)
        return ppm_analyzer.ai_analyze(self.provider(who, "analyzer"), ppm_ai, t, question, self._an_ctx(), bool((self.cfg.get("ai") or {}).get("includePersonalData")), bool(review), plain, info["insights"])

    def analyzer_delete(self, ds_id):
        if not ppm_ingest.delete(self._an_dir(), str(ds_id)):
            raise ApiError(404, "That file is no longer available.")
        with self._lock_an:
            self._an_cache.pop(str(ds_id), None)
        return {"deleted": True}

    def _people_by_address(self):
        """{address: {name, title, dept, enabled, guest}} for every directory account, by user name and by mail address."""
        out = {}
        for u in self._directory().values():
            entry = {"name": u.get("name", ""), "title": u.get("title", ""), "dept": u.get("dept", ""), "enabled": u.get("enabled", True), "guest": bool(u.get("guest"))}
            for a in (u.get("upn"), u.get("mail")):
                if a:
                    out.setdefault(str(a).strip().lower(), entry)
        return out

    def _own_domains(self):
        cfg = (self.cfg.get("analyzer") or {}).get("ownDomains")
        return [str(d).strip().lower().lstrip("@") for d in (cfg or self._roster_domains()) if str(d).strip()]

    def fabric_overview(self):
        d = self.data
        return ppm_fabric.overview(d.get("powerbi"), self._query_tables(), self.cfg.get("pricing"),
                                   ppm_fabric.people(d.get("_pbi_detail"), d.get("_directory")),
                                   len((d.get("powerbi") or {}).get("perDay") or []) or None, self._premium_end(),
                                   tableau=d.get("tableau"), tableau_names=d.get("_tableau_users"), pbi_names=ppm_fabric.active_names(d.get("_pbi_detail")), fabric_cfg=self.cfg.get("fabric"),
                                   tableau_inv=self._tableau_for_planner())

    # ---- Tableau estate: the data source export from the Tableau team, assessed for the move to Fabric (data/tableau, git-ignored; admin only)
    def _tab_dir(self):
        return os.path.join(self.data_dir, "tableau")

    def _tableau_assessment(self):
        """The newest imported export, assessed; None when there is none. Assessed again only when the file, the config weights or the day change."""
        if self.demo:
            hit = getattr(self, "_tab_demo", None)
            if hit is None:
                hit = self._tab_demo = {"id": "demo", "name": "Example export (not real data)", "asOf": _iso(datetime.now(timezone.utc)), "demo": True, **ppm_tableauinv.demo()}
            return hit
        if not os.path.isdir(self._tab_dir()):
            return None
        files = ppm_ingest.load_all(self._tab_dir())
        if not files:
            return None
        ds = files[0]
        cfg = self.cfg.get("fabric") or {}
        key = (ds["id"], json.dumps({k: cfg.get(k) for k in ("tableauWeights", "tableauTeamSize", "tableauWaves")}, sort_keys=True, default=str), datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        hit = getattr(self, "_tab_cache", None)
        if hit and hit[0] == key:
            return hit[1]
        sheet = next((s for s in ds["sheets"].values() if ppm_tableauinv.is_export(s["columns"])), None)
        if not sheet:
            return None
        out = {"id": ds["id"], "name": ds["name"], "asOf": ds.get("uploaded"), "demo": False, **ppm_tableauinv.assess(ppm_tableauinv.parse(sheet["columns"], sheet["rows"]), cfg)}
        self._tab_cache = (key, out)
        return out

    def _tableau_for_planner(self):
        a = self._tableau_assessment()
        return ppm_tableauinv.for_planner(a) if a else None

    def tableau_inventory(self):
        a = self._tableau_assessment()
        if not a:
            raise ApiError(404, "No Tableau data source export has been imported yet.")
        return a

    def tableau_inventory_import(self, filename, blob):
        """Keep the Tableau team's data source export (the newest replaces the older). Only the sheet with the export's columns is kept."""
        if self.demo:
            raise ApiError(409, "This is a preview: nothing is saved.")
        try:
            ds = ppm_ingest.ingest(filename, blob, compact=False)
            sheet = next(((n, s) for n, s in ds["sheets"].items() if ppm_tableauinv.is_export(s["columns"])), None)
            if not sheet:
                raise ValueError("That file has no sheet with the columns of the Tableau data source export (DS Name, DS Owner, Parent Type, Parent Name, Effective Project Name).")
            ppm_tableauinv.assess(ppm_tableauinv.parse(sheet[1]["columns"], sheet[1]["rows"]))  # refuses a sheet with nothing usable in it
        except ValueError as e:
            raise ApiError(400, str(e)) from None
        except Exception:
            log.exception("tableau export import failed")
            raise ApiError(400, "That file could not be read.") from None
        ds = {**ds, "sheets": {sheet[0]: sheet[1]}, "sheetNames": [sheet[0]], "rowCount": sheet[1]["rowCount"]}
        for old in ppm_ingest.load_all(self._tab_dir()):
            ppm_ingest.delete(self._tab_dir(), old["id"])
        ppm_ingest.save(self._tab_dir(), ds)
        self._tab_cache = None
        return {"id": ds["id"], "name": ds["name"], "rows": ds["rowCount"]}

    def tableau_inventory_delete(self):
        if self.demo:
            raise ApiError(409, "This is a preview: nothing is saved.")
        n = 0
        for old in ppm_ingest.load_all(self._tab_dir()):
            n += bool(ppm_ingest.delete(self._tab_dir(), old["id"]))
        self._tab_cache = None
        return {"deleted": n}

    def _sizes_path(self):
        return None if self.demo else os.path.join(self.data_dir, "source-sizes.json")

    def _source_sizes(self):
        """Source sizes (GB) an administrator recorded, by source key: {key: {gb, note, by, at}}."""
        mem = getattr(self, "_sizes_mem", None)
        if mem is not None:
            return mem
        path = self._sizes_path()
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh) if path else {}
        except (OSError, ValueError, TypeError):
            data = {}
        self._sizes_mem = data if isinstance(data, dict) else {}
        return self._sizes_mem

    def _save_sizes(self):
        path = self._sizes_path()
        if not path:
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self._sizes_mem, fh, indent=1)
        os.replace(tmp, path)

    def pbi_sources(self):
        """What the Power BI models read from, where each source lives and the size recorded for it, plus a second reading of each capacity's figures."""
        d = self.data.get("pbisources")
        if not d:
            raise ApiError(404, "The Power BI data sources have not been read yet.")
        out = ppm_pbisources.join_sizes(d, self._source_sizes())
        out["capacityCheck"] = ppm_pbisources.capacity_check(self.data.get("powerbi"))
        return out

    def pbi_gateways(self):
        """Each gateway's people-and-groups count against its limit, the roles held, and every connection with its owners and what stands out about it."""
        d = self.data.get("pbigateways")
        if not d:
            raise ApiError(404, "The Power BI gateways have not been read yet.")
        return d

    def set_source_sizes(self, body, who=""):
        """Record, change or clear the size of one source ({key, gb, note}) or import many ({rows: [{server, database, gb}]}). Only sources the tool found can be sized."""
        d = self.data.get("pbisources")
        if not d:
            raise ApiError(404, "The Power BI data sources have not been read yet.")
        sources, sizes, stamp = d.get("known") or {}, self._source_sizes(), _iso(datetime.now(timezone.utc))
        if "rows" in body:
            rows = body["rows"] if isinstance(body["rows"], list) else []
            found, missed = ppm_pbisources.parse_sizes([r for r in rows[:5000] if isinstance(r, dict)], list(sources.values()))
            for k, gb in found.items():
                sizes[k] = {"gb": round(gb, 3), "note": "imported", "by": who, "at": stamp}
            self._save_sizes()
            return {"saved": len(found), "unmatched": missed[:50], "unmatchedCount": len(missed)}
        key = str(body.get("key") or "")
        if key not in sources:
            raise ApiError(404, "That source was not found.")
        if body.get("gb") in (None, ""):
            sizes.pop(key, None)
        else:
            try:
                gb = float(body["gb"])
            except (TypeError, ValueError):
                raise ApiError(400, "The size must be a number of gigabytes.") from None
            if not 0 <= gb <= 10_000_000:
                raise ApiError(400, "The size must be between 0 and 10,000,000 GB.")
            sizes[key] = {"gb": round(gb, 3), "note": str(body.get("note") or "")[:200], "by": who, "at": stamp}
        self._save_sizes()
        return {"saved": 1}

    def _azure_sub_ids(self):
        """The enabled subscriptions the application can see, listed again at most every five minutes so a subscription it was just given access to shows up without a sync."""
        cached = getattr(self, "_subids", None)
        if cached and time.time() - cached[0] < 300:
            return cached[1]
        tok = C.Ctx(self.auth, self.cfg, self.data).tok("arm")
        ids = [str(s.get("subscriptionId") or "").lower() for s in C.paged(f"{HOSTS['arm']}/subscriptions?api-version=2022-12-01", tok) if s.get("subscriptionId") and s.get("state", "Enabled") == "Enabled"]
        self._subids = (time.time(), ids)
        return ids

    def fabric_capacities(self):
        """Every Azure Fabric capacity the application can read, running or paused, for the live indicator and the pause/resume controls. Read again at most every 20 seconds."""
        cfg = self.cfg.get("fabricControl") or {}
        if self.demo:
            return self._demo_fabric_caps()
        cached = getattr(self, "_fabcap", None)
        if cached and time.time() - cached[0] < 20:
            return cached[1]
        tok = C.Ctx(self.auth, self.cfg, self.data).tok("arm")
        subs = sorted(ppm_fabriccap.allowed_subscriptions(cfg)) or self._azure_sub_ids()  # with a control subscription named, only that one is read (twenty subscriptions are not polled every 30 seconds)
        out = ppm_fabriccap.read(subs, tok, cfg)
        out["asOf"] = _iso(datetime.now(timezone.utc))
        self._fabcap = (time.time(), out)
        return out

    def fabric_capacity_action(self, body, who=""):
        """Pause or resume one capacity (administrators only; the route audits it). Everything is checked in ppm_fabriccap.act."""
        cfg = self.cfg.get("fabricControl") or {}
        if self.demo:
            caps = self._demo_fabric_caps()["capacities"]
            cap = next((c for c in caps if c["id"] == body.get("id")), None)
            if not cap or str(body.get("confirm") or "").strip().lower() != cap["name"].lower():
                raise ApiError(400, "Type the capacity name to confirm.")
            cap["state"], cap["phase"] = ("Active", "on") if body.get("action") == "resume" else ("Paused", "off")
            return {"name": cap["name"], "action": body.get("action")}
        out = ppm_fabriccap.act(C.Ctx(self.auth, self.cfg, self.data).tok("arm"), body.get("id"), body.get("action"), body.get("confirm"), cfg)
        self._fabcap = None
        return out

    def _demo_fabric_caps(self):
        if getattr(self, "_demo_caps", None) is None:
            rid = "/subscriptions/11111111-1111-4111-8111-111111111111/resourceGroups/rg-fabric-sandbox/providers/Microsoft.Fabric/capacities/fabcapdemo"
            self._demo_caps = [{"id": rid, "name": "fabcapdemo", "sub": "11111111-1111-4111-8111-111111111111", "rg": "rg-fabric-sandbox", "location": "eastus2", "sku": "F2", "state": "Paused", "phase": "off", "control": True}]
        return {"enabled": True, "capacities": self._demo_caps, "errors": [], "missing": [], "asOf": _iso(datetime.now(timezone.utc))}

    def azure_subscription(self, sid):
        """One subscription from the top down: its resource groups, resources and the links between them, cost, Advisor findings and Fabric capacities."""
        d = self.data.get("azure")
        sid = str(sid or "").lower()
        sub = next((s for s in (d or {}).get("subscriptions", []) if s["id"] == sid), None)
        if not sub:
            raise ApiError(404, "That subscription was not read.")
        cost = (d.get("cost") or {})
        by_group = [g for g in cost.get("byGroup", []) if g["sub"] == sid]
        inv = (self.data.get("_azure_inventory") or {}).get(sid)
        try:
            fab = [c for c in self.fabric_capacities()["capacities"] if c["sub"] == sid]
        except ApiError:
            fab = []
        return {"asOf": d.get("asOf"), "subscription": sub, "groups": [g for g in d["groups"] if g["sub"] == sid], "advisor": [a for a in d["advisor"]["items"] if a["sub"] == sid],
                "cost": {"currency": cost.get("currency"), "last": cost.get("last"), "last30": round(sum(g["last30"] for g in by_group), 2), "prev30": round(sum(g["prev30"] for g in by_group), 2),
                         "total": round(sum(g["cost"] for g in by_group), 2), "byGroup": by_group} if cost else None,
                "inventory": inv, "fabric": fab, "warnings": [w for w in d.get("warnings", []) if sub["name"] and w.startswith(sub["name"]) or sid in w]}

    def _premium_end(self):
        """The date the Power BI Premium (P SKU) term ends: config `fabric`, else data/docs/fabric-settings.json (which
        Install-OnServer copies with the reference decks, so the agreement reaches the server without touching its config)."""
        f = self.cfg.get("fabric") or {}
        if not f.get("premiumEndDate"):
            try:
                with open(os.path.join(self.data_dir, "docs", "fabric-settings.json"), encoding="utf-8-sig") as fh:
                    f = json.load(fh)
            except (OSError, ValueError):
                f = {}
        return ({"date": f["premiumEndDate"], "source": f.get("premiumEndSource") or "config", "overlapIncluded": bool(f.get("overlapIncluded"))}
                if f.get("premiumEndDate") else None)

    def fabric_plan(self, body):
        # Server config wins; the browser rate card fills in only what the config leaves unset.
        pricing = {**(self.cfg.get("pricing") or {})}
        skus = dict(pricing.get("skus") or {})
        if not pricing.get("fabricDiscountPct") and body.get("fabricDiscountPct"):
            pricing["fabricDiscountPct"] = body["fabricDiscountPct"]
        if not skus.get("POWER_BI_PRO") and body.get("proPriceUsd"):
            skus["POWER_BI_PRO"] = body["proPriceUsd"]
        pricing["skus"] = skus
        try:
            plan = ppm_fabric.plan(body, pricing)
        except ValueError as e:
            raise ApiError(400, str(e)) from None
        mig = body.get("migration") or {}
        end = (self._premium_end() or {}).get("date") or body.get("premiumEndDate")
        like = next(s for s in plan["scenarios"] if s["id"] == "equivalent")
        if end and mig.get("overlapDays") in (None, ""):
            d0 = ppm_fabric.deadline(end, 0, 0)
            mig = {**mig, "overlapDays": d0["daysLeft"] if d0 else None}
        inv = self._tableau_for_planner() if mig.get("tableauFromExport") else None  # the assessed effort comes from the server's own copy, not from the browser
        plan["migration"] = ppm_fabric.estimate_migration(
            workspaces=mig.get("workspaces"), large_models=mig.get("largeModels"), gateways=mig.get("gateways"),
            cross_region=mig.get("crossRegion"), fabric_items=mig.get("fabricItems"), overlap_days=mig.get("overlapDays"),
            tableau_workbooks=mig.get("tableauWorkbooks"), tableau_extracts=mig.get("tableauExtracts"), tableau_days=inv["elapsedDays"] if inv else None)
        included = bool((self._premium_end() or {}).get("overlapIncluded"))
        plan["deadline"] = ppm_fabric.deadline(end, like["annualPaygUsd"] / 12, plan["migration"]["estimatedDays"], overlap_included=included) if end else None
        return plan

    def _query_tables(self):
        if getattr(self, "_tables", None) is None:
            self._tables = [ppm_query.Table(d["id"], d["name"], n, s, d.get("uploaded", ""))
                            for d in ppm_ingest.load_all(self.data_dir) for n, s in d["sheets"].items()]
        return self._tables

    def _verdict_index(self):
        """UPN -> verdict, so a search can filter on 'disagreements' or 'disabled'."""
        lic, directory = self.data.get("licensing"), self.data.get("_directory")
        if not lic and not directory:
            return {}
        out = {}
        for t in self._query_tables():
            if t.profile != "renewal-decisions" or t.i_upn is None:
                continue
            try:
                res = ppm_reconcile.reconcile({"columns": t.columns, "rows": t.rows}, lic, directory=directory, top=None,
                                              usage_index=self.usage_index())
            except ValueError:
                continue
            for r in res["rows"]:
                key = str(r.get("upn", "")).strip().lower()
                if not key:
                    continue
                prev = out.get(key)
                if not prev or r.get("confidence", 0) > prev.get("confidence", 0):
                    out[key] = {"verdict": r["verdict"], "confidence": r.get("confidence", 0),
                                "disabled": any(e["signal"] == "Account disabled" for e in r.get("evidence", []))}
        return out

    def search_uploads(self, question, limit=100):
        tables = self._query_tables()
        if not tables:
            raise ApiError(404, "Upload an export first, then search it.")
        parsed = ppm_query.parse(question)
        needs = {"verdict", "disabled"} & set(parsed["filters"])
        return ppm_query.search(tables, question, limit, self._verdict_index() if needs else None)

    def person(self, name, limit=50):
        tables = self._query_tables()
        if not tables:
            raise ApiError(404, "Upload an export first, then search it.")
        return ppm_query.people(tables, name, limit)

    def latest(self, product):
        """What happened most recently in one product, from the newest events already collected (the panel at the top of each product's main page)."""
        try:
            out = ppm_latest.build(str(product), self.data, self.usage_index() if product == "dynamics" else None)
        except ValueError as e:
            raise ApiError(400, str(e)) from None
        out["asOf"] = self.data_as_of()
        return out

    def govern_labels(self):
        """Purview sensitivity labels: definitions, labelled groups, label events from the audit log and Power BI, joined by ppm_labels."""
        tg = self.data.get("azuretags")
        t = (tg or {}).get("totals")
        out = ppm_labels.view(self.data, t)
        out["asOf"] = out.get("asOf") or self.data_as_of()
        return out

    def govern_tags(self):
        """Azure resource tags: what the azuretags module read, with the Purview label names beside the standard tag values."""
        out = ppm_tags.view(self.data)
        if out is None or (self.status.get("azuretags") or {}).get("state") == "error":  # an earlier read must not stand in for one that failed
            raise ApiError(404, "Azure resource tags have not been collected yet.")
        return out

    def usage_index(self):
        """Per-product sign-in evidence: the live collector plus any uploaded Entra sign-in logs."""
        live = (self.data.get("productusage") or {}).get("products")
        return ppm_signins.merge(ppm_signins.from_uploads(self.data_dir, ppm_ingest.load_all), live)

    def _people(self):
        d = self.data
        lic = (d.get("licensing") or {}).get("users", [])
        directory = self._directory()
        if not directory and not lic:
            raise ApiError(409, "No live data yet. Run a sync first, then look people up.")
        return directory, lic, d.get("_usage_users"), d.get("_audit_users"), d.get("_pbi_users"), self.usage_index()

    def people_search(self, q):
        return {"results": ppm_people.search(self._people()[0], q)}

    def find_people(self, body):
        """Answer "who reports to X, holds licence Y, has not signed in...": a typed question and/or the page's own fields, read against the Entra directory."""
        directory = self._directory()
        if not directory:
            raise ApiError(409, "No live data yet. Run a sync first, then ask about people.")
        body = body if isinstance(body, dict) else {}
        q = str(body.get("q") or "")[:300]
        f, said = ppm_findpeople.parse_question(q) if q.strip() else ({}, [])
        for k in ("indirect", "includeGuests"):
            if k in body:
                f[k] = bool(body[k])
        for k in ("dept", "title", "search"):
            if str(body.get(k) or "").strip():
                f[k] = str(body[k]).strip()[:80]
        if body.get("status") in ("enabled", "disabled", "any"):
            f["status"] = body["status"]
        if body.get("inactiveDays") not in (None, "", 0, "0"):
            try:
                f["inactiveDays"] = max(1, min(int(body["inactiveDays"]), 3650))
            except (TypeError, ValueError):
                pass
        elif "inactiveDays" in body:
            f.pop("inactiveDays", None)
        for k in ("licences", "without"):
            if isinstance(body.get(k), list):
                f[k] = [str(x).strip()[:40] for x in body[k][:6] if str(x).strip()]
                if not f[k]:
                    f.pop(k)
        known = ppm_findpeople.managers_known(directory)
        ids = [i for i in (body.get("reportsToIds") or []) if isinstance(i, str) and i in directory][:ppm_findpeople.MAX_MANAGERS]
        text = str(body.get("reportsTo") or f.get("reportsTo") or "").strip()[:80]
        mod = next((m for m in self.describe().get("modules", []) if m["id"] == "licensing"), {})
        out = {"understood": said, "filters": {k: v for k, v in f.items() if k != "reportsTo"}, "reportsTo": text, "managersAvailable": known, "asOf": mod.get("lastSync"),
               "managers": [], "rows": [], "total": 0, "inScope": 0, "team": {}, "truncated": False, "message": ""}
        if ids or text:
            if not known:
                out["message"] = "Managers have not been read from the directory yet. They arrive with the next sync of the licensing data (Sync now, or the daily sync), then this question can be answered."
                return out
            people = [{"id": i, "name": directory[i].get("name", ""), "upn": directory[i].get("upn", ""), "title": directory[i].get("title", ""), "dept": directory[i].get("dept", ""),
                       "enabled": directory[i].get("enabled", True)} for i in ids] if ids else ppm_findpeople.resolve_people(directory, text)
            if not people:
                out["message"] = f"No one in the directory matches \"{text}\". Try the full name or the sign-in address."
                return out
            for p in people:
                p["direct"] = len(ppm_findpeople.team_of(directory, [p["id"]], False))
                p["all"] = len(ppm_findpeople.team_of(directory, [p["id"]], True))
            out["managers"] = people
            f["reportsToIds"] = [p["id"] for p in people]
        out.update(ppm_findpeople.find(directory, f))
        names = ", ".join(p["name"] for p in out["managers"][:3])
        bits = ([f"reports to {names}{' (all levels)' if f.get('indirect') else ''}"] if names else []) + [f"has {x}" for x in f.get("licences", [])] + [f"no {x}" for x in f.get("without", [])]
        out["summary"] = f"{'; '.join(bits) or 'everyone'}: {out['total']} found"
        return out

    def tenant_profile(self):
        """Headcounts read from Entra by the last licensing sync, for the Workspace profile."""
        directory = self.data.get("_directory")
        if not directory:
            raise ApiError(404, "No Entra directory has been read yet.")
        out = ppm_people.tenant_counts(directory)
        mod = next((m for m in self.describe().get("modules", []) if m["id"] == "licensing"), {})
        out["asOf"] = mod.get("lastSync")
        out["totalUsersReported"] = (self.data.get("licensing") or {}).get("totalUsers")
        return out

    def workspace_suggest(self):
        """Everything the Workspace profile and rate card can be filled from: the Entra headcounts and the newest spend workbook."""
        try:
            tenant = self.tenant_profile()
        except ApiError:
            tenant = None
        up = os.path.join(self.data_dir, "uploads")
        try:
            key = tuple(sorted((f, os.stat(os.path.join(up, f)).st_mtime_ns) for f in os.listdir(up)))
        except OSError:
            key = ()
        if getattr(self, "_spend_cache", (None, None))[0] != key:
            self._spend_cache = (key, ppm_workspace.licence_spend(ppm_ingest.load_all(self.data_dir)))
        spend = self._spend_cache[1]
        if not tenant and not spend:
            raise ApiError(404, "No Entra directory or spend workbook has been read yet.")
        return {"tenant": tenant, "spend": spend}

    def person_profile(self, upn, deep=True):
        """One person. `deep` False leaves out the parts that call Microsoft (workstations, groups and their analysis): they come from person_part, so the page can open at once."""
        directory, lic, usage, audit, pbi, signins = self._people()
        p = ppm_people.profile(upn, directory, lic, usage, audit, pbi, signins)
        if not p:
            raise ApiError(404, "No one with that address is in the directory.")
        try:
            p["workbook"] = ppm_query.people(self._query_tables(), p["upn"], 20)["results"]
        except ApiError:
            p["workbook"] = []
        if deep:
            p["groups"] = self._groups(p.get("id"))
            p["devices"] = self._devices(p.get("id"))
        else:
            p["deferred"] = ["devices", "groups"]
        return p

    def person_part(self, upn, part):
        """One slow part of a person's profile: devices; groups-quick (the list only); groups-sizes (how widely each is held); groups (and the people with the same access)."""
        key = str(upn or "").strip().lower()
        uid = next((i for i, u in self._directory().items() if str(u.get("upn", "")).lower() == key), None)
        if not uid:
            raise ApiError(404, "No one with that address is in the directory.")
        if part == "devices":
            return {"devices": self._devices(uid), "_mail": self._directory()[uid].get("mail", "")}
        depth = {"groups-quick": "quick", "groups-sizes": "sizes", "groups": "full"}.get(part)
        if depth:
            return {"groups": self._groups(uid, depth)}
        raise ApiError(400, "That part of a profile does not exist.")

    def _devices(self, uid):
        """The workstations known for one person, read from Entra (and Intune when permitted) when asked for and cached for ten minutes."""
        hit = self._device_cache.get(uid)
        if hit and time.time() - hit[0] < 600:
            return hit[1]
        try:
            if not uid:
                raise ApiError(0, "this person has no directory id")
            if self.demo:
                out = ppm_devices.demo(uid)
            elif not self.auth or self.error:
                raise ApiError(0, "Platform Manager is not connected to the tenant")
            else:
                out = ppm_devices.collect(C.Ctx(self.auth, self.cfg, self.data), uid)
        except ApiError as e:
            return {"available": False, "reason": f"Workstations could not be read ({e})."}
        if len(self._device_cache) > 500:
            self._device_cache.clear()
        self._device_cache[uid] = (time.time(), out)
        return out

    def _groups(self, uid, depth="full"):
        """Group memberships of one person, read from Graph when asked for (not collected for everyone) and cached for ten minutes.
        `depth` quick is the list with whatever sizes are already cached; sizes adds how widely each group is held; full adds the people with the same access.
        A shorter answer has `pending` set and is not kept: the full one is."""
        hit = self._group_cache.get(uid)
        if hit and time.time() - hit[0] < 600:
            return hit[1]
        if depth != "full":
            return self._read_groups(uid, depth)
        with self._group_locks.setdefault(uid, threading.Lock()):  # a reload while the first read is running waits for it instead of starting another
            hit = self._group_cache.get(uid)
            if hit and time.time() - hit[0] < 600:
                return hit[1]
            return self._read_groups(uid, depth)

    def _read_groups(self, uid, depth):
        try:
            if self.demo:
                found, direct = ppm_demo.groups_for(uid)
            elif not self.auth or self.error:
                raise ApiError(0, "not connected")
            else:
                found, direct = C.user_groups(C.Ctx(self.auth, self.cfg, self.data), uid)
        except ApiError as e:
            return {"available": False, "reason": f"Group membership could not be read ({e}). It needs the Graph permission GroupMember.Read.All or Directory.Read.All."}
        out = ppm_people.groups_view(found, direct)
        if depth == "quick":
            now = time.time()
            known = {i["id"]: self._gstat_cache[i["id"]][1] for i in out["items"] if self._gstat_cache.get(i["id"]) and now - self._gstat_cache[i["id"]][0] < 3600}
            directory = self._directory()
            total = (self.data.get("licensing") or {}).get("totalUsers") or (ppm_demo.DEMO_TOTAL_USERS if self.demo else len(directory))
            ppm_groups.classify(out["items"], known, total)
            out.update(categories=ppm_groups.categories(out["items"]), peers=None, insights=[], totalUsers=total, notes=[], pending="sizes",
                       thresholds={"defaultPct": ppm_groups.DEFAULT_PCT, "sharedMin": ppm_groups.SHARED_MIN, "closePct": ppm_groups.CLOSE_PCT})
            return out
        try:
            self._analyse_groups(uid, out, peers=depth == "full")
        except ApiError as e:
            ppm_groups.classify(out["items"], {}, 0)
            out.update(categories=ppm_groups.categories(out["items"]), peers=None, insights=[], totalUsers=None,
                       notes=[f"How widely each group is held could not be read ({e}). Sizes need Group.Read.All or Directory.Read.All."])
        if depth == "full":
            self._group_cache[uid] = (time.time(), out)
        return out

    def _group_reads(self, ids, cache, ttl, demo_read, live_read):
        """Per-group reads with a cache shared by everyone, so the next person's overlapping groups cost nothing."""
        now, got = time.time(), {}
        todo = [i for i in ids if not (cache.get(i) and now - cache[i][0] < ttl)]
        if todo:
            fresh = demo_read(todo) if self.demo else live_read(C.Ctx(self.auth, self.cfg, self.data), todo)
            for i, v in fresh.items():
                if not (isinstance(v, dict) and v.get("errors")):
                    cache[i] = (now, v)
                got[i] = v
        got.update({i: cache[i][1] for i in ids if i not in got and i in cache})
        return got

    def _analyse_groups(self, p_id, view, peers=True):
        """Classify each group by how widely it is held, then (when `peers`) find the people with the same non-default groups."""
        items = view["items"]
        ids = [i["id"] for i in items]
        stats = self._group_reads(ids, self._gstat_cache, 3600, ppm_demo.group_stats, C.group_stats)
        directory = self._directory()
        total = (self.data.get("licensing") or {}).get("totalUsers") or (ppm_demo.DEMO_TOTAL_USERS if self.demo else len(directory))
        ppm_groups.classify(items, stats, total)
        view["categories"] = ppm_groups.categories(items)
        view["totalUsers"] = total
        errors = sorted({e for s in stats.values() for e in s.get("errors", [])})
        view["notes"] = ([f"Some group details could not be read, so those groups may be unsized or missing licences and roles ({errors[0]}). "
                          "Sizes need Group.Read.All or Directory.Read.All; roles need RoleManagement.Read.Directory."] if errors else [])
        compare = [{"id": i["id"], "name": i["name"]} for i in items if i["tier"] not in ("default", "unknown")]
        view["thresholds"] = {"defaultPct": ppm_groups.DEFAULT_PCT, "sharedMin": ppm_groups.SHARED_MIN, "closePct": ppm_groups.CLOSE_PCT}
        if not peers:
            view.update(peers=None, insights=ppm_groups.insights(items, None), pending="peers")
            return
        size = {i["id"]: i["size"] for i in items}
        readable = [c["id"] for c in compare if size[c["id"]] is not None and size[c["id"]] <= ppm_groups.MEMBER_READ_CAP]
        members = self._group_reads(readable, self._gmem_cache, 1800,
                                    lambda g: ppm_demo.group_members(g, list(directory)), lambda c, g: C.group_members(c, g, ppm_groups.MEMBER_READ_CAP)) if readable else {}
        view["peers"] = ppm_groups.peers(p_id, compare, members, directory)
        view["insights"] = ppm_groups.insights(items, view["peers"])
        view["thresholds"] = {"defaultPct": ppm_groups.DEFAULT_PCT, "sharedMin": ppm_groups.SHARED_MIN, "closePct": ppm_groups.CLOSE_PCT}

    def _audit_detail(self):
        """Per-person audit detail, with any Copilot history imported from a Purview export applied to the people it was imported for."""
        d = self.data.get("_audit_detail")
        store = None if self.demo else ppm_copilot_import.load(self.data_dir)
        if not store or d is None:
            return d
        key = (store.get("_mtime"), id(d))
        if self._import_cache[0] != key:
            self._import_cache = (key, ppm_copilot_import.overlay(d, store))
        return self._import_cache[1]

    def _view_sources(self):
        directory, lic, usage, audit, pbi, signins = self._people()
        d = self.data
        return {"directory": directory, "lic": lic, "usage": usage, "usage_fail": d.get("_usage_fail"), "audit": audit, "audit_detail": self._audit_detail(),
                "pbi": pbi, "pbi_detail": d.get("_pbi_detail"), "pbi_days": len((d.get("powerbi") or {}).get("perDay") or []) or None,
                "signins": signins, "platform": d.get("platform"), "flowruns": ppm_flowhistory.combine(d.get("_flowruns"), d.get("_flowhistory")),
                "pricing": self.cfg.get("pricing")}

    def person_product(self, product, upn):
        """One person's activity inside one product: what they built, ran, opened or changed, and what went wrong."""
        try:
            v = ppm_peopleviews.view(product, upn, self._view_sources())
        except ValueError as e:
            raise ApiError(400, str(e)) from None
        if not v:
            raise ApiError(404, "No one with that address is in the directory.")
        return v

    def copilot_compare(self, upn, who=None):
        """An AI read of one person's Copilot use against their peers. Only aggregated numbers are sent to the model: no name, address or other person's data."""
        src = self._view_sources()
        key = str(upn or "").strip().lower()
        mine = ppm_copilot.comparable(((src.get("audit_detail") or {}).get(key) or {}).get("copilot"))
        comp = ppm_copilot.compare(src.get("audit_detail"), src.get("directory"), key, mine) if mine else None
        if not comp:
            raise ApiError(404, "There is no Copilot usage to compare for this person yet.")
        facts = ppm_copilot.facts(mine, comp, bool((self.cfg.get("ai") or {}).get("includePersonalData")))
        return ppm_ai.copilot_compare(self.provider(who, "copilotcoach"), facts)

    def person_products(self, upn):
        """Headline numbers and the first problems of every product, for the overview lookup."""
        out = ppm_peopleviews.summaries(upn, self._view_sources())
        if not out:
            raise ApiError(404, "No one with that address is in the directory.")
        return {"products": out}

    def my_insights(self, upn):
        """The signed-in person's own overview: their footprint across products against their department and job-title peers (aggregates only)."""
        src = self._view_sources()
        key = (tuple(st.get("lastSync") for st in self.status.values()), tuple(sorted((k, str(v.get("at"))) for k, v in self.pull_status().items())),
               ppm_signins._cache.get("key"))  # a new sync or pull, or a new sign-in upload, changes what everyone's activity is
        if self._mine_cache[0] != key:
            self._mine_cache = (key, ppm_mine.build_index(src))
        mods = self.cfg.get("modules") or {}
        windows = {k: v for k, v in {
            "m365": (mods.get("purview") or {}).get("auditDays"), "sharepoint": (mods.get("purview") or {}).get("auditDays"),
            "copilot": (mods.get("purview") or {}).get("auditDays"), "powerplatform": (mods.get("usage") or {}).get("days"),
            "powerbi": (mods.get("powerbi") or {}).get("activityDays"), "dynamics": (mods.get("productusage") or {}).get("days")}.items() if v}
        out = ppm_mine.build(upn, src, self._mine_cache[1], windows)
        if not out:
            raise ApiError(404, "Your account is not in the directory data collected so far, so there is nothing to show yet.")
        out["asOf"] = self.data_as_of()
        return out

    def e7_evidence(self):
        """Licence holdings and Copilot use for the Microsoft 365 E7 decision. Uses the live audit detail, not an imported history, so everyone is read over the same days."""
        directory = self._directory()
        if not directory:
            raise ApiError(409, "No live data yet. Run a sync first.")
        d = self.data
        return ppm_e7.evidence(directory, d.get("_audit_detail"), (d.get("licensing") or {}).get("users", []), d.get("_usage_users"), self.pull_status().get("copilot"))

    def people_usage(self, product):
        directory, lic, usage, audit, pbi, signins = self._people()
        try:
            out = ppm_people.usage_table(product, directory, lic, usage, audit, pbi, signins)
        except ValueError as e:
            raise ApiError(400, str(e)) from None
        if product == "copilot" and out.get("available"):
            held = [r for r in out["rows"] if any("copilot" in s.lower() for s in r["licences"])]
            out["spend"] = ppm_copilot.spend(self.cfg.get("pricing"), len(held), sum(1 for r in held if not r["last"]))
            out["artifacts"] = ppm_copilot.organisation(self._audit_detail())
        return out

    def _decision_sheet(self, ds_id, sheet):
        ds = ppm_ingest.load(self.data_dir, ds_id)
        if not ds:
            raise ApiError(404, "That upload is no longer available.")
        if sheet is None:
            sheet = next((n for n, s in ds["sheets"].items() if s["profile"] == "renewal-decisions"), None)
            if not sheet:
                raise ApiError(400, "No sheet in that upload has both a UPN column and a decision column.")
        s = ds["sheets"].get(sheet)
        if not s:
            raise ApiError(404, "That sheet is not in this upload.")
        return ds, sheet, s

    @staticmethod
    def _idle_days(days):
        try:
            return max(30, min(int(days or 365), 3650))
        except (TypeError, ValueError):
            raise ApiError(400, "Days must be a whole number.") from None

    def decision_insights(self, ds_id, sheet=None, days=365):
        """Statistics, insight tiles and high-risk recommendations read from the workbook's decision rows."""
        ds, sheet, s = self._decision_sheet(ds_id, sheet)
        try:
            res = ppm_insights.analyse(s, self._idle_days(days))
        except ValueError as e:
            raise ApiError(400, str(e)) from None
        res.update(dataset=ds["id"], name=ds["name"], sheet=sheet)
        return res

    def check_decisions(self, ds_id, sheet=None, limit=None, insight=None, days=365):
        """Vote on the decisions in an uploaded sheet using live tenant data.

        With `insight`, only the rows behind that insight tile are checked, so a tile and its drill-down agree.
        """
        ds, sheet, s = self._decision_sheet(ds_id, sheet)
        idle = self._idle_days(days)
        lic, directory = self.data.get("licensing"), self.data.get("_directory")
        usage = self.usage_index()
        if not lic and not directory and not insight and not usage:
            raise ApiError(409, "No live data yet. Run a sync first, then check the decisions against it.")
        top = 1000
        if insight:
            if insight not in ppm_insights.INSIGHTS:
                raise ApiError(400, "Unknown insight.")
            tags = ppm_insights.tag_rows(s, idle)
            s = {"columns": s["columns"], "rows": [r for i, r in enumerate(s["rows"]) if tags.get(i) == insight]}
            top = None
        try:
            res = ppm_reconcile.reconcile(s, lic, limit=limit, directory=directory, top=top, idle_days=idle, usage_index=usage)
        except ValueError as e:
            raise ApiError(400, str(e)) from None
        res.update(dataset=ds["id"], name=ds["name"], sheet=sheet, liveData=bool(lic or directory), usageSources=ppm_signins.summarise(usage))
        if insight:
            tone, trend, title = ppm_insights.INSIGHTS[insight]
            res["insight"] = {"id": insight, "title": title, "tone": tone, "trend": trend, "idleDays": idle}
        return res
