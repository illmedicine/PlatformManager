"""Contracts Management: vendors, contracts, the documents behind them, and what they say when read together.

A person uploads any document (Renewal documents). It is read (ppm_contractdoc: rules always, the model when AI is on), the person reviews and
corrects what was found, and files it: a vendor and a contract are added to the register, linked to the document. Nothing is filed until a person
confirms it. `insights()` then reads the whole register: renewal and notice deadlines, risk flags, spend by vendor and category, overlapping vendors,
and gaps (no owner, no document, PHI with no business associate agreement).

Files live in <data>/contractmgmt (git-ignored, like every uploaded file): registry.json, artifacts/<id>.json and files/<id>.<ext>.
Routes under /api/contractmgmt/ are open to the contracts role and above; every filing, change and removal is an audit event.
"""
import json
import logging
import os
import re
import threading
import uuid
from datetime import date, datetime, timedelta, timezone

import ppm_contractdoc as D
import ppm_ocr
from ppm_http import ApiError

log = logging.getLogger("ppm.contractmgmt")

MAX_FILE = 25 * 1024 * 1024
MAX_ARTIFACTS = 500
MAX_VENDORS = 2000
MAX_CONTRACTS = 5000
KEEP_TEXT = 120_000
SOURCES = ("upload", "manual", "servicenow", "microsoft-renewal")


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _id():
    return uuid.uuid4().hex[:12]


def _d(s):
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


# ------------------------------------------------------------------ store

class Store:
    """The register and the documents, on disk (or in memory for the demo)."""

    def __init__(self, base=None):
        self.base, self.lock = base, threading.RLock()
        self.reg = {"vendors": [], "contracts": [], "assessments": [], "events": []}
        self.arts = {}
        self.blobs = {}
        if base:
            for sub in ("artifacts", "files"):
                os.makedirs(os.path.join(base, sub), exist_ok=True)
            try:
                with open(os.path.join(base, "registry.json"), encoding="utf-8") as f:
                    self.reg.update(json.load(f))
            except (OSError, ValueError):
                pass
            for n in os.listdir(os.path.join(base, "artifacts")):
                if n.endswith(".json"):
                    try:
                        with open(os.path.join(base, "artifacts", n), encoding="utf-8") as f:
                            a = json.load(f)
                        self.arts[a["id"]] = a
                    except (OSError, ValueError, KeyError):
                        log.warning("unreadable artifact record %s", n)

    # ---- persistence
    def _write(self, path, obj):
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, separators=(",", ":"))
        os.replace(tmp, path)

    def save_reg(self):
        if self.base:
            self._write(os.path.join(self.base, "registry.json"), self.reg)

    def save_art(self, a):
        if self.base:
            self._write(os.path.join(self.base, "artifacts", a["id"] + ".json"), a)

    def put_file(self, a, blob):
        if self.base:
            with open(os.path.join(self.base, "files", a["id"] + a["ext"]), "wb") as f:
                f.write(blob)
        else:
            self.blobs[a["id"]] = blob

    def get_file(self, a):
        if self.base:
            try:
                with open(os.path.join(self.base, "files", a["id"] + a["ext"]), "rb") as f:
                    return f.read()
            except OSError:
                return None
        return self.blobs.get(a["id"])

    def drop_art(self, a):
        self.arts.pop(a["id"], None)
        if self.base:
            for p in (os.path.join(self.base, "artifacts", a["id"] + ".json"), os.path.join(self.base, "files", a["id"] + a["ext"])):
                try:
                    os.remove(p)
                except OSError:
                    pass
        self.blobs.pop(a["id"], None)

    def event(self, who, what, target="", detail=""):
        self.reg["events"] = ([{"time": _now(), "by": who or "", "what": what, "target": target, "detail": detail[:200]}] + self.reg["events"])[:300]


# ------------------------------------------------------------------ the register

def _find(lst, i):
    return next((x for x in lst if x["id"] == i), None)


def vendor_by_name(reg, name):
    n = re.sub(r"[^a-z0-9]+", "", (name or "").lower())
    if not n:
        return None
    for v in reg["vendors"]:
        names = [v["name"]] + (v.get("aliases") or [])
        if any(re.sub(r"[^a-z0-9]+", "", x.lower()) == n for x in names):
            return v
    return None


def upsert_vendor(reg, data, who, source="manual"):
    clean = D.clean_vendor(data)
    if not clean.get("name"):
        raise ApiError(400, "A vendor needs a name.")
    existing = _find(reg["vendors"], data.get("id")) if data.get("id") else vendor_by_name(reg, clean["name"])
    if existing:
        existing.update(clean)
        existing["updatedAt"], existing["updatedBy"] = _now(), who or ""
        return existing, False
    if len(reg["vendors"]) >= MAX_VENDORS:
        raise ApiError(400, "The register holds as many vendors as it can.")
    v = {"id": _id(), "category": "Other", "status": "Active", "criticality": "Medium", "dataSensitivity": "None", "aliases": [], **clean,
         "sources": [source], "createdAt": _now(), "createdBy": who or ""}
    reg["vendors"].append(v)
    return v, True


