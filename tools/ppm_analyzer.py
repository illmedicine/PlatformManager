"""Insights Analyzer: profiles an uploaded Excel or CSV export, finds what stands out, answers plain-English questions, and runs the queries a model plans.

Everything here is a pure function over an ingested sheet (ppm_ingest). A model never sees the data and never runs anything: it proposes read-only queries as JSON, this module validates every column
and operator against the real table, runs them itself, and only the aggregated results go back to the model. People's names and addresses are replaced by labels (person-N) unless asked otherwise.
"""
import json
import re
import statistics
from collections import Counter
from datetime import datetime, timedelta, timezone

MAX_LIMIT = 500
OPS = {"eq", "ne", "contains", "gt", "ge", "lt", "le", "empty", "notempty", "older", "newer", "stale"}
AGGS = {"count", "sum", "avg", "min", "max", "median", "distinct"}
ID_HEADER = re.compile(r"\b(id|guid|uuid|key|code|zip|postal|phone|extension|number|no|eid|sid|ssn|npi|tin)\b|[_ ]id$|^id[_ ]", re.I)
PERSONAL_HEADER = re.compile(r"upn|user ?principal|e-?mail|\bmail\b|user ?name|display ?name|full ?name|first ?name|last ?name|^name$|\bname$|manager|owner|employee|requester|created ?by|modified ?by|assigned ?to|sam ?account|alias|phone|mobile", re.I)
NOT_PERSONAL = re.compile(r"department|dept|division|licen[sc]e|sku|plan|file ?name|site ?name|group ?name|app(?:lication)? ?name|product|service|environment|workspace|policy|connector|flow ?name|team ?name", re.I)
ROLES = [
    ("activity", re.compile(r"last (?:successful )?(?:sign|log)[- ]?(?:in|on)|last (?:activity|active|used|use|seen|access|accessed)|activity date|date of last|last interactive|last non-?interactive", re.I)),
    ("created", re.compile(r"created|creation|hire date|start date|date added|onboard", re.I)),
    ("status", re.compile(r"status|\bstate\b|enabled|disabled|blocked|account ?type|user ?type|\bactive\b", re.I)),
    ("license", re.compile(r"licen[sc]e|sku|subscription|\bplan\b", re.I)),
    ("department", re.compile(r"department|dept|division|cost ?cent|business unit|\borg\b|organi[sz]ation", re.I)),
    ("cost", re.compile(r"cost|price|spend|amount|annual|monthly|\$", re.I)),
    ("count", re.compile(r"messages|msgs|count|total|volume|events|sessions|logins|usage|runs|requests", re.I)),
]
BOOL_WORDS = {"true", "false", "yes", "no", "y", "n", "1", "0"}
BAD_WORDS = ("disabled", "blocked", "inactive", "deleted", "suspended", "expired", "terminated", "locked", "failed", "error", "orphan")
STOP = set("a about all also an and any are as at be been by can could did do does for from get give has have how i in is it its list me many more most much my of on or our please show tell than that the their them there these they this those to us was we were what when where which who whose with would "
           "rows row records record entries entry people users user accounts account items item total number count counts top bottom biggest largest highest lowest smallest fewest least per each every find search look see report summary overview everything anything older newer last days day weeks week months month years year "
           "sum average avg mean max min median distinct unique blank missing empty not never over under above below less greater least exceed exceeds by across grouped split broken down than only just".split())


def _blank(v):
    return v is None or str(v).strip() == ""


def to_num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "").replace("$", "")
    if not s or s.endswith("%"):
        s = s[:-1] if s.endswith("%") else s
    try:
        return float(s)
    except ValueError:
        return None


_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?")
_US = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)?)?$", re.I)


def to_date(v):
    """A naive UTC datetime for an ISO or month/day/year text, else None. Years before 1990 (such as Active Directory's 'never' of 1601) are not dates."""
    s = str(v).strip()
    try:
        m = _ISO.match(s)
        if m:
            y, mo, d, hh, mi, ss = (int(x) if x else 0 for x in m.groups())
            out = datetime(y, mo, d, hh, mi, ss)
        else:
            m = _US.match(s)
            if not m:
                return None
            mo, d, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
            y += 2000 if y < 100 else 0
            hh, mi, ss = int(m.group(4) or 0), int(m.group(5) or 0), int(m.group(6) or 0)
            if m.group(7) and m.group(7).upper() == "PM" and hh < 12:
                hh += 12
            out = datetime(y, mo, d, hh, mi, ss)
    except ValueError:
        return None
    return out if 1990 <= out.year <= 2100 else None


