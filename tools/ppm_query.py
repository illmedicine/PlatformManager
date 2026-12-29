"""Query: searches ingested exports by name or element, and answers plain-English lookups.

The point is to stop people downloading a whole export to find a handful of rows. A
question like "show me finalized keeps for Visio costing more than 100 that nobody has
used in 90 days" is turned into structured filters and run over the ingested tables.

Parsing is deterministic and needs no AI, so it works whether or not `ai.enabled` is set.
"""
import re

MAX_RESULTS = 500
_WORD = re.compile(r"[a-z0-9@._'-]+")
STOPWORDS = {
    "a", "all", "and", "any", "are", "as", "at", "be", "by", "can", "did", "do", "does", "for", "from", "get",
    "give", "has", "have", "how", "in", "is", "it", "list", "many", "me", "much", "of", "on", "or", "please",
    "show", "that", "the", "their", "them", "there", "they", "to", "us", "was", "were", "what", "when", "where",
    "which", "who", "whom", "whose", "with", "find", "search", "look", "lookup", "tell", "about", "i", "we",
    "my", "our", "need", "want", "see", "report", "rows", "records", "people", "users", "everyone", "anybody",
    # Structural words that describe the table rather than appearing in it.
    "decision", "decisions", "licence", "licences", "license", "licenses", "approval", "approvals",
    "account", "accounts", "entry", "entries", "item", "items", "result", "results", "total", "totals",
    "summary", "status", "stage", "spend", "list", "everything", "anything", "something", "stuff",
}

# Each rule turns a phrase into a filter and removes it from the free-text terms.
RULES = [
    (re.compile(r"\b(?:not|never)\s+(?:been\s+)?used\s+(?:in|for)\s+(\d+)\s*(?:\+)?\s*days?\b"), "unused_days"),
    (re.compile(r"\b(?:unused|inactive|idle|dormant)\s+(?:for\s+)?(\d+)\s*(?:\+)?\s*days?\b"), "unused_days"),
    (re.compile(r"\b(\d+)\s*(?:\+)?\s*days?\s+(?:since|without)\b"), "unused_days"),
    (re.compile(r"\b(?:cost(?:ing)?|more|over|above|greater than)\s*(?:more than|than|over)?\s*\$?\s*([\d,]+(?:\.\d+)?)\b"), "cost_min"),
    (re.compile(r"\bunder\s*\$?\s*([\d,]+(?:\.\d+)?)\b"), "cost_max"),
    (re.compile(r"\bless than\s*\$?\s*([\d,]+(?:\.\d+)?)\b"), "cost_max"),
]
FLAGS = [
    (re.compile(r"\b(?:marked\s+)?keeps?\b|\bkeeping\b"), ("decision", "Keep")),
    (re.compile(r"\b(?:marked\s+)?remov(?:e|es|ed|als?)\b|\breclaim(?:ed)?\b|\bdrop(?:ped)?\b"), ("decision", "Remove")),
    (re.compile(r"\bfinali[sz]ed\b|\blocked\b"), ("stage", "finalized")),
    (re.compile(r"\bawaiting\b|\bpending\b|\bnot final\b|\bunapproved\b"), ("stage", "saved")),
    (re.compile(r"\bdisagree(?:ments?|s|d)?\b|\bconflicts?\b|\bcontradict\w*\b|\bwrong\b"), ("verdict", "disagree")),
    (re.compile(r"\bagree(?:ments?|s|d)?\b|\bconfirmed\b|\bsupported\b"), ("verdict", "agree")),
    (re.compile(r"\bunverified\b|\bunknown\b|\bcannot verify\b|\bno evidence\b"), ("verdict", "unverified")),
    (re.compile(r"\bundecided\b|\bno decision\b|\bblank\b"), ("decision", "")),
    (re.compile(r"\bdisabled\b|\bdepart(?:ed|ing|ure)s?\b|\bleaver?s?\b|\bgone\b"), ("disabled", "1")),
]


def parse(question):
    """Plain English -> {filters, terms, echo} with no AI involved."""
    q = " " + (question or "").lower().strip() + " "
    filters, matched = {}, []
    for rx, key in RULES:
        m = rx.search(q)
        if m:
            raw = m.group(1).replace(",", "")
            try:
                filters[key] = float(raw) if "." in raw else int(raw)
            except ValueError:
                continue
            matched.append(m.group(0).strip())
            q = q.replace(m.group(0), " ")
    for rx, (key, val) in FLAGS:
        m = rx.search(q)
        if m:
            filters[key] = val
            matched.append(m.group(0).strip())
            q = q.replace(m.group(0), " ")
    terms = [w for w in _WORD.findall(q) if w not in STOPWORDS and len(w) > 1 and not w.isdigit()]
    return {"filters": filters, "terms": terms[:12], "matched": matched}