def upsert_contract(reg, data, who, vendor_id, source="manual", artifact_id=None):
    clean = D.clean_contract(data)
    if not _find(reg["vendors"], vendor_id):
        raise ApiError(400, "Choose the vendor this contract belongs to.")
    if not (clean.get("title") or clean.get("number")):
        clean["title"] = "Untitled contract"
    existing = _find(reg["contracts"], data.get("id")) if data.get("id") else None
    if existing:
        for k in ("title", "number", "type", "paymentTerms", "liabilityCap", "governingLaw", "dataLocation", "slaSummary", "licenceMetric", "owner", "department", "notes",
                  "effectiveDate", "endDate", "renewalDate", "annualValue", "totalValue", "priceEscalatorPct", "termMonths", "noticeDays", "licenceQuantity", "autoRenew",
                  "terminationForConvenience", "hasBaa", "dataSensitivity", "status", "currency"):
            if k in clean:
                existing[k] = clean[k]
            elif k in data and data[k] in (None, ""):
                existing.pop(k, None)
        existing["vendorId"] = vendor_id
        existing["updatedAt"], existing["updatedBy"] = _now(), who or ""
        if artifact_id and artifact_id not in existing["artifactIds"]:
            existing["artifactIds"].append(artifact_id)
        return existing, False
    if len(reg["contracts"]) >= MAX_CONTRACTS:
        raise ApiError(400, "The register holds as many contracts as it can.")
    c = {"id": _id(), "vendorId": vendor_id, "status": "Active", "currency": "USD", **clean, "artifactIds": [artifact_id] if artifact_id else [],
         "source": source if source in SOURCES else "manual", "createdAt": _now(), "createdBy": who or ""}
    reg["contracts"].append(c)
    return c, True


# ------------------------------------------------------------------ what the register says when read together

def derive(c, today):
    """Dates and flags for one contract: days to the end, the last day to give notice, a state, and why it is risky."""
    end, renew = _d(c.get("endDate")), _d(c.get("renewalDate"))
    due = renew or end
    notice = c.get("noticeDays")
    notice_by = due - timedelta(days=notice) if due is not None and notice is not None else None
    to_end = (due - today).days if due else None
    to_notice = (notice_by - today).days if notice_by else None
    status = c.get("status", "Active")
    if status in ("Terminated", "Draft"):
        state = status.lower()
    elif due is None:
        state = "no-date"
    elif to_end < 0:
        state = "past-end"
    elif c.get("autoRenew") and to_notice is not None and to_notice < 0:
        state = "locked-in"
    elif to_notice is not None and to_notice <= 30:
        state = "notice-due"
    elif to_end <= 90:
        state = "renewing-soon"
    elif to_end <= 180:
        state = "watch"
    else:
        state = "ok"
    flags = []
    add = lambda level, code, text: flags.append({"level": level, "code": code, "text": text})  # noqa: E731
    if status == "Active":
        if state == "past-end":
            add("high", "past-end", f"The end date passed {abs(to_end)} days ago and the contract is still marked active.")
        if state == "locked-in":
            add("high", "locked-in", f"Auto-renews, and the {notice}-day notice window closed {abs(to_notice)} days ago: it renews again unless the vendor agrees otherwise.")
        elif state == "notice-due":
            add("high", "notice-due", f"The last day to give {notice}-day notice is in {to_notice} days ({notice_by.isoformat()}).")
        if state == "no-date":
            add("medium", "no-date", "No end or renewal date is recorded, so nothing will warn anyone before it renews.")
        if c.get("autoRenew") and (notice or 0) >= 90:
            add("medium", "long-notice", f"Auto-renews and needs {notice} days' notice, which is easy to miss.")
        if c.get("autoRenew") and notice is None:
            add("medium", "notice-unknown", "Auto-renews, but the notice period is not recorded.")
        if (c.get("priceEscalatorPct") or 0) > 5:
            add("medium", "escalator", f"Price rises {c['priceEscalatorPct']:g}% a year.")
        if c.get("terminationForConvenience") is False and (c.get("annualValue") or 0) >= 100_000:
            add("medium", "no-exit", "No right to end it early, on a contract worth $100,000 or more a year.")
        if not c.get("owner"):
            add("low", "no-owner", "No contract owner is recorded.")
        if not c.get("artifactIds"):
            add("low", "no-document", "No signed document is attached.")
    return {"daysToDue": to_end, "noticeBy": notice_by.isoformat() if notice_by else None, "daysToNotice": to_notice, "state": state, "flags": flags}


def _score(flags):
    s = sum({"high": 3, "medium": 2, "low": 1}[f["level"]] for f in flags)
    return "high" if s >= 5 else "medium" if s >= 2 else "low"


