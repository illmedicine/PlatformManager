"""Ingest: reads uploaded .xlsx and .csv exports with the standard library only.

No third-party readers. An .xlsx is a zip of XML parts, so it is parsed directly:
workbook.xml for sheet order and names, the rels part for the sheet targets,
sharedStrings.xml for text, styles.xml to tell date-formatted numbers from plain ones.
"""
import csv
import io
import json
import os
import re
import time
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from xml.etree import ElementTree as ET

import ppm_signins

MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
RELS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
DOC_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"

MAX_BYTES = 80 * 1024 * 1024
MAX_ROWS = 250_000
MAX_COLS = 256
HEADER_SCAN = 15

# Built-in numFmt ids that are dates or times (ECMA-376 section 18.8.30).
DATE_FMT_IDS = set(range(14, 23)) | set(range(45, 48)) | {27, 30, 36, 50, 57}
_DATE_CHARS = re.compile(r"[dmyhs]")
_ESCAPED = re.compile(r'\\.|"[^"]*"|\[[^\]]*\]')


def _col_index(ref):
    """'BA12' -> 52 (1-based column number)."""
    n = 0
    for ch in ref:
        if not ch.isalpha():
            break
        n = n * 26 + (ord(ch.upper()) - 64)
    return n


def _text_of(node):
    """Concatenate the <t> runs under a shared-string <si> or an inline <is>."""
    return "".join(t.text or "" for t in node.iter(MAIN + "t"))


def _shared_strings(z):
    if "xl/sharedStrings.xml" not in z.namelist():
        return []
    with z.open("xl/sharedStrings.xml") as fh:
        return [_text_of(si) for _, si in _iter_end(fh, MAIN + "si")]


def _iter_end(fh, tag):
    for ev, el in ET.iterparse(fh, events=("end",)):
        if el.tag == tag:
            yield ev, el
            el.clear()


def _date_style_ids(z):
    """Style indices whose number format renders a date or a time."""
    if "xl/styles.xml" not in z.namelist():
        return set()
    with z.open("xl/styles.xml") as fh:
        root = ET.parse(fh).getroot()
    custom = {}
    for nf in root.iter(MAIN + "numFmt"):
        code = _ESCAPED.sub("", nf.get("formatCode", ""))
        custom[int(nf.get("numFmtId", 0))] = bool(_DATE_CHARS.search(code.lower()))
    out = set()
    xfs = root.find(MAIN + "cellXfs")
    for i, xf in enumerate(xfs if xfs is not None else []):
        fid = int(xf.get("numFmtId", 0))
        if custom.get(fid, fid in DATE_FMT_IDS):
            out.add(i)
    return out


_EPOCH = datetime(1899, 12, 30, tzinfo=timezone.utc)


def _excel_date(value):
    """Excel serial -> ISO 8601. Whole numbers render as a plain date."""
    try:
        d = _EPOCH + timedelta(days=float(value))
    except (TypeError, ValueError, OverflowError):
        return value
    return d.strftime("%Y-%m-%d") if abs(float(value) % 1) < 1e-9 else d.strftime("%Y-%m-%dT%H:%M:%S")


def _sheet_targets(z):
    """[(sheet name, zip path)] in workbook order."""
    with z.open("xl/workbook.xml") as fh:
        wb = ET.parse(fh).getroot()
    rels = {}
    if "xl/_rels/workbook.xml.rels" in z.namelist():
        with z.open("xl/_rels/workbook.xml.rels") as fh:
            for rel in ET.parse(fh).getroot():
                rels[rel.get("Id")] = rel.get("Target", "")
    out = []
    sheets = wb.find(MAIN + "sheets")
    for sh in sheets if sheets is not None else []:
        target = rels.get(sh.get(DOC_REL + "id"), "")
        if not target:
            continue
        target = target.split("#")[0].lstrip("/")
        if not target.startswith("xl/"):
            target = "xl/" + target
        if target in z.namelist():
            out.append((sh.get("name", "Sheet"), target))
    return out


def _cell_value(c, strings, date_styles):
    t = c.get("t")
    if t == "inlineStr":
        node = c.find(MAIN + "is")
        return _text_of(node) if node is not None else ""
    v = c.find(MAIN + "v")
    if v is None or v.text is None:
        return ""
    raw = v.text
    if t == "s":
        try:
            return strings[int(raw)]
        except (ValueError, IndexError):
            return ""
    if t == "e":
        return raw
    if t == "b":
        return raw not in ("0", "false", "FALSE")
    if t == "str":
        return raw
    try:
        s = int(c.get("s") or 0)
    except ValueError:
        s = 0
    if s in date_styles:
        return _excel_date(raw)
    try:
        f = float(raw)
    except ValueError:
        return raw
    return int(f) if f.is_integer() and abs(f) < 2 ** 53 else f


def _read_sheet(z, path, strings, date_styles):
    rows, widest = [], 0
    with z.open(path) as fh:
        for _, r in _iter_end(fh, MAIN + "row"):
            cells = {}
            for c in r.findall(MAIN + "c"):
                idx = _col_index(c.get("r") or "")
                if 0 < idx <= MAX_COLS:
                    val = _cell_value(c, strings, date_styles)
                    if val != "":
                        cells[idx] = val
            if cells:
                widest = max(widest, max(cells))
                rows.append(cells)
            elif rows:
                rows.append({})
            if len(rows) >= MAX_ROWS:
                break
    width = min(widest, MAX_COLS)
    return [[r.get(i + 1, "") for i in range(width)] for r in rows]