def _num(v):
    try:
        return float(str(v).replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return None


class Table:
    """One ingested sheet, prepared for repeated searching."""

    def __init__(self, ds_id, ds_name, sheet_name, sheet, uploaded=""):
        self.ds_id, self.ds_name, self.sheet_name, self.uploaded = ds_id, ds_name, sheet_name, uploaded
        self.columns = sheet.get("columns", [])
        self.rows = sheet.get("rows", [])
        self.profile = sheet.get("profile", "table")
        low = {c.lower(): i for i, c in enumerate(self.columns)}

        def find(*names):
            for n in names:
                if n in low:
                    return low[n]
            return None
        self.i_decision = find("decision", "current answer", "system recommends")
        self.i_stage = find("stage (saved vs final)", "stage", "status")
        self.i_cost = find("annual cost", "cost", "spend")
        self.i_days = find("days since use", "days since")
        self.i_upn = find("upn", "email")
        self.i_name = find("employee", "name", "display name")
        self.i_license = find("license", "licence")
        self.is_log = "save #" in low  # one row per save event, not per record

    def _blob(self, row):
        return " ".join(str(c) for c in row if c != "").lower()

    def match(self, parsed, verdicts=None):
        """Rows satisfying every filter and containing every free-text term."""
        f, terms = parsed["filters"], parsed["terms"]
        out = []
        for n, row in enumerate(self.rows):
            if "decision" in f and self.i_decision is not None:
                got = str(row[self.i_decision] if self.i_decision < len(row) else "").strip().lower()
                want = f["decision"].lower()
                if (want and want not in got) or (not want and got):
                    continue
            if "stage" in f and self.i_stage is not None:
                if f["stage"] not in str(row[self.i_stage] if self.i_stage < len(row) else "").lower():
                    continue
            if "cost_min" in f:
                v = _num(row[self.i_cost]) if self.i_cost is not None and self.i_cost < len(row) else None
                if v is None or v < f["cost_min"]:
                    continue
            if "cost_max" in f:
                v = _num(row[self.i_cost]) if self.i_cost is not None and self.i_cost < len(row) else None
                if v is None or v > f["cost_max"]:
                    continue
            if "unused_days" in f:
                v = _num(row[self.i_days]) if self.i_days is not None and self.i_days < len(row) else None
                if v is None or v < f["unused_days"]:
                    continue
            if "verdict" in f or "disabled" in f:
                key = str(row[self.i_upn] if self.i_upn is not None and self.i_upn < len(row) else "").strip().lower()
                v = (verdicts or {}).get(key)
                if not v:
                    continue
                if "verdict" in f and v.get("verdict") != f["verdict"]:
                    continue
                if "disabled" in f and not v.get("disabled"):
                    continue
            if terms:
                blob = self._blob(row)
                if not all(t in blob for t in terms):
                    continue
            out.append((n, row))
        return out

    def record(self, n, row):
        return {"dataset": self.ds_id, "datasetName": self.ds_name, "sheet": self.sheet_name, "row": n,
                "values": {c: (row[i] if i < len(row) else "") for i, c in enumerate(self.columns)}}

    def record_key(self, row):
        """(person, licence) of a row, or None when the sheet does not name both."""
        if self.i_license is None or (self.i_upn is None and self.i_name is None):
            return None
        cell = lambda i: str(row[i]).strip().lower() if i is not None and i < len(row) else ""
        return (cell(self.i_upn) or cell(self.i_name), cell(self.i_license))


def search(tables, question, limit=100, verdicts=None):
    """Run a plain-English question across every prepared table."""
    parsed = parse(question)
    if not parsed["terms"] and not parsed["filters"]:
        return {"query": question, "parsed": parsed, "total": 0, "results": [],
                "note": "Add a name, a licence, or a phrase such as 'unused for 90 days'."}
    limit = max(1, min(int(limit or 100), MAX_RESULTS))
    results, total = [], 0
    for t in tables:
        hits = t.match(parsed, verdicts)
        total += len(hits)
        for n, row in hits[: max(0, limit - len(results))]:
            results.append(t.record(n, row))
    return {"query": question, "parsed": parsed, "total": total, "results": results,
            "truncated": total > len(results)}


def current_tables(tables):
    """The tables that hold current records: the newest upload of each sheet, and nothing that logs every save.

    The biggest sheet comes first, so a record that also appears in a review list is shown once, from the full detail.
    """
    newest = {}
    for t in tables:
        if t.is_log:
            continue
        key = (t.sheet_name.lower(), tuple(c.lower() for c in t.columns))
        if key not in newest or t.uploaded > newest[key].uploaded:
            newest[key] = t
    return sorted(newest.values(), key=lambda t: (t.profile != "renewal-decisions", -len(t.rows)))


def people(tables, name, limit=50):
    """Everything held about one person: each licence record once, as its latest saved entry."""
    needle = (name or "").strip().lower()
    if len(needle) < 2:
        return {"query": name, "total": 0, "results": []}
    out, seen = [], {}
    for t in current_tables(tables):
        mine = {}
        for n, row in enumerate(t.rows):
            if not any(i is not None and i < len(row) and needle in str(row[i]).lower() for i in (t.i_upn, t.i_name)):
                continue
            key = t.record_key(row)
            if key is not None:
                mine[key] = mine.get(key, 0) + 1
                if mine[key] <= seen.get(key, 0):  # a fuller sheet already carries this record
                    continue
            if len(out) >= limit:
                return {"query": name, "total": len(out), "results": out, "truncated": True}
            out.append(t.record(n, row))
        for key, c in mine.items():
            seen[key] = max(seen.get(key, 0), c)
    return {"query": name, "total": len(out), "results": out}