def insights(reg, today=None):
    """Everything the Vendors & contracts page shows, worked out from the register alone."""
    today = today or datetime.now(timezone.utc).date()
    vendors = {v["id"]: v for v in reg["vendors"]}
    rows, by_vendor = [], {}
    for c in reg["contracts"]:
        v = vendors.get(c["vendorId"])
        if not v:
            continue
        dv = derive(c, today)
        v_flags = list(dv["flags"])
        if v.get("dataSensitivity") == "PHI" and c.get("status", "Active") == "Active" and c.get("hasBaa") is not True:
            v_flags.append({"level": "high", "code": "no-baa", "text": "This vendor handles PHI and no business associate agreement is recorded on this contract."})
        row = {**c, **dv, "flags": v_flags, "risk": _score(v_flags), "vendorName": v["name"], "category": v.get("category", "Other")}
        rows.append(row)
        by_vendor.setdefault(v["id"], []).append(row)
    active = [r for r in rows if r.get("status", "Active") == "Active"]
    usd = [r for r in active if r.get("currency", "USD") == "USD"]
    annual = sum(r.get("annualValue") or 0 for r in usd)

    def due_value(days):
        return round(sum(r.get("annualValue") or 0 for r in usd if r["daysToDue"] is not None and 0 <= r["daysToDue"] <= days), 2)

    vend_rows = []
    for v in reg["vendors"]:
        cs = by_vendor.get(v["id"], [])
        ac = [r for r in cs if r.get("status", "Active") == "Active"]
        nxt = min((r["daysToDue"] for r in ac if r["daysToDue"] is not None and r["daysToDue"] >= 0), default=None)
        worst = max((r["risk"] for r in ac), key=["low", "medium", "high"].index, default="low")
        assessed = [a for a in reg["assessments"] if a["vendorId"] == v["id"]]
        vend_rows.append({**v, "contracts": len(ac), "annualValue": round(sum(r.get("annualValue") or 0 for r in ac if r.get("currency", "USD") == "USD"), 2), "nextDueDays": nxt,
                          "risk": worst, "flags": sum(len(r["flags"]) for r in ac), "assessed": bool(assessed),
                          "assessmentRating": (sorted(assessed, key=lambda a: a["createdAt"])[-1]["rating"] if assessed else None)})
    cats = {}
    for v in vend_rows:
        k = v.get("category") or "Other"
        e = cats.setdefault(k, {"category": k, "vendors": 0, "annualValue": 0.0})
        e["vendors"] += 1
        e["annualValue"] = round(e["annualValue"] + v["annualValue"], 2)
    months = {}
    for r in usd:
        due = _d(r.get("renewalDate") or r.get("endDate"))
        if due and 0 <= (due - today).days <= 365:
            e = months.setdefault(due.strftime("%Y-%m"), {"month": due.strftime("%Y-%m"), "count": 0, "value": 0.0})
            e["count"] += 1
            e["value"] = round(e["value"] + (r.get("annualValue") or 0), 2)
    timeline = []
    y, m = today.year, today.month
    for _ in range(12):
        k = f"{y}-{m:02d}"
        timeline.append(months.get(k, {"month": k, "count": 0, "value": 0.0}))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    actions = []
    for r in active:
        top = next((f for f in r["flags"] if f["code"] in ("past-end", "locked-in", "notice-due")), None)
        if top:
            actions.append({"contractId": r["id"], "vendorId": r["vendorId"], "vendor": r["vendorName"], "title": r.get("title"), "level": top["level"], "text": top["text"], "days": r["daysToNotice"] if r["daysToNotice"] is not None else r["daysToDue"]})
        elif r["state"] == "renewing-soon":
            actions.append({"contractId": r["id"], "vendorId": r["vendorId"], "vendor": r["vendorName"], "title": r.get("title"), "level": "medium", "text": f"Renews in {r['daysToDue']} days ({r.get('renewalDate') or r.get('endDate')}).", "days": r["daysToDue"]})
    actions.sort(key=lambda a: (a["level"] != "high", a["days"] if a["days"] is not None else 9999))
    top_sorted = sorted(vend_rows, key=lambda v: -v["annualValue"])
    total_v = sum(v["annualValue"] for v in vend_rows) or 0
    overlaps = [{"category": k, "vendors": [v["name"] for v in vend_rows if (v.get("category") or "Other") == k and v["contracts"]]} for k in cats if k != "Other"]
    overlaps = [o for o in overlaps if len(o["vendors"]) >= 2]
    gaps = {"noOwner": sum(1 for v in reg["vendors"] if v.get("status", "Active") == "Active" and not v.get("owner")),
            "noDocument": sum(1 for r in active if not r.get("artifactIds")),
            "noAssessment": sum(1 for v in vend_rows if v["contracts"] and not v["assessed"]),
            "phiNoBaa": sum(1 for r in active if any(f["code"] == "no-baa" for f in r["flags"]))}
    notes = []
    for a in actions[:3]:
        notes.append({"level": a["level"], "text": f"{a['vendor']}: {a['text']}", "vendorId": a["vendorId"]})
    if total_v and top_sorted:
        t5 = sum(v["annualValue"] for v in top_sorted[:5])
        if top_sorted[0]["annualValue"] / total_v >= 0.4:
            notes.append({"level": "medium", "text": f"{top_sorted[0]['name']} is {round(100 * top_sorted[0]['annualValue'] / total_v)}% of recorded yearly spend: a heavy dependence on one vendor.", "vendorId": top_sorted[0]["id"]})
        elif t5 / total_v >= 0.8 and len(top_sorted) > 5:
            notes.append({"level": "low", "text": f"The top five vendors are {round(100 * t5 / total_v)}% of recorded yearly spend.", "vendorId": None})
    for o in overlaps[:3]:
        notes.append({"level": "low", "text": f"{len(o['vendors'])} vendors supply {o['category']} ({', '.join(o['vendors'][:4])}): ask whether one would do.", "vendorId": None})
    if gaps["phiNoBaa"]:
        notes.append({"level": "high", "text": f"{gaps['phiNoBaa']} active contract(s) with a PHI vendor have no business associate agreement recorded.", "vendorId": None})
    other = len([r for r in active if r.get("currency", "USD") != "USD"])
    return {"asOf": today.isoformat(),
            "totals": {"vendors": len(reg["vendors"]), "contracts": len(active), "annualValue": round(annual, 2), "due90": due_value(90), "due180": due_value(180), "due365": due_value(365),
                       "highRisk": sum(1 for r in active if r["risk"] == "high"), "actions": len(actions), "otherCurrency": other},
            "vendors": vend_rows, "contracts": rows, "categories": sorted(cats.values(), key=lambda c: -c["annualValue"]), "timeline": timeline, "actions": actions[:25],
            "overlaps": overlaps, "gaps": gaps, "notes": notes[:8],
            "concentration": {"top": top_sorted[0]["name"] if top_sorted and total_v else None, "topShare": round(100 * top_sorted[0]["annualValue"] / total_v) if top_sorted and total_v else 0,
                              "top5Share": round(100 * sum(v["annualValue"] for v in top_sorted[:5]) / total_v) if total_v else 0}}


