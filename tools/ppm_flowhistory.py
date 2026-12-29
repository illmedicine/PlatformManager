"""Failed runs per flow, from the Power Automate service run history (28 days) for every flow.

The Dataverse flowrun table only records solution-aware flows, so a flow outside a solution (most of the default environment) never showed a failure.
Pure functions: the collector in ppm_collect does the reading.
"""
import re

RETENTION_DAYS = 28
FAILED_CAP = 25  # failed runs asked for per flow; a flow at the cap shows "25+"
SAMPLE = 50  # newest runs read for a flow that has failures, to say what it did last


def _props(run):
    return (run or {}).get("properties") or {}


def started(run):
    return _props(run).get("startTime") or ""


def run_error(run):
    """The error the service recorded on a run: 'code: message', cut to 300 characters."""
    p = _props(run)
    err = p.get("error") if isinstance(p.get("error"), dict) else {}
    code, msg = err.get("code") or p.get("code") or "", err.get("message") or ""
    return re.sub(r"\s+", " ", f"{code}: {msg}" if code and msg else (msg or code)).strip()[:300]


def summarize(failed, sample, since, cap=FAILED_CAP):
    """One flow's history. `failed` are its Failed runs (newest first), `sample` its newest runs of any status or None when not read."""
    fr = sorted((r for r in failed or [] if started(r) >= since), key=started, reverse=True)
    out = {"failed": len(fr), "failedCapped": len(failed or []) >= cap, "lastFailed": started(fr[0]) if fr else None,
           "lastError": run_error(fr[0]) if fr else "", "runsSampled": None, "lastRun": None}
    if sample is not None:
        runs = sorted((r for r in sample if started(r) >= since), key=started, reverse=True)
        out["runsSampled"] = len(runs)
        out["lastRun"] = started(runs[0]) if runs else None
        if out["lastFailed"] and not out["lastRun"]:
            out["lastRun"] = out["lastFailed"]
    elif out["lastFailed"]:
        out["lastRun"] = out["lastFailed"]
    return out


def health(summary):
    """Value for the run-health filter: None means the flow was not read."""
    if summary is None:
        return "Not checked"
    return "Has failures" if summary["failed"] else "No failures"


def apply_to_flow(flow, summary):
    flow["runHealth"] = health(summary)
    flow["failed28"] = summary["failed"] if summary else None
    flow["failed28Capped"] = bool(summary and summary["failedCapped"])
    flow["lastFailed"] = summary["lastFailed"] if summary else None
    flow["lastError"] = summary["lastError"] if summary else ""


def merge_index(existing, summary):
    """The per-flow entry other pages read. Dataverse (7 days, exact counts) keeps its own runs and failed; the service history adds the 28-day figures."""
    ri = dict(existing or {"runs": None, "failed": None, "lastRun": None, "lastFailed": None, "lastError": ""})
    ri["failed28"], ri["failed28Capped"] = summary["failed"], summary["failedCapped"]
    if summary["lastFailed"] and (not ri.get("lastFailed") or summary["lastFailed"] > ri["lastFailed"]):
        ri["lastFailed"], ri["lastError"] = summary["lastFailed"], summary["lastError"]
    if summary["lastRun"] and (not ri.get("lastRun") or summary["lastRun"] > ri["lastRun"]):
        ri["lastRun"] = summary["lastRun"]
    return ri


def combine(dataverse, history):
    """Both run sources as one index keyed by lower-case flow id; None when neither was collected."""
    if dataverse is None and history is None:
        return None
    out = {k: dict(v) for k, v in (dataverse or {}).items()}
    for fid, s in (history or {}).items():
        out[fid] = merge_index(out.get(fid), s)
    return out


def failures(entry):
    """Failed-run count to show for an index entry: the 28-day figure when the service history was read, else Dataverse's."""
    if not entry:
        return None
    return entry["failed28"] if entry.get("failed28") is not None else entry.get("failed")