def _quantile(sorted_vals, q):
    if not sorted_vals:
        return None
    k = (len(sorted_vals) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (k - lo)


def _round(v):
    if v is None:
        return None
    return int(v) if float(v).is_integer() and abs(v) < 1e15 else round(v, 4)


class Table:
    """One sheet prepared for profiling and queries. Column arrays are built on first use and kept."""

    def __init__(self, name, sheet, today=None, tenant_columns=(), personal_columns=()):
        self.name = name
        self.columns = [str(c) for c in sheet["columns"]]
        self.rows = sheet["rows"]
        self.n = len(self.rows)
        self.today = today or datetime.now(timezone.utc).replace(tzinfo=None)
        self.tenant_columns, self.personal_columns = set(tenant_columns), set(personal_columns)  # columns added from live tenant data, and which of them hold people's details
        self._arr = {}
        self._prof = None

    # ---- column access
    def idx(self, name):
        """The index of a column by exact, then unique partial, case-insensitive name; None when it is not there."""
        low = str(name or "").strip().lower()
        for i, c in enumerate(self.columns):
            if c.lower() == low:
                return i
        hits = [i for i, c in enumerate(self.columns) if low and low in c.lower()]
        return hits[0] if len(hits) == 1 else None

    def raw(self, i):
        return [r[i] if i < len(r) else "" for r in self.rows]

    def strs(self, i):
        k = ("s", i)
        if k not in self._arr:
            self._arr[k] = [("" if _blank(v) else str(v).strip()) for v in self.raw(i)]
        return self._arr[k]

    def nums(self, i):
        k = ("n", i)
        if k not in self._arr:
            self._arr[k] = [None if _blank(v) else to_num(v) for v in self.raw(i)]
        return self._arr[k]

    def dates(self, i):
        k = ("d", i)
        if k not in self._arr:
            self._arr[k] = [None if _blank(v) else to_date(v) for v in self.raw(i)]
        return self._arr[k]

    # ---- profile
    def profile(self):
        if self._prof is None:
            self._prof = [self._profile_col(i) for i in range(len(self.columns))]
        return self._prof

    def _profile_col(self, i):
        name, strs = self.columns[i], self.strs(i)
        filled = [s for s in strs if s]
        n, f = self.n, len(filled)
        col = {"index": i, "name": name, "filled": f, "empty": n - f, "fillPct": round(100.0 * f / n, 1) if n else 0.0, "type": "empty", "role": "", "personal": False, "tenant": name in self.tenant_columns, "distinct": 0, "top": [], "stats": {}, "notes": []}
        if not f:
            return col
        cnt = Counter(filled)
        col["distinct"] = len(cnt)
        col["top"] = [[v[:80], c] for v, c in cnt.most_common(10)]
        step = max(1, f // 3000)
        sample = filled[::step]
        share = lambda pred: sum(1 for s in sample if pred(s)) / max(1, len(sample))  # noqa: E731
        email = share(lambda s: re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", s) is not None)
        nums = share(lambda s: to_num(s) is not None)
        dates = share(lambda s: to_date(s) is not None)
        idish = bool(ID_HEADER.search(name))
        if email >= 0.8:
            kind = "email"
        elif nums >= 0.95 and not (idish and all(float(to_num(s)).is_integer() for s in sample[:200] if to_num(s) is not None)):
            kind = "number"
        elif dates >= 0.9:
            kind = "date"
        elif set(v.lower() for v in cnt) <= BOOL_WORDS and len(cnt) <= 2:
            kind = "boolean"
        elif f >= 20 and len(cnt) >= 0.95 * f and (idish or email or all(len(s) < 80 for s in sample)):
            kind = "id"
        elif len(cnt) <= max(30, 0.05 * f) or len(cnt) <= 50:
            kind = "category"
        else:
            kind = "text"
        col["type"] = kind
        for role, rx in ROLES:
            if rx.search(name) and (role not in ("activity", "created") or kind == "date") and (role not in ("cost", "count") or kind == "number") and (role not in ("status", "license", "department") or kind in ("category", "boolean", "text")):
                col["role"] = role
                break
        if kind == "email":
            col["role"] = col["role"] or "user"
        col["personal"] = bool(kind == "email" or (PERSONAL_HEADER.search(name) and not NOT_PERSONAL.search(name) and kind in ("id", "text", "category", "email"))) or name in self.personal_columns
        col["tenant"] = name in self.tenant_columns
        if kind == "number":
            vals = sorted(v for v in self.nums(i) if v is not None)
            q1, q3 = _quantile(vals, 0.25), _quantile(vals, 0.75)
            fence = 3 * (q3 - q1)
            out = [v for v in vals if v > q3 + fence or v < q1 - fence] if fence > 0 else []
            col["stats"] = {"sum": _round(sum(vals)), "mean": _round(statistics.fmean(vals)), "median": _round(_quantile(vals, 0.5)), "p90": _round(_quantile(vals, 0.9)), "min": _round(vals[0]), "max": _round(vals[-1]),
                            "zeros": sum(1 for v in vals if v == 0), "negatives": sum(1 for v in vals if v < 0), "outliers": len(out)}
        elif kind == "date":
            ds = [d for d in self.dates(i) if d]
            by_month = Counter(d.strftime("%Y-%m") for d in ds)
            col["stats"] = {"min": min(ds).strftime("%Y-%m-%d"), "max": max(ds).strftime("%Y-%m-%d"), "spanDays": (max(ds) - min(ds)).days, "byMonth": sorted(by_month.items()),
                            "older": {str(d): sum(1 for x in ds if (self.today - x).days > d) for d in (30, 90, 180, 365)}, "future": sum(1 for x in ds if x > self.today + timedelta(days=1))}
        elif kind == "email":
            dom = Counter(s.rsplit("@", 1)[1].lower() for s in filled if "@" in s)
            col["stats"] = {"domains": dom.most_common(10), "domainCount": len(dom)}
        if col["fillPct"] < 70:
            col["notes"].append(f"{100 - col['fillPct']:.0f}% of rows are blank")
        if kind == "id" and len(cnt) < f:
            col["notes"].append(f"{f - len(cnt):,} repeated values in a column that is otherwise unique")
        if len(cnt) == 1 and n > 1:
            col["notes"].append("every filled row has the same value")
        return col

    def duplicate_rows(self):
        seen, dup = set(), 0
        for r in self.rows:
            k = tuple(str(c).strip().lower() for c in r)
            if k in seen:
                dup += 1
            else:
                seen.add(k)
        return dup

    def value_index(self):
        """lower-case value -> [column names], for categorical columns that are not personal: lets a question name a value instead of a column."""
        if "vi" not in self._arr:
            idx = {}
            for c in self.profile():
                if c["type"] in ("category", "boolean") and not c["personal"] and c["distinct"] <= 300:
                    for v in Counter(self.strs(c["index"])):
                        if len(v) >= 3 and v.lower() not in BOOL_WORDS:
                            idx.setdefault(v.lower(), []).append(c["name"])
            self._arr["vi"] = idx
        return self._arr["vi"]


# ---- the query engine

def normalize_spec(t, spec):
    """A validated copy of a query spec: every column, operator and aggregate checked against the table. Raises ValueError with a plain reason."""
    if not isinstance(spec, dict):
        raise ValueError("The query was not an object.")

    def col(name):
        i = t.idx(name)
        if i is None:
            raise ValueError(f"There is no column called '{str(name)[:60]}'.")
        return t.columns[i]
    out = {"title": str(spec.get("title") or "")[:120], "filters": [], "groupBy": [], "metrics": [], "sort": "asc" if spec.get("sort") == "asc" else "desc", "limit": 25}
    for f in (spec.get("filters") or [])[:6]:
        if not isinstance(f, dict):
            continue
        op = str(f.get("op", "eq")).lower()
        if op not in OPS:
            raise ValueError(f"Unknown filter '{op}'.")
        name = "*" if f.get("col") == "*" and op == "contains" else col(f.get("col"))
        val = f.get("value")
        if op in ("older", "newer", "stale"):
            try:
                val = int(float(val))
            except (TypeError, ValueError):
                raise ValueError("A date filter needs a number of days.") from None
        elif op in ("gt", "ge", "lt", "le"):
            if to_num(val) is None and to_date(val) is None:
                raise ValueError(f"'{str(val)[:30]}' is not a number or a date.")
            val = to_num(val) if to_num(val) is not None else str(val)
        elif op not in ("empty", "notempty"):
            val = str(val if val is not None else "")[:200]
        out["filters"].append({"col": name, "op": op, "value": val})
    for g in (spec.get("groupBy") or [])[:2]:
        out["groupBy"].append(col(g))
    for m in (spec.get("metrics") or [])[:3]:
        agg = str((m or {}).get("agg", "count")).lower()
        if agg not in AGGS:
            raise ValueError(f"Unknown calculation '{agg}'.")
        name = None if agg == "count" and not (m or {}).get("col") else col((m or {}).get("col"))
        if agg in ("sum", "avg", "min", "max", "median") and t.profile()[t.idx(name)]["type"] != "number":
            raise ValueError(f"'{name}' is not a number column, so {agg} does not apply.")
        out["metrics"].append({"agg": agg, "col": name})
    if not out["metrics"]:
        out["metrics"] = [{"agg": "count", "col": None}]
    try:
        out["limit"] = max(1, min(int(spec.get("limit") or 25), MAX_LIMIT))
    except (TypeError, ValueError):
        pass
    return out


def _filter_rows(t, filters):
    keep = list(range(t.n))
    for f in filters:
        op, val = f["op"], f["value"]
        if f["col"] == "*":
            blobs = [" ".join(str(c) for c in r).lower() for r in t.rows]
            keep = [k for k in keep if str(val).lower() in blobs[k]]
            continue
        i = t.idx(f["col"])
        if op in ("eq", "ne", "contains", "empty", "notempty"):
            s = t.strs(i)
            v = str(val).strip().lower() if val is not None else ""
            test = {"eq": lambda x: x.lower() == v, "ne": lambda x: x.lower() != v, "contains": lambda x: v in x.lower(), "empty": lambda x: x == "", "notempty": lambda x: x != ""}[op]
            keep = [k for k in keep if test(s[k])]
        elif op in ("gt", "ge", "lt", "le"):
            if isinstance(val, float):
                a, cmp_ = t.nums(i), val
            else:
                a, cmp_ = t.dates(i), to_date(val)
                if cmp_ is None:
                    raise ValueError("That date was not understood.")
            fn = {"gt": lambda x: x > cmp_, "ge": lambda x: x >= cmp_, "lt": lambda x: x < cmp_, "le": lambda x: x <= cmp_}[op]
            keep = [k for k in keep if a[k] is not None and fn(a[k])]
        else:  # older, newer, stale
            d = t.dates(i)
            cutoff = t.today - timedelta(days=val)
            if op == "older":
                keep = [k for k in keep if d[k] is not None and d[k] < cutoff]
            elif op == "newer":
                keep = [k for k in keep if d[k] is not None and d[k] >= cutoff]
            else:
                keep = [k for k in keep if d[k] is None or d[k] < cutoff]
    return keep


def _label(m):
    return "Rows" if m["agg"] == "count" and not m["col"] else {"count": "Filled", "distinct": "Distinct", "sum": "Sum of", "avg": "Average of", "min": "Smallest", "max": "Largest", "median": "Median of"}[m["agg"]] + ("" if m["agg"] == "count" and not m["col"] else f" {m['col']}")


def describe(spec):
    parts = []
    for f in spec["filters"]:
        c = f["col"] if f["col"] != "*" else "any column"
        parts.append({"eq": f"{c} is '{f['value']}'", "ne": f"{c} is not '{f['value']}'", "contains": f"{c} contains '{f['value']}'", "gt": f"{c} is over {f['value']}", "ge": f"{c} is {f['value']} or more", "lt": f"{c} is under {f['value']}",
                      "le": f"{c} is {f['value']} or less", "empty": f"{c} is blank", "notempty": f"{c} is filled in", "older": f"{c} is more than {f['value']} days ago", "newer": f"{c} is within the last {f['value']} days",
                      "stale": f"{c} is blank or more than {f['value']} days ago"}[f["op"]])
    what = ", ".join(_label(m).lower() for m in spec["metrics"])
    s = f"{what}" + (f" by {' and '.join(spec['groupBy'])}" if spec["groupBy"] else "")
    return s + (f", where {' and '.join(parts)}" if parts else "") + (f", {'smallest' if spec['sort'] == 'asc' else 'biggest'} {spec['limit']} first" if spec["groupBy"] else "")


def run(t, spec):
    """Execute a validated spec: {columns, rows, matched, total, groups}. Without groupBy and with only a count, the matching rows are listed."""
    keep = _filter_rows(t, spec["filters"])
    matched = len(keep)
    if not spec["groupBy"] and all(m["agg"] == "count" and not m["col"] for m in spec["metrics"]):
        cols = [c for c in t.columns][:14]
        ci = [t.idx(c) for c in cols]
        rows = [[t.rows[k][i] if i < len(t.rows[k]) else "" for i in ci] for k in keep[:spec["limit"]]]
        return {"columns": cols, "rows": rows, "matched": matched, "total": t.n, "groups": None, "mode": "rows"}
    gi = [t.idx(g) for g in spec["groupBy"]]
    gs = [t.strs(i) for i in gi]
    metrics = spec["metrics"]
    cols_by_metric = [None if m["col"] is None else (t.nums(t.idx(m["col"])) if m["agg"] not in ("distinct",) else t.strs(t.idx(m["col"]))) for m in metrics]
    groups = {}
    for k in keep:
        key = tuple(g[k] or "(blank)" for g in gs)
        acc = groups.get(key)
        if acc is None:
            acc = groups[key] = [{"n": 0, "sum": 0.0, "min": None, "max": None, "vals": [], "set": set()} for _ in metrics]
        for a, m, arr in zip(acc, metrics, cols_by_metric):
            if arr is None:
                a["n"] += 1
                continue
            v = arr[k]
            if v is None or v == "":
                continue
            a["n"] += 1
            if m["agg"] == "distinct":
                a["set"].add(v)
                continue
            a["sum"] += v
            a["min"] = v if a["min"] is None or v < a["min"] else a["min"]
            a["max"] = v if a["max"] is None or v > a["max"] else a["max"]
            if m["agg"] == "median":
                a["vals"].append(v)

    def value(a, m):
        agg = m["agg"]
        if agg == "count":
            return a["n"]
        if agg == "distinct":
            return len(a["set"])
        if not a["n"]:
            return None
        return _round({"sum": a["sum"], "avg": a["sum"] / a["n"], "min": a["min"], "max": a["max"], "median": statistics.median(a["vals"]) if a["vals"] else None}[agg])
    out = [list(key) + [value(a, m) for a, m in zip(acc, metrics)] for key, acc in groups.items()]
    pos = len(gi)
    out.sort(key=lambda r: (r[pos] is None, -(r[pos] or 0) if spec["sort"] == "desc" else (r[pos] or 0)))
    first = metrics[0]
    if gi and first["agg"] in ("count", "sum"):
        tot = sum(r[pos] or 0 for r in out) or 1
        for r in out:
            r.append(round(100.0 * (r[pos] or 0) / tot, 2))
    columns = list(spec["groupBy"]) + [_label(m) for m in metrics] + (["Share %"] if gi and first["agg"] in ("count", "sum") else [])
    return {"columns": columns, "rows": out[:spec["limit"]], "matched": matched, "total": t.n, "groups": len(out), "mode": "groups" if gi else "value"}


# ---- plain-English questions

_UNIT = {"day": 1, "week": 7, "month": 30, "year": 365}


def _find_values(t, text, used):
    """Filters for values named in the question ('disabled', 'Finance'): [(col, value, negated)]."""
    words = re.findall(r"[a-z0-9][a-z0-9&'._-]*", text)
    idx, found, i = t.value_index(), [], 0
    while i < len(words):
        for ln in (4, 3, 2, 1):
            phrase = " ".join(words[i:i + ln])
            if len(words[i:i + ln]) == ln and phrase in idx and phrase not in STOP:
                neg = i > 0 and words[i - 1] in ("not", "except", "excluding", "without", "isn't", "aren't")
                found.append((idx[phrase][0], phrase, neg))
                used.update(words[i:i + ln])
                i += ln - 1
                break
        i += 1
    return found


def parse_question(t, question):
    """Plain English -> (validated spec, notes). Deterministic: needs no AI. `notes` lists how each part was read."""
    text = " " + re.sub(r"\s+", " ", (question or "").lower().strip()) + " "
    prof = t.profile()
    spec = {"filters": [], "groupBy": [], "metrics": [], "sort": "desc", "limit": None}
    notes, used = [], set()
    heads = sorted(((c["name"], c["name"].lower()) for c in prof), key=lambda x: -len(x[1]))
    mention = {}
    for name, low in heads:
        m = re.search(r"(?<![a-z0-9])" + re.escape(low) + r"(?:s|es)?(?![a-z0-9])", text)
        if m and not any(m.start() >= s and m.end() <= e for s, e in [(v[0], v[1]) for v in mention.values()]):
            mention[name] = (m.start(), m.end())
            used.update(re.findall(r"[a-z0-9]+", low))
    by = None
    for name, low in heads:
        if re.search(r"(?:\bby|\bper|for each|grouped by|split by|broken down by|across|each)\s+(?:the\s+)?" + re.escape(low), text):
            by = name
            break
    kinds = {c["name"]: c for c in prof}
    by_number = None
    if by and kinds[by]["type"] == "number":  # 'top 10 senders by messages' ranks by the number; it does not group by it
        by_number, by = by, None
    mention = dict(sorted(mention.items(), key=lambda kv: kv[1][0]))
    masked = text
    for s, e in mention.values():
        masked = masked[:s] + " " * (e - s) + masked[e:]
    numeric = [n for n in mention if kinds[n]["type"] == "number"]
    dates = [n for n in mention if kinds[n]["type"] == "date"]
    lim = re.search(r"(?:top|first|biggest|largest|highest|most)\s+(\d{1,3})\b|\b(\d{1,3})\s+(?:biggest|largest|highest|top|most)\b", text)
    low_lim = re.search(r"(?:bottom|lowest|smallest|fewest|least)\s+(\d{1,3})\b", text)
    if lim:
        spec["limit"] = int(lim.group(1) or lim.group(2))
        used.add(str(spec["limit"]))
    if low_lim:
        spec["limit"], spec["sort"] = int(low_lim.group(1)), "asc"
    elif re.search(r"\b(bottom|lowest|smallest|fewest|least)\b", text):
        spec["sort"] = "asc"
    agg = "count"
    for rx, a in ((r"\b(total|sum|add up)\b", "sum"), (r"\b(average|avg|mean)\b", "avg"), (r"\bmedian\b", "median"), (r"\b(max|maximum|highest|largest|biggest)\b(?!\s+\d)", "max"), (r"\b(min|minimum|lowest|smallest)\b(?!\s+\d)", "min"),
                  (r"\b(distinct|unique|different)\b", "distinct")):
        if re.search(rx, text):
            agg = a
            break
    measure = numeric[0] if numeric else None
    if by_number and agg == "count":
        agg, measure = "sum", by_number
    if agg in ("sum", "avg", "median", "max", "min") and not measure:
        pick = next((c["name"] for c in prof if c["type"] == "number" and c["role"] in ("count", "cost")), None) or next((c["name"] for c in prof if c["type"] == "number"), None)
        if pick:
            measure = pick
            notes.append(f"No number column was named, so {agg} uses '{pick}'")
        else:
            agg = "count"
    if agg == "distinct":
        target = next((n for n in mention if n != by), None)
        spec["metrics"] = [{"agg": "distinct", "col": target}] if target else [{"agg": "count", "col": None}]
    elif agg != "count" and measure:
        spec["metrics"] = [{"agg": agg, "col": measure}]
    else:
        spec["metrics"] = [{"agg": "count", "col": None}]

    # filters: dates, numbers, blanks, values
    act = next((n for n in dates), None) or next((c["name"] for c in prof if c["role"] == "activity"), None) or next((c["name"] for c in prof if c["type"] == "date"), None)
    d = re.search(r"(?:older than|not used (?:in|for)|inactive (?:for|in)|no activity (?:in|for)|not signed in (?:for|in)|haven'?t signed in (?:for|in)|not logged in (?:for|in)|stale (?:for|in)|unused (?:for|in)|idle (?:for|in)|dormant (?:for|in)|longer than|more than|over)\s+(\d+)\s*(day|week|month|year)s?\b", text)
    dn = re.search(r"(?:in the last|within the last|past|last)\s+(\d+)\s*(day|week|month|year)s?\b", text)
    if d and act and (re.search(r"older|not used|inactive|no activity|not signed|haven|not logged|stale|unused|idle|dormant", d.group(0)) or dates):
        days = int(d.group(1)) * _UNIT[d.group(2)]
        spec["filters"].append({"col": act, "op": "stale" if re.search(r"inactive|no activity|not signed|haven|not logged|stale|unused|not used|idle|dormant", d.group(0)) else "older", "value": days})
        used.update(re.findall(r"[a-z0-9]+", d.group(0)))
    elif dn and act:
        spec["filters"].append({"col": act, "op": "newer", "value": int(dn.group(1)) * _UNIT[dn.group(2)]})
        used.update(re.findall(r"[a-z0-9]+", dn.group(0)))
    if re.search(r"\bnever\b", text) and act:
        spec["filters"].append({"col": act, "op": "empty", "value": None})
        used.update(re.findall(r"[a-z0-9]+", re.search(r"never(?:\s+(?:signed|logged|used|active|accessed|seen)(?:\s+(?:in|on))?)?", text).group(0)))
    num_col = measure or next((c["name"] for c in prof if c["type"] == "number" and c["role"] in ("count", "cost")), None) or next((c["name"] for c in prof if c["type"] == "number"), None)
    for rx, op in ((r"(?:more than|over|above|greater than|at least|exceed(?:s|ing)?|bigger than)\s+\$?([\d,.]+)\s*(k|m|thousand|million)?\b", "gt"), (r"(?:less than|under|below|fewer than|at most|smaller than)\s+\$?([\d,.]+)\s*(k|m|thousand|million)?\b", "lt")):
        m = re.search(rx, text)
        if m and num_col and not (d and m.group(0) in d.group(0)):
            try:
                v = float(m.group(1).replace(",", "")) * {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6}.get((m.group(2) or ""), 1)
            except ValueError:
                continue
            spec["filters"].append({"col": num_col, "op": op, "value": v})
            used.update(re.findall(r"[a-z0-9]+", m.group(0)))
            notes.append(f"'{num_col}' used for the number")
    if re.search(r"\b(blank|missing|empty|without a value|no value)\b", text):
        target = next((n for n in mention if n not in (by,)), None)
        if target:
            spec["filters"].append({"col": target, "op": "empty", "value": None})
            used.update(["blank", "missing", "empty", "without", "value", "no"])
    for name in mention:
        m = re.search(r"(?<![a-z0-9])" + re.escape(name.lower()) + r"(?:s|es)?\s+(is not|isn't|!=|is|=|equals|contains|has|:)\s*(?:\"([^\"]+)\"|'([^']+)'|([a-z0-9@._&-]+))", text)
        if m:
            val = (m.group(2) or m.group(3) or m.group(4) or "").strip()
            op = "ne" if m.group(1) in ("is not", "isn't", "!=") else "contains" if m.group(1) in ("contains", "has") else "eq"
            if val and not any(f["col"] == name and f["value"] == val for f in spec["filters"]):
                spec["filters"].append({"col": name, "op": op, "value": val})
                used.update(re.findall(r"[a-z0-9]+", val))
                masked = re.sub(r"(?<![a-z0-9])" + re.escape(val.lower()) + r"(?![a-z0-9])", " ", masked)
    for col_name, val, neg in _find_values(t, masked, used):
        if not any(f["col"] == col_name and f["value"].lower() == val for f in spec["filters"] if isinstance(f["value"], str)):
            spec["filters"].append({"col": col_name, "op": "ne" if neg else "eq", "value": val})
    leftovers = [w for w in re.findall(r"[a-z0-9@][a-z0-9@._'+-]*", masked) if w not in used and w not in STOP and len(w) > 1 and not w.replace(",", "").replace(".", "").isdigit()]
    leftovers = [w.strip("._'-") for w in leftovers if w.strip("._'-")][:3]
    for w in leftovers:
        spec["filters"].append({"col": "*", "op": "contains", "value": w})

    # grouping: an explicit 'by X', or 'which X ...' naming one categorical column
    if by:
        spec["groupBy"] = [by]
    else:
        cats = [n for n in mention if kinds[n]["type"] in ("category", "boolean", "email", "id", "text", "date") and not any(f["col"] == n for f in spec["filters"])]
        if len(cats) == 1 and re.search(r"\b(which|what|who|top|most|each|every|biggest|largest|highest|breakdown|distribution)\b", text) and agg in ("count", "sum", "avg", "max", "min", "median"):
            spec["groupBy"] = [cats[0]]
    if spec["groupBy"] and spec["metrics"][0]["agg"] == "count" and not numeric:
        g = kinds[spec["groupBy"][0]]
        pick = next((c["name"] for c in prof if c["type"] == "number" and c["role"] in ("count", "cost")), None) or next((c["name"] for c in prof if c["type"] == "number"), None)
        if pick and g["distinct"] >= 0.9 * max(1, g["filled"]):
            spec["metrics"] = [{"agg": "sum", "col": pick}]
            notes.append(f"Each {g['name']} appears about once, so they are ranked by '{pick}'")
    if spec["limit"] is None:
        spec["limit"] = 15 if spec["groupBy"] else 50
    spec = normalize_spec(t, spec)
    return spec, notes


def ask(t, question):
    """{interpreted, text, columns, rows, matched}: the deterministic answer to a plain-English question about one table."""
    q = (question or "").strip()
    if len(q) < 2:
        return {"interpreted": "", "text": "Type a question, for example: how many rows are older than 90 days, or: top 10 values by a column.", "columns": [], "rows": []}
    try:
        spec, notes = parse_question(t, q)
        res = run(t, spec)
    except ValueError as e:
        return {"interpreted": "", "text": str(e), "columns": [], "rows": []}
    desc = describe(spec) + ("; " + "; ".join(notes) if notes else "")
    pct = f"{100.0 * res['matched'] / t.n:.1f}%" if t.n else "0%"
    if res["mode"] == "rows":
        text = f"{res['matched']:,} of {t.n:,} rows match ({pct})." + (f" The first {len(res['rows'])} are shown." if res["matched"] > len(res["rows"]) else "")
    elif res["mode"] == "value":
        got = res["rows"][0][0] if res["rows"] else None
        text = (f"{_label(spec['metrics'][0])}: {got:,}" if isinstance(got, (int, float)) else "No value could be worked out") + f" (over {res['matched']:,} matching rows, {pct} of the table)."
    else:
        text = f"{res['groups']:,} groups from {res['matched']:,} matching rows ({pct} of the table)." + (f" The top {len(res['rows'])} are shown." if res["groups"] > len(res["rows"]) else "")
    if not res["matched"]:
        text = "No rows match. Check the spelling of the value, or try fewer words."
    return {"interpreted": desc, "text": text, **{k: res[k] for k in ("columns", "rows", "matched", "mode")}, "total": t.n}


# ---- findings

def _top_share(prof_col, n):
    return [(v, c, 100.0 * c / n) for v, c in prof_col["top"]]


def insights(t, ctx=None):
    """What stands out in one table: [{level: good|info|warn, title, detail, question?}], most useful first. `ctx` may hold `people` (directory by address) and `own` (company mail domains)."""
    ctx = ctx or {}
    prof, n, out = t.profile(), t.n, []
    if not n:
        return [{"level": "warn", "title": "This sheet has no rows", "detail": "Nothing to analyse."}]
    filled = sum(c["filled"] for c in prof)
    cells = n * len(prof)
    out.append({"level": "info", "title": f"{n:,} rows and {len(prof)} columns, {100.0 * filled / cells:.0f}% filled in",
                "detail": "Column types found: " + ", ".join(f"{k} {v}" for k, v in Counter(c["type"] for c in prof).most_common()) + "."})
    # time and staleness
    for c in [c for c in prof if c["role"] == "activity"][:2]:
        st = c["stats"]
        stale = {d: st["older"][str(d)] + c["empty"] for d in (30, 90, 180, 365)}
        out.append({"level": "warn" if stale[90] * 5 > n else "info", "title": f"{stale[90]:,} of {n:,} rows ({100.0 * stale[90] / n:.0f}%) show no '{c['name']}' in the last 90 days",
                    "detail": f"{c['empty']:,} are blank, and the latest value is {st['max']}. Over 30 days: {stale[30]:,}; 180 days: {stale[180]:,}; a year: {stale[365]:,}.", "question": f"how many rows where {c['name']} not used in 90 days"})
    for c in [c for c in prof if c["type"] == "date" and c["role"] != "activity"][:1]:
        st = c["stats"]
        months = st["byMonth"]
        if len(months) >= 4:
            last, prev = sum(v for _, v in months[-3:]), sum(v for _, v in months[-6:-3])
            if prev and abs(last - prev) / prev > 0.25:
                out.append({"level": "info", "title": f"'{c['name']}' {'rose' if last > prev else 'fell'} {abs(100.0 * (last - prev) / prev):.0f}% over the last three months", "detail": f"{last:,} rows in the last three months against {prev:,} in the three before, between {st['min']} and {st['max']}.",
                            "question": f"number of rows by {c['name']}"})
        if st["future"]:
            out.append({"level": "warn", "title": f"{st['future']:,} dates in '{c['name']}' are in the future", "detail": "Check whether the export was filtered or the dates were entered wrongly."})
    # status and categories
    for c in [c for c in prof if c["role"] == "status"][:2]:
        top = _top_share(c, n)
        bad = [(v, k, p) for v, k, p in top if any(w in v.lower() for w in BAD_WORDS)]
        out.append({"level": "warn" if bad else "info", "title": f"{c['name']}: " + ", ".join(f"{v} {p:.0f}%" for v, _, p in top[:3]), "detail": (f"{bad[0][1]:,} rows are '{bad[0][0]}'. " if bad else "") + f"{c['distinct']:,} different values.",
                    "question": f"how many rows where {c['name']} is {(bad or top)[0][0]}"})
    cats = [c for c in prof if c["type"] in ("category", "boolean") and c["role"] != "status" and 2 <= c["distinct"] <= 60 and not c["personal"]][:3]
    for c in cats:
        top = _top_share(c, n)
        out.append({"level": "info", "title": f"{c['name']}: {top[0][0]} is {top[0][2]:.0f}% of rows", "detail": "Biggest values: " + "; ".join(f"{v} ({k:,}, {p:.0f}%)" for v, k, p in top[:4]) + f". {c['distinct']:,} different values in total.", "question": f"number of rows by {c['name']}"})
    # concentration of a measure
    measures = sorted([c for c in prof if c["type"] == "number" and c["stats"] and c["stats"]["sum"]], key=lambda c: (c["role"] not in ("count", "cost"), c["index"]))[:2]
    dims = [c for c in prof if c["type"] in ("category", "email", "id", "text") and 2 <= c["distinct"] <= max(5, int(0.9 * n)) and c["fillPct"] >= 50]
    dims.sort(key=lambda c: (c["role"] not in ("user", "department", "license"), not c["personal"], c["distinct"]))
    for m in measures:
        sums = Counter()
        for k, v in zip(t.strs(dims[0]["index"]) if dims else [], t.nums(m["index"])):
            if v and k:
                sums[k] += v
        if len(sums) >= 5 and dims:
            tot, run_, need = sum(sums.values()), 0, 0
            for need, (_, v) in enumerate(sums.most_common(), 1):
                run_ += v
                if run_ >= 0.8 * tot:
                    break
            top3 = sums.most_common(3)
            out.append({"level": "good", "title": f"{need:,} of {len(sums):,} {dims[0]['name']} values make up 80% of '{m['name']}'", "detail": "Biggest: " + "; ".join(f"{k} ({v:,.0f}, {100.0 * v / tot:.1f}%)" for k, v in top3) + ".",
                        "question": f"top 10 {dims[0]['name']} by total {m['name']}", "personal": dims[0]["personal"]})
        s = m["stats"]
        if s["outliers"]:
            out.append({"level": "info", "title": f"{s['outliers']:,} unusually large or small values in '{m['name']}'", "detail": f"Median {s['median']:,}, 90th percentile {s['p90']:,}, largest {s['max']:,}. A few rows far above the rest often explain a total.",
                        "question": f"rows where {m['name']} over {s['p90']}"})
    # who is in the file, against the directory
    people = ctx.get("people") or {}
    for c in [c for c in prof if c["type"] == "email"][:1]:
        vals = [v.lower() for v in t.strs(c["index"]) if v]
        if people and vals:
            known = [people[v] for v in vals if v in people]
            gone = sum(1 for p in known if p.get("enabled") is False)
            guest = sum(1 for p in known if p.get("guest"))
            unknown = len(vals) - len(known)
            out.append({"level": "warn" if gone or unknown * 4 > len(vals) else "info", "title": f"Of {len(vals):,} addresses in '{c['name']}', {len(known):,} are in the directory, {gone:,} of them disabled",
                        "detail": f"{unknown:,} are not in the directory (shared mailboxes, services, former staff or outside addresses)" + (f"; {guest:,} are guests" if guest else "") + ".", "personal": True})
        dom = c["stats"].get("domains") or []
        own = [o.lower() for o in ctx.get("own") or []]
        if dom:
            other = sum(k for d, k in dom if not any(d == o or d.endswith("." + o) for o in own)) if own else 0
            out.append({"level": "info", "title": f"Most common address domain in '{c['name']}': {dom[0][0]} ({100.0 * dom[0][1] / c['filled']:.0f}%)", "detail": f"{c['stats']['domainCount']:,} domain{'s' if c['stats']['domainCount'] != 1 else ''}" + (f"; {other:,} of the top ten domains' addresses are outside {', '.join(own)}" if own and other else "") + "."})
    lic = next((c for c in prof if c["role"] == "license"), None)
    act = next((c for c in prof if c["role"] == "activity"), None)
    if lic and act:
        cutoff = t.today - timedelta(days=90)
        stale = Counter(l for l, d in zip(t.strs(lic["index"]), t.dates(act["index"])) if l and (d is None or d < cutoff))
        if stale:
            out.append({"level": "warn", "title": f"Licences on rows with no recent '{act['name']}': " + ", ".join(f"{k} ({v:,})" for k, v in stale.most_common(3)),
                        "detail": "These are the best candidates to review for reclaiming, once you confirm the activity column is the right evidence.", "question": f"number of rows by {lic['name']} where {act['name']} not used in 90 days"})
    dep = next((c for c in prof if c["role"] == "department" and c["distinct"] >= 2), None)
    if dep and act:
        cutoff = t.today - timedelta(days=90)
        stale = Counter(l for l, d in zip(t.strs(dep["index"]), t.dates(act["index"])) if l and (d is None or d < cutoff))
        if stale:
            out.append({"level": "info", "title": f"Most stale rows by {dep['name']}: " + ", ".join(f"{k} ({v:,})" for k, v in stale.most_common(3)), "detail": "Rows with no activity in 90 days, counted per " + dep["name"] + ".", "question": f"number of rows by {dep['name']} where {act['name']} not used in 90 days"})
    # data quality
    dup = t.duplicate_rows()
    if dup:
        out.append({"level": "warn", "title": f"{dup:,} rows repeat an earlier row exactly", "detail": "Counts and totals will be inflated unless you remove the repeats."})
    blanks = [c for c in prof if c["fillPct"] < 70 and c["filled"]]
    if blanks:
        out.append({"level": "warn", "title": f"{len(blanks):,} columns are mostly blank", "detail": ", ".join(f"{c['name']} ({100 - c['fillPct']:.0f}% blank)" for c in blanks[:5]) + "."})
    rep = [c for c in prof if c["type"] == "id" and any("repeated" in x for x in c["notes"])]
    for c in rep[:2]:
        out.append({"level": "warn", "title": f"'{c['name']}' has repeated values", "detail": c["notes"][0] + ". If this column should be unique, the file has duplicates or several rows per item."})
    const = [c["name"] for c in prof if any("same value" in x for x in c["notes"])]
    if const:
        out.append({"level": "info", "title": f"{len(const):,} columns hold a single value", "detail": ", ".join(const[:6]) + ". They add nothing to an analysis."})
    return out


def column_view(t, name):
    """The shape of one column: bars for a category or an address domain, a histogram for numbers, months for dates."""
    i = t.idx(name)
    if i is None:
        raise ValueError(f"There is no column called '{str(name)[:60]}'.")
    c = t.profile()[i]
    base = {"name": c["name"], "type": c["type"], "role": c["role"], "filled": c["filled"], "empty": c["empty"], "distinct": c["distinct"], "stats": {k: v for k, v in c["stats"].items() if k not in ("byMonth", "domains", "older")}}
    if c["type"] == "number":
        vals = [v for v in t.nums(i) if v is not None]
        lo, hi = min(vals), max(vals)
        step = (hi - lo) / 10 or 1
        bins = Counter(min(int((v - lo) / step), 9) for v in vals)
        return {**base, "kind": "histogram", "bars": [{"label": f"{_round(lo + k * step):,} to {_round(lo + (k + 1) * step):,}", "value": bins.get(k, 0)} for k in range(10)]}
    if c["type"] == "date":
        return {**base, "kind": "months", "bars": [{"label": m, "value": v} for m, v in c["stats"]["byMonth"][-36:]]}
    cnt = Counter(t.strs(i))
    cnt.pop("", None)
    if c["type"] == "email":
        cnt = Counter(s.rsplit("@", 1)[1].lower() for s in cnt.elements() if "@" in s)
    return {**base, "kind": "values", "bars": [{"label": k[:80], "value": v} for k, v in cnt.most_common(20)], "more": max(0, len(cnt) - 20)}


def rows_page(t, offset=0, limit=100, q=""):
    q = (q or "").strip().lower()
    rows = [r for r in t.rows if not q or q in " ".join(str(c) for c in r).lower()] if q else t.rows
    off = max(0, int(offset or 0))
    lim = max(1, min(int(limit or 100), 500))
    return {"columns": t.columns, "rows": rows[off:off + lim], "matched": len(rows), "total": t.n, "offset": off}


def overview(t, ctx=None, plain=None):
    """The column profile of `t` and the findings about the file itself (`plain` is the table before tenant columns were added)."""
    cols = []
    for c in t.profile():
        stats = {k: v for k, v in c["stats"].items() if k != "byMonth"}
        cols.append({**{k: c[k] for k in ("index", "name", "type", "role", "personal", "tenant", "filled", "empty", "fillPct", "distinct", "top", "notes")}, "stats": stats})
    return {"rows": t.n, "columns": cols, "insights": insights(plain or t, ctx)}


# ---- the AI read: it plans queries, this module runs them, and it writes up the results

def _schema(t):
    out = []
    for c in t.profile():
        if c.get("tenant"):
            e["fromTenant"] = True
        e = {"name": c["name"], "type": c["type"], "role": c["role"] or None, "filledPct": c["fillPct"], "distinct": c["distinct"]}
        if c["type"] in ("category", "boolean") and not c["personal"]:
            e["topValues"] = [[v[:40], k] for v, k in c["top"][:8]]
        if c["type"] == "number" and c["stats"]:
            e["stats"] = {k: c["stats"][k] for k in ("sum", "median", "min", "max")}
        if c["type"] == "date" and c["stats"]:
            e["range"] = [c["stats"]["min"], c["stats"]["max"]]
        out.append(e)
    return out


class Aliases:
    """Replaces values from personal columns with person-N before a model sees them, and puts them back in what it writes."""

    def __init__(self, include_personal=False):
        self.on, self.fwd, self.back = not include_personal, {}, {}

    def label(self, value):
        s = str(value)
        if not self.on or not s or s in ("(blank)",):
            return value
        if s not in self.fwd:
            self.fwd[s] = f"person-{len(self.fwd) + 1}"
            self.back[self.fwd[s]] = s
        return self.fwd[s]

    def restore(self, text):
        return re.sub(r"person-\d+", lambda m: self.back.get(m.group(0), m.group(0)), str(text))


def _safe_result(t, spec, res, al):
    """The result as the model may see it: values in personal columns are labelled."""
    personal = {c["name"] for c in t.profile() if c["personal"]}
    cols = res["columns"]
    rows = []
    for r in res["rows"][:25]:
        rows.append([al.label(v) if cols[i] in personal and v not in ("", None) else v for i, v in enumerate(r)])
    return {"title": spec["title"] or describe(spec), "columns": cols, "rows": rows, "matched": res["matched"], "of": res["total"], "groups": res["groups"]}


def ai_analyze(provider, ppm_ai, t, question, ctx=None, include_personal=False, review=False, plain=None, tenant_findings=None):
    """Plan queries with the model (unless it is a general review), run them here, then have the model write up what they show."""
    ctx = ctx or {}
    al = Aliases(include_personal)
    found = list(tenant_findings or []) + insights(plain or t, ctx)
    question = str(question or "").strip()[:1500] or "Give a general review of this file: what stands out and what an administrator should do about it."
    ran, skipped = [], []
    if not review:
        plan = ppm_ai._loads(provider.complete(ppm_ai.ANALYZER_PLAN_SYSTEM, json.dumps({"question": question, "today": t.today.strftime("%Y-%m-%d"), "rows": t.n, "columns": _schema(t)})))
        for q in (plan.get("queries") if isinstance(plan.get("queries"), list) else [])[:4]:
            try:
                spec = normalize_spec(t, q)
                ran.append((spec, run(t, spec)))
            except ValueError as e:
                skipped.append(str(e))
    safe = [_safe_result(t, s, r, al) for s, r in ran]
    facts = {"question": question, "today": t.today.strftime("%Y-%m-%d"), "rows": t.n, "columns": [{k: v for k, v in e.items() if k != "topValues"} for e in _schema(t)],
             "findings": [{"title": i["title"], "detail": i["detail"]} for i in found if not i.get("personal") or include_personal][:12], "queryResults": safe}
    out = ppm_ai._loads(provider.complete(ppm_ai.ANALYZER_SUMMARY_SYSTEM, json.dumps(facts)))
    lines = lambda v, n: [al.restore(x)[:500] for x in (v if isinstance(v, list) else [])[:n] if isinstance(x, (str, int, float))]  # noqa: E731
    recs = out.get("recommendations") if isinstance(out.get("recommendations"), list) else []
    return {"provider": provider.name, "answer": al.restore(out.get("answer", ""))[:3000], "findings": lines(out.get("findings"), 8),
            "recommendations": [{"title": al.restore(r.get("title", ""))[:200], "why": al.restore(r.get("why", ""))[:500]} for r in recs[:6] if isinstance(r, dict)], "followUps": lines(out.get("followUps"), 5),
            "queries": [{"title": s["title"] or describe(s), "description": describe(s), "columns": r["columns"], "rows": r["rows"][:50], "matched": r["matched"], "total": r["total"], "mode": r["mode"]} for s, r in ran],
            "skipped": skipped[:4], "aliased": len(al.back)}