# ------------------------------------------------------------------ assessment draft

CHECKS = (
    ("contract", "A signed contract is on file", lambda v, cs: bool(cs) and all(c.get("artifactIds") for c in cs)),
    ("owner", "A named business owner", lambda v, cs: bool(v.get("owner")) or any(c.get("owner") for c in cs)),
    ("term", "End or renewal date recorded", lambda v, cs: bool(cs) and all(c.get("endDate") or c.get("renewalDate") for c in cs)),
    ("notice", "Cancellation notice period recorded", lambda v, cs: bool(cs) and all(c.get("noticeDays") is not None for c in cs if c.get("autoRenew"))),
    ("exit", "A way out is recorded (termination for convenience)", lambda v, cs: any(c.get("terminationForConvenience") is True for c in cs)),
    ("liability", "Liability cap is recorded", lambda v, cs: any(c.get("liabilityCap") for c in cs)),
    ("baa", "Business associate agreement (needed when the vendor handles PHI)", lambda v, cs: v.get("dataSensitivity") != "PHI" or any(c.get("hasBaa") is True for c in cs)),
    ("sla", "Service level is recorded", lambda v, cs: any(c.get("slaSummary") for c in cs)),
    ("escalator", "Price increases are capped at 5% a year or less", lambda v, cs: all((c.get("priceEscalatorPct") or 0) <= 5 for c in cs)),
)


def assess_draft(reg, vendor_id):
    """A checklist worked out from what the register holds. Unknown is not the same as failed: it says what is not recorded."""
    v = _find(reg["vendors"], vendor_id)
    if not v:
        raise ApiError(404, "That vendor is not in the register.")
    cs = [c for c in reg["contracts"] if c["vendorId"] == vendor_id and c.get("status", "Active") == "Active"]
    items = []
    for key, text, test in CHECKS:
        try:
            ok = test(v, cs) if cs else False
        except (TypeError, ValueError):
            ok = False
        items.append({"key": key, "text": text, "status": "met" if ok else "gap", "note": ""})
    gaps = [i for i in items if i["status"] == "gap"]
    weight = {"baa": 3, "contract": 2, "exit": 2, "liability": 2, "notice": 2}
    score = sum(weight.get(i["key"], 1) for i in gaps)
    rating = "high" if score >= 6 or any(i["key"] == "baa" for i in gaps) else "medium" if score >= 3 else "low"
    return {"vendorId": vendor_id, "vendor": v["name"], "rating": rating, "items": items, "contracts": len(cs),
            "summary": f"{len(items) - len(gaps)} of {len(items)} checks are met from what is recorded." + (f" Not recorded or not met: {', '.join(i['text'].lower() for i in gaps[:4])}." if gaps else ""),
            "basis": "These checks read the register only. They show what is not recorded; they are not a security review."}


# ------------------------------------------------------------------ the service