def read_xlsx(blob):
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        if "xl/workbook.xml" not in z.namelist():
            raise ValueError("That .xlsx has no workbook part; it may be corrupt.")
        strings = _shared_strings(z)
        styles = _date_style_ids(z)
        return {name: _read_sheet(z, path, strings, styles) for name, path in _sheet_targets(z)}


def read_csv(blob):
    for enc in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            text = blob.decode(enc)
            break
        except (UnicodeDecodeError, UnicodeError):
            continue
    else:
        raise ValueError("Could not decode that file as text.")
    sample = text[:8192]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = []
    for row in csv.reader(io.StringIO(text), dialect):
        rows.append(row[:MAX_COLS])
        if len(rows) >= MAX_ROWS:
            break
    return {"Sheet1": rows}


def _clean(name, used):
    n = re.sub(r"\s+", " ", str(name or "").strip())
    n = n or "column"
    base, i = n, 2
    while n.lower() in used:
        n, i = f"{base} {i}", i + 1
    used.add(n.lower())
    return n


def split_header(rows):
    """Pick the header row: the earliest row whose filled width is close to the widest.

    Export sheets open with a title and a few notes before the real header, so the
    first non-empty row is usually wrong.
    """
    scan = rows[:HEADER_SCAN]
    if not scan:
        return [], []
    filled = [sum(1 for c in r if str(c).strip() != "") for r in scan]
    best = max(filled)
    if best <= 1:
        idx = filled.index(best)
    else:
        idx = next(i for i, n in enumerate(filled) if n >= best * 0.8)
    used = set()
    columns = [_clean(c, used) for c in rows[idx]]
    body = [r for r in rows[idx + 1:] if any(str(c).strip() != "" for c in r)]
    keep = [i for i, c in enumerate(columns)
            if c.lower() != "column" or any(str(r[i]).strip() != "" for r in body[:200] if i < len(r))]
    columns = [columns[i] for i in keep]
    out = []
    for r in body:
        out.append([r[i] if i < len(r) else "" for i in keep])
    return columns, out


def profile(columns):
    """Label a sheet so the reconciler knows which tables carry licence decisions."""
    low = {c.lower() for c in columns}

    def has(*names):
        return any(n in low for n in names)
    if ppm_signins.is_signin_log(columns):
        return "signin-log"
    if has("upn") and has("decision", "current answer", "system recommends"):
        return "renewal-decisions"
    if has("upn") or has("employee"):
        return "people"
    return "table"


def ingest(filename, blob, now=None, compact=True):
    """Parse an upload into a dataset dict ready to persist. `compact` shrinks sign-in log exports; the Insights Analyzer keeps every column."""
    if not blob:
        raise ValueError("That file is empty.")
    if len(blob) > MAX_BYTES:
        raise ValueError(f"That file is larger than {MAX_BYTES // (1024 * 1024)} MB.")
    name = os.path.basename(filename or "upload")
    ext = os.path.splitext(name)[1].lower()
    if ext in (".xlsx", ".xlsm"):
        raw = read_xlsx(blob)
    elif ext in (".csv", ".txt", ".tsv"):
        raw = read_csv(blob)
    else:
        raise ValueError("Upload an .xlsx, .xlsm, .csv or .tsv export.")
    sheets, total = {}, 0
    for sheet, rows in raw.items():
        columns, body = split_header(rows)
        if not columns:
            continue
        kind = profile(columns)
        if kind == "signin-log" and compact:
            columns, body = ppm_signins.compact(columns, body)
        sheets[sheet] = {"columns": columns, "rows": body, "rowCount": len(body), "profile": kind}
        total += len(body)
    if not sheets:
        raise ValueError("No readable tables were found in that file.")
    stamp = now or datetime.now(timezone.utc)
    return {
        "id": uuid.uuid4().hex[:12],
        "name": name,
        "uploaded": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bytes": len(blob),
        "sheets": sheets,
        "rowCount": total,
        "sheetNames": list(sheets),
    }


# ---- persistence (data/uploads/<id>.json; data/ is git-ignored)

def _dir(data_dir):
    d = os.path.join(data_dir, "uploads")
    os.makedirs(d, exist_ok=True)
    return d


def save(data_dir, ds):
    path = os.path.join(_dir(data_dir), f"{ds['id']}.json")
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(ds, fh)
    os.replace(tmp, path)
    return path


def load(data_dir, ds_id):
    path = os.path.join(_dir(data_dir), f"{os.path.basename(ds_id)}.json")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def load_all(data_dir):
    out = []
    for fn in sorted(os.listdir(_dir(data_dir))):
        if fn.endswith(".json"):
            try:
                with open(os.path.join(_dir(data_dir), fn), encoding="utf-8") as fh:
                    out.append(json.load(fh))
            except (OSError, ValueError):
                continue
    return sorted(out, key=lambda d: d.get("uploaded", ""), reverse=True)


def summarise(ds):
    """The listing view: metadata without the row payload."""
    return {k: ds[k] for k in ("id", "name", "uploaded", "bytes", "rowCount", "sheetNames")} | {
        "sheets": [{"name": n, "rowCount": s["rowCount"], "columns": s["columns"], "profile": s["profile"]}
                   for n, s in ds["sheets"].items()]}


def delete(data_dir, ds_id):
    path = os.path.join(_dir(data_dir), f"{os.path.basename(ds_id)}.json")
    if os.path.exists(path):
        os.remove(path)
        return True
    return False