class Service:
    def __init__(self, hub):
        self.hub = hub
        self.store = Store(None if hub.demo else os.path.join(hub.data_dir, "contractmgmt"))
        if hub.demo:
            _demo(self.store)

    # ---- artifacts
    def _public(self, a, full=False):
        out = {k: v for k, v in a.items() if k != "text"}
        out["textChars"] = len(a.get("text") or "")
        if full:
            out["excerpt"] = (a.get("text") or "")[:6000]
        return out

    def list_artifacts(self):
        return {"artifacts": [self._public(a) for a in sorted(self.store.arts.values(), key=lambda a: a["uploadedAt"], reverse=True)]}

    def get_artifact(self, aid):
        a = self.store.arts.get(aid)
        if not a:
            raise ApiError(404, "That artifact is not here.")
        return self._public(a, True)

    def add_artifact(self, name, blob, who):
        if len(self.store.arts) >= MAX_ARTIFACTS:
            raise ApiError(400, "The artifact store is full. Remove some that are no longer needed.")
        ext = os.path.splitext(name)[1].lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,8}", ext):
            ext = ".bin"
        try:
            kind, text, note = D.extract_text(name, blob)
        except ValueError as e:
            raise ApiError(400, str(e)) from None
        except Exception as e:  # noqa: BLE001 - a damaged file must never be a server error
            log.exception("artifact read failed")
            raise ApiError(400, f"That file could not be read ({type(e).__name__}).") from None
        found = D.rules(text, name)
        a = {"id": _id(), "name": os.path.basename(name)[:160], "ext": ext, "kind": kind, "bytes": len(blob), "uploadedBy": who or "", "uploadedAt": _now(), "status": "needs-review",
             "note": note, "text": text[:KEEP_TEXT], "extraction": {**found, "risks": [], "obligations": [], "keyDates": [], "summary": "", "method": "rules"}, "ai": "off", "linked": {}}
        a["extraction"]["confidence"] = D.confidence(a["extraction"])
        if self._ai_on():
            a["ai"] = "running"
        self.store.put_file(a, blob)
        self.store.arts[a["id"]] = a
        self.store.save_art(a)
        if a["ai"] == "running":
            threading.Thread(target=self._ai_pass, args=(a["id"], who, blob if kind == "Image" else None), daemon=True).start()
        return self._public(a, True)

    def _ai_on(self):
        if self.hub.demo:  # the demo model's answers are canned and would read as if they came from the document
            return False
        try:
            return bool(self.hub.ai_status().get("enabled"))
        except Exception:  # noqa: BLE001
            return False

    def _ai_pass(self, aid, who, image):
        a = self.store.arts.get(aid)
        if not a:
            return
        try:
            provider = self.hub.provider(who or None, "contracts")
            imgs = [image] if image and getattr(provider, "vision", lambda: False)() else None
            if not (a.get("text") or imgs):
                a["ai"] = "skipped"
                return
            ex = a["extraction"]
            model = D.ai_read(provider, a.get("text") or "", ex, a["name"], imgs)
            merged = D.merge({"docType": ex["docType"], "vendor": ex["vendor"], "contract": ex["contract"], "evidence": ex.get("evidence"), "parties": ex.get("parties")}, model)
            merged["method"] = "ai+rules"
            merged["confidence"] = D.confidence(merged)
            a["extraction"] = merged
            a["ai"] = "done"
        except (ApiError, ValueError, TypeError, KeyError) as e:
            log.info("artifact AI read skipped: %s", e)
            a["ai"], a["aiNote"] = "failed", str(e)[:200]
        except Exception as e:  # noqa: BLE001 - a background thread must end quietly
            log.warning("artifact AI read failed: %s", e)
            a["ai"], a["aiNote"] = "failed", "The model could not read this document."
        finally:
            with self.store.lock:
                if aid in self.store.arts:
                    self.store.save_art(a)

    def reread(self, aid, who):
        a = self.store.arts.get(aid)
        if not a:
            raise ApiError(404, "That artifact is not here.")
        if not self._ai_on():
            raise ApiError(400, "AI is off, so only the document's own wording was read.")
        if a.get("ai") == "running":
            raise ApiError(409, "The model is already reading it.")
        a["ai"] = "running"
        blob = self.store.get_file(a) if a["kind"] == "Image" else None
        threading.Thread(target=self._ai_pass, args=(aid, who, blob), daemon=True).start()
        return self._public(a, True)

    def file_artifact(self, aid, body, who):
        """Add the (reviewed) vendor and contract in `body` to the register and link the document to them."""
        a = self.store.arts.get(aid)
        if not a:
            raise ApiError(404, "That artifact is not here.")
        body = body if isinstance(body, dict) else {}
        with self.store.lock:
            reg = self.store.reg
            vd = body.get("vendor") if isinstance(body.get("vendor"), dict) else {}
            if body.get("vendorId"):
                v = _find(reg["vendors"], body["vendorId"])
                if not v:
                    raise ApiError(404, "That vendor is not in the register.")
                created_v = False
            else:
                v, created_v = upsert_vendor(reg, vd, who, "upload")
                if "upload" not in v.setdefault("sources", []):
                    v["sources"].append("upload")
            c = None
            created_c = False
            cd = body.get("contract") if isinstance(body.get("contract"), dict) else None
            if cd is not None:
                c, created_c = upsert_contract(reg, cd, who, v["id"], "upload", aid)
            a["status"], a["linked"] = "filed", {"vendorId": v["id"], "contractId": c["id"] if c else None, "filedBy": who or "", "filedAt": _now()}
            self.store.event(who, "filed", aid, f"{a['name']} -> {v['name']}")
            self.store.save_reg()
            self.store.save_art(a)
        return {"artifact": self._public(a), "vendor": v, "contract": c, "createdVendor": created_v, "createdContract": created_c}

    def set_status(self, aid, status):
        a = self.store.arts.get(aid)
        if not a:
            raise ApiError(404, "That artifact is not here.")
        a["status"] = status
        self.store.save_art(a)
        return self._public(a)

    def delete_artifact(self, aid, who):
        a = self.store.arts.get(aid)
        if not a:
            raise ApiError(404, "That artifact is not here.")
        with self.store.lock:
            for c in self.store.reg["contracts"]:
                if aid in c.get("artifactIds", []):
                    c["artifactIds"].remove(aid)
            self.store.drop_art(a)
            self.store.event(who, "artifact-removed", aid, a["name"])
            self.store.save_reg()
        return {"ok": True}

    # ---- register
    def registry(self):
        return {"vendors": self.store.reg["vendors"], "contracts": self.store.reg["contracts"], "assessments": self.store.reg["assessments"], "events": self.store.reg["events"][:30]}

    def save_vendor(self, body, who):
        with self.store.lock:
            v, created = upsert_vendor(self.store.reg, body if isinstance(body, dict) else {}, who, "manual")
            self.store.event(who, "vendor-added" if created else "vendor-changed", v["id"], v["name"])
            self.store.save_reg()
        return v

    def delete_vendor(self, vid, who):
        with self.store.lock:
            v = _find(self.store.reg["vendors"], vid)
            if not v:
                raise ApiError(404, "That vendor is not in the register.")
            self.store.reg["vendors"].remove(v)
            self.store.reg["contracts"] = [c for c in self.store.reg["contracts"] if c["vendorId"] != vid]
            self.store.reg["assessments"] = [a for a in self.store.reg["assessments"] if a["vendorId"] != vid]
            self.store.event(who, "vendor-removed", vid, v["name"])
            self.store.save_reg()
        return {"ok": True}

    def save_contract(self, body, who):
        body = body if isinstance(body, dict) else {}
        with self.store.lock:
            c, created = upsert_contract(self.store.reg, body, who, body.get("vendorId"), "manual")
            self.store.event(who, "contract-added" if created else "contract-changed", c["id"], c.get("title") or "")
            self.store.save_reg()
        return c

    def delete_contract(self, cid, who):
        with self.store.lock:
            c = _find(self.store.reg["contracts"], cid)
            if not c:
                raise ApiError(404, "That contract is not in the register.")
            self.store.reg["contracts"].remove(c)
            self.store.event(who, "contract-removed", cid, c.get("title") or "")
            self.store.save_reg()
        return {"ok": True}

    def assess(self, vendor_id):
        return assess_draft(self.store.reg, vendor_id)

    def save_assessment(self, body, who):
        body = body if isinstance(body, dict) else {}
        d = assess_draft(self.store.reg, body.get("vendorId"))
        items = []
        notes = {i.get("key"): D._s(i.get("note"), 300) for i in (body.get("items") or []) if isinstance(i, dict)}
        for it in d["items"]:
            sent = next((i for i in (body.get("items") or []) if isinstance(i, dict) and i.get("key") == it["key"]), {})
            items.append({**it, "status": sent.get("status") if sent.get("status") in ("met", "gap", "unknown") else it["status"], "note": notes.get(it["key"], "")})
        rating = body.get("rating") if body.get("rating") in ("low", "medium", "high") else d["rating"]
        rec = {"id": _id(), "vendorId": d["vendorId"], "rating": rating, "items": items, "summary": D._s(body.get("summary"), 800) or d["summary"], "createdAt": _now(), "createdBy": who or ""}
        with self.store.lock:
            self.store.reg["assessments"].append(rec)
            self.store.event(who, "assessed", d["vendorId"], f"{d['vendor']}: {rating}")
            self.store.save_reg()
        return rec

    def insights(self):
        return insights(self.store.reg)

    # ---- ServiceNow: contract and vendor rows the connected account could read, offered for the register (nothing is added until a person chooses)
    def snow_candidates(self):
        d = (self.hub.data or {}).get("servicenow") or {}
        cand = d.get("candidates") or {"contracts": [], "vendors": []}
        reg = self.store.reg
        have = {c.get("snowId") for c in reg["contracts"]} | {v.get("snowId") for v in reg["vendors"]}
        contracts = [{**c, "inRegister": c["snowId"] in have} for c in cand.get("contracts", [])]
        vendors = [{**v, "inRegister": v["snowId"] in have or bool(vendor_by_name(reg, v["name"]))} for v in cand.get("vendors", [])]
        return {"connected": bool(d), "instance": d.get("instance"), "contracts": contracts, "vendors": vendors}

    def snow_import(self, body, who):
        body = body if isinstance(body, dict) else {}
        want_c, want_v = set(body.get("contracts") or []), set(body.get("vendors") or [])
        cand = self.snow_candidates()
        added = {"vendors": 0, "contracts": 0}
        with self.store.lock:
            reg = self.store.reg
            for v in cand["vendors"]:
                if v["snowId"] in want_v and not v["inRegister"]:
                    nv, created = upsert_vendor(reg, {"name": v["name"], "website": v.get("website")}, who, "servicenow")
                    nv["snowId"] = v["snowId"]
                    added["vendors"] += int(created)
            for c in cand["contracts"]:
                if c["snowId"] in want_c and not c["inRegister"]:
                    nv, created = upsert_vendor(reg, {"name": c.get("vendor") or "Unknown vendor"}, who, "servicenow")
                    if "servicenow" not in nv.setdefault("sources", []):
                        nv["sources"].append("servicenow")
                    added["vendors"] += int(created)
                    nc, made = upsert_contract(reg, c["contract"], who, nv["id"], "servicenow")
                    nc["snowId"] = c["snowId"]
                    added["contracts"] += int(made)
            self.store.event(who, "servicenow-import", "", f"{added['vendors']} vendor(s), {added['contracts']} contract(s)")
            self.store.save_reg()
        return added

    def status(self):
        return {"ai": self._ai_on(), "accepts": "Any file. Word, PDF, Excel, CSV, PowerPoint, text, email, web pages and images are read; older formats are read as far as their text allows.",
                "maxMb": MAX_FILE // (1024 * 1024), "artifacts": len(self.store.arts), "vendors": len(self.store.reg["vendors"]), "contracts": len(self.store.reg["contracts"]),
                "categories": list(D.CATEGORIES), "docTypes": list(D.DOC_TYPES), "sensitivity": list(D.SENSITIVITY), "demo": bool(self.hub.demo)}


def service_for(hub):
    svc = getattr(hub, "_contractmgmt", None)
    if svc is None:
        svc = hub._contractmgmt = Service(hub)
    return svc


# ------------------------------------------------------------------ demo data

def _demo(st):
    t = date.today()
    iso = lambda days: (t + timedelta(days=days)).isoformat()  # noqa: E731
    v = lambda n, cat, crit, sens, owner: {"id": "v-" + re.sub(r"\W+", "", n.lower())[:8], "name": n, "category": cat, "criticality": crit, "dataSensitivity": sens, "owner": owner, "status": "Active", "aliases": [], "sources": ["manual"], "createdAt": _now(), "createdBy": "demo"}  # noqa: E731
    st.reg["vendors"] = [v("Northwind Analytics", "Data & analytics", "High", "PHI", "Avery Chen"), v("Fabrikam Security", "Security", "Critical", "Confidential", "Jordan Lee"),
                         v("Contoso Collaboration", "Collaboration", "Medium", "Internal", ""), v("Adatum ITSM", "IT service management", "High", "Confidential", "Riley Patel"),
                         v("Tailspin Backup", "Infrastructure & cloud", "Medium", "PHI", "Jordan Lee"), v("Wingtip Reports", "Data & analytics", "Low", "Internal", "Sam Rivera")]
    ids = [x["id"] for x in st.reg["vendors"]]
    c = lambda i, vid, title, **k: {"id": "c-%d" % i, "vendorId": vid, "title": title, "status": "Active", "currency": "USD", "artifactIds": k.pop("artifactIds", []), "source": "manual", "createdAt": _now(), "createdBy": "demo", **k}  # noqa: E731
    st.reg["contracts"] = [
        c(1, ids[0], "Analytics subscription (DEMO)", annualValue=420000, endDate=iso(75), autoRenew=True, noticeDays=90, priceEscalatorPct=7, terminationForConvenience=False, owner="Avery Chen", hasBaa=False),
        c(2, ids[1], "Endpoint protection (DEMO)", annualValue=1250000, endDate=iso(310), autoRenew=True, noticeDays=60, terminationForConvenience=True, owner="Jordan Lee", artifactIds=["a-demo"], hasBaa=True),
        c(3, ids[2], "Meeting platform (DEMO)", annualValue=96000, endDate=iso(18), autoRenew=True, noticeDays=30),
        c(4, ids[3], "ITSM platform (DEMO)", annualValue=780000, endDate=iso(150), autoRenew=False, noticeDays=60, owner="Riley Patel", terminationForConvenience=True, liabilityCap="12 months of fees"),
        c(5, ids[4], "Backup service (DEMO)", annualValue=210000, endDate=iso(-20), autoRenew=True, noticeDays=45, owner="Jordan Lee", hasBaa=True),
        c(6, ids[5], "Reporting add-on (DEMO)", annualValue=38000, endDate=iso(220), autoRenew=False, owner="Sam Rivera")]
    st.arts["a-demo"] = {"id": "a-demo", "name": "Fabrikam Security MSA (DEMO).pdf", "ext": ".pdf", "kind": "PDF", "bytes": 120000, "uploadedBy": "demo", "uploadedAt": _now(), "status": "filed", "note": "", "text": "",
                         "extraction": {"docType": "Master agreement", "vendor": {"name": "Fabrikam Security", "category": "Security"}, "contract": {}, "evidence": {}, "parties": [], "risks": [], "obligations": [], "keyDates": [], "summary": "", "method": "rules", "confidence": "medium"},
                         "ai": "off", "linked": {"vendorId": ids[1], "contractId": "c-2"}}


# ------------------------------------------------------------------ routes (hooked into server.py)

def handle(h, hub, method, parts, user):
    """Answer a request under /api/contractmgmt/. `h` is the request handler. The caller has checked the role."""
    svc, route = service_for(hub), parts[2:]
    who = (user or {}).get("upn") or ""
    audit = lambda event, detail, target="": h.sso.audit(event, who, (user or {}).get("role", ""), h.client_address[0], detail, target=target) if getattr(h, "sso", None) else None  # noqa: E731
    try:
        if method == "GET":
            if route == ["status"]:
                return h._json(200, svc.status())
            if route == ["artifacts"]:
                return h._json(200, svc.list_artifacts())
            if len(route) == 2 and route[0] == "artifacts":
                return h._json(200, svc.get_artifact(route[1]))
            if len(route) == 3 and route[0] == "artifacts" and route[2] == "file":
                a = svc.store.arts.get(route[1])
                blob = svc.store.get_file(a) if a else None
                if blob is None:
                    return h._json(404, {"error": "That file is not here."})
                safe = re.sub(r'[^A-Za-z0-9._ -]', "_", a["name"])[:120]
                audit("contract-file-opened", f"{a['name']}", a["id"])
                return h._send(200, blob, "application/octet-stream", False, {"Content-Disposition": f'attachment; filename="{safe}"'})
            if route == ["registry"]:
                return h._json(200, svc.registry())
            if route == ["insights"]:
                return h._json(200, svc.insights())
            if route == ["snow"]:
                return h._json(200, svc.snow_candidates())
            if len(route) == 3 and route[0] == "vendors" and route[2] == "assess":
                return h._json(200, svc.assess(route[1]))
            return h._json(404, {"error": "not found"})
        if method != "POST":
            return h._json(405, {"error": "method not allowed"})
        if h.headers.get("X-PPM") != "1":
            return h._json(403, {"error": "missing X-PPM header"})
        from urllib.parse import unquote
        if route == ["artifacts"]:
            name = unquote(h.headers.get("X-PPM-Filename") or "document")
            a = svc.add_artifact(name, h._read_body(MAX_FILE), who)
            audit("contract-artifact-added", f"{a['name']} ({a['kind']}, {a['bytes']} bytes)", a["id"])
            return h._json(201, a)
        if route == ["ocr"]:  # a picture of a document, read for the Contract review page: not stored, only the text comes back
            got = ppm_ocr.read(h._read_body(ppm_ocr.MAX_BYTES))
            audit("contract-image-read", f"{unquote(h.headers.get('X-PPM-Filename') or 'image')[:80]} ({got['lines']} lines)")
            return h._json(200, got)
        n = int(h.headers.get("Content-Length") or 0)
        body = json.loads(h.rfile.read(n)) if 0 < n <= 262144 else {}
        if len(route) == 3 and route[0] == "artifacts":
            if route[2] == "file":
                out = svc.file_artifact(route[1], body, who)
                audit("contract-filed", f"{out['artifact']['name']} -> {out['vendor']['name']}", route[1])
                return h._json(200, out)
            if route[2] == "reread":
                return h._json(200, svc.reread(route[1], who))
            if route[2] == "dismiss":
                return h._json(200, svc.set_status(route[1], "dismissed"))
            if route[2] == "reopen":
                return h._json(200, svc.set_status(route[1], "needs-review"))
            if route[2] == "delete":
                out = svc.delete_artifact(route[1], who)
                audit("contract-artifact-removed", route[1], route[1])
                return h._json(200, out)
        if route == ["vendors"]:
            v = svc.save_vendor(body, who)
            audit("contract-vendor-saved", v["name"], v["id"])
            return h._json(200, v)
        if route == ["contracts"]:
            c = svc.save_contract(body, who)
            audit("contract-saved", c.get("title") or "", c["id"])
            return h._json(200, c)
        if len(route) == 3 and route[0] == "vendors" and route[2] == "delete":
            out = svc.delete_vendor(route[1], who)
            audit("contract-vendor-removed", route[1], route[1])
            return h._json(200, out)
        if len(route) == 3 and route[0] == "contracts" and route[2] == "delete":
            out = svc.delete_contract(route[1], who)
            audit("contract-removed", route[1], route[1])
            return h._json(200, out)
        if route == ["assessments"]:
            rec = svc.save_assessment(body, who)
            audit("contract-vendor-assessed", f"{rec['vendorId']}: {rec['rating']}", rec["vendorId"])
            return h._json(200, rec)
        if route == ["snow-import"]:
            out = svc.snow_import(body, who)
            audit("contract-servicenow-import", f"{out['vendors']} vendor(s), {out['contracts']} contract(s)")
            return h._json(200, out)
        return h._json(404, {"error": "not found"})
    except (ValueError, TypeError):
        return h._json(400, {"error": "That request was not understood."})
    except ApiError as e:
        return h._json(e.status, {"error": str(e)})
