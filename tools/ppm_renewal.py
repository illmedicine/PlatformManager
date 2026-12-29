"""The Microsoft Renewal tool, hosted under /renewal/ on this server.

The renewal tool is a separate program on this PC (its own address and port). This module forwards a request under /renewal/ to it and gives the
answer back, with every address inside the page moved under /renewal/, so people use the whole tool from here, in the same browser tab and
behind Platform Manager's sign-in (every signed-in role may open it). The tool keeps its own rules: its pages still ask for their own PIN, and nothing it protects is opened
by this module.

Page map (mirror on this server -> original):
    /renewal/                          launcher (all business areas)                /
    /renewal/demo                      old launcher address, redirects              /demo
    /renewal/sites/<area>.html         one business area's dashboard (asks its PIN) /sites/<area>.html
    /renewal/sites/app.js|styles.css   the dashboards' script and style             /sites/app.js|styles.css
    /renewal/report, /privacy, /offline, /favicon.ico                               same path
    /renewal/api/...                   the tool's data and save calls               /api/...

What this module does and does not do:
    - It reaches only the address in config "renewalTool.upstream" (loopback by default), only the paths listed in ROUTES, and only GET, HEAD and POST.
    - It forwards the real client address in X-Forwarded-For (the tool records it for its save trace) and never one the browser sent.
    - It forwards only the tool's own cookies (renewalTool.cookiePrefix) and never Platform Manager's session cookie.
    - It never sends the browser's Origin or Referer, and never the signed-in person's name.
"""
import http.client
import logging
import re
import posixpath
from urllib.parse import unquote, urlsplit

log = logging.getLogger("ppm.renewal")

PREFIX = "/renewal"
ROUTES = ("api", "sites", "demo", "report", "privacy", "offline", "favicon.ico")
METHODS = ("GET", "HEAD", "POST")
MAX_REQUEST = 12 * 1024 * 1024
MAX_RESPONSE = 150 * 1024 * 1024
TIMEOUT = 180  # the workbook export is built on request and takes a while
TEXT_TYPES = ("text/html", "text/css", "text/javascript", "application/javascript", "application/x-javascript")
PASS_HEADERS = ("content-disposition", "cache-control", "last-modified", "etag", "retry-after", "content-language")
# A page that carries its own inline script and style (the dashboards do), so the page's content rules are as wide as Platform Manager's own are narrow;
# it may still only talk to this server.
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self' data:; "
       "connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'self'")

PAGE_MAP = [
    {"mirror": "/renewal/", "original": "/", "what": "Launcher: every business area and the demo links"},
    {"mirror": "/renewal/demo", "original": "/demo", "what": "Old launcher address (redirects to the launcher)"},
    {"mirror": "/renewal/sites/00-enterprise-master.html", "original": "/sites/00-enterprise-master.html", "what": "Enterprise master dashboard"},
    {"mirror": "/renewal/sites/private-business.html", "original": "/sites/private-business.html", "what": "Private Business dashboard"},
    {"mirror": "/renewal/sites/information-systems.html", "original": "/sites/information-systems.html", "what": "Information Systems dashboard"},
    {"mirror": "/renewal/sites/pgba.html", "original": "/sites/pgba.html", "what": "Partner dashboard"},
    {"mirror": "/renewal/sites/corporate.html", "original": "/sites/corporate.html", "what": "Corporate dashboard"},
    {"mirror": "/renewal/sites/companion-life.html", "original": "/sites/companion-life.html", "what": "Companion Life dashboard"},
    {"mirror": "/renewal/sites/pai.html", "original": "/sites/pai.html", "what": "PAI dashboard"},
    {"mirror": "/renewal/sites/palmetto-gba.html", "original": "/sites/palmetto-gba.html", "what": "Palmetto GBA dashboard"},
    {"mirror": "/renewal/sites/cgs.html", "original": "/sites/cgs.html", "what": "CGS dashboard"},
    {"mirror": "/renewal/sites/companion-data-services.html", "original": "/sites/companion-data-services.html", "what": "Companion Data Services dashboard"},
    {"mirror": "/renewal/sites/app.js", "original": "/sites/app.js", "what": "Dashboard script (its /api calls are moved under /renewal)"},
    {"mirror": "/renewal/sites/styles.css", "original": "/sites/styles.css", "what": "Dashboard style"},
    {"mirror": "/renewal/report", "original": "/report", "what": "Report page and its downloads"},
    {"mirror": "/renewal/privacy", "original": "/privacy", "what": "The tool's own privacy page"},
    {"mirror": "/renewal/offline", "original": "/offline", "what": "Offline page"},
    {"mirror": "/renewal/api/*", "original": "/api/*", "what": "Data, save and report calls from the pages (each still needs the area's PIN)"},
]

_NAMES = "|".join(re.escape(r) for r in ROUTES)
# an address the page writes as text: in quotes, in a template, in url(...), after = or after ${BASE}
_QUOTED = re.compile(r"""(["'`(=])/(""" + _NAMES + r")(?![A-Za-z0-9_-])")
_BASE = re.compile(r"(\$\{BASE\})/(" + _NAMES + r")(?![A-Za-z0-9_-])")


def settings(cfg):
    """(upstream host, port, Host header, cookie prefix) from config "renewalTool", or None when it is off or not valid."""
    c = (cfg or {}).get("renewalTool") or {}
    if not c.get("enabled"):
        return None
    m = re.fullmatch(r"http://([A-Za-z0-9.\-]{1,100})(?::(\d{1,5}))?/?", str(c.get("upstream") or ""))  # plain http on this PC or the local network: the tool has no certificate
    if not m:
        return None
    host, port = m.group(1), int(m.group(2) or 80)
    if not 0 < port < 65536:
        return None
    return {"host": host, "port": port, "hostHeader": str(c.get("host") or f"{host}:{port}")[:200], "cookiePrefix": str(c.get("cookiePrefix") or "")[:40]}


def rewrite_text(text):
    """Page text with every address of the tool moved under /renewal/."""
    text = _BASE.sub(lambda m: f"{m.group(1)}{PREFIX}/{m.group(2)}", text)
    return _QUOTED.sub(lambda m: f"{m.group(1)}{PREFIX}/{m.group(2)}", text)


def rewrite_location(value, st):
    """A redirect address of the tool as an address on this server."""
    v = value.strip()
    sp = urlsplit(v)
    if sp.scheme in ("http", "https") or v.startswith("//"):
        if (sp.hostname or "").lower() not in {st["host"].lower(), st["hostHeader"].split(":")[0].lower()}:
            return PREFIX + "/"  # never send the person to an address that is not the tool's own
        v = sp.path or "/"
        if sp.query:
            v += "?" + sp.query
    if v.startswith("/") and not v.startswith("//") and not v.startswith(PREFIX + "/") and v != PREFIX:
        return PREFIX + v
    return v if v.startswith("/") else PREFIX + "/"


def rewrite_set_cookie(value):
    """A cookie of the tool, kept to the /renewal path of this server and to this host only."""
    parts = [p.strip() for p in value.split(";")]
    out = [parts[0]]
    for p in parts[1:]:
        low = p.lower()
        if low.startswith(("domain=", "path=")):
            continue
        out.append(p)
    out.append("Path=" + PREFIX + "/")
    return "; ".join(out)


def request_headers(h, st):
    """What may be passed to the tool: the real client address, its own cookies, what the page says it accepts and what it sends."""
    out = {"Host": st["hostHeader"], "X-Forwarded-For": h.client_address[0].split("%")[0], "Accept-Encoding": "identity", "Connection": "close"}
    for k in ("Accept", "Accept-Language", "Content-Type", "User-Agent", "If-None-Match", "If-Modified-Since"):
        v = h.headers.get(k)
        if v:
            out[k] = v[:2000]
    pre = st["cookiePrefix"]
    mine = [c.strip() for c in (h.headers.get("Cookie") or "").split(";") if c.strip() and (not pre or c.strip().startswith(pre))]
    if mine:
        out["Cookie"] = "; ".join(mine)[:4000]
    return out


def safe_target(path):
    """The path to ask the tool for ("/x/y"), or None when it is not one of the tool's pages."""
    if path != PREFIX and not path.startswith(PREFIX + "/"):
        return None
    rest = unquote(path[len(PREFIX):]) or "/"
    if "\\" in rest or "\x00" in rest or any(ord(c) < 32 for c in rest) or rest.startswith("//"):
        return None
    if posixpath.normpath(rest) != rest.rstrip("/") and rest != "/":
        return None
    first = rest.lstrip("/").split("/")[0]
    if rest != "/" and first not in ROUTES:
        return None
    return path[len(PREFIX):] or "/"


def _page(h, status, title, message):
    h._auth_page(status, title, message, [("Back to Platform Manager", "/")])


def handle(h, hub, method):
    """Answer one request under /renewal/. The caller has already checked the person may open it."""
    st = settings(hub.cfg)
    if not st:
        return _page(h, 404, "Microsoft Renewal is not connected", "The renewal tool has not been connected to this server yet. An administrator can switch it on with renewalTool in the configuration.")
    if method not in METHODS:
        return h._json(405, {"error": "method not allowed"})
    sp = urlsplit(h.path)
    target = safe_target(sp.path)
    if target is None:
        return _page(h, 404, "Not found", "That page is not part of the Microsoft Renewal tool.")
    if sp.path == PREFIX:
        return h._redirect(PREFIX + "/", head=method == "HEAD")
    body = None
    if method == "POST":
        n = int(h.headers.get("Content-Length") or 0)
        if n > MAX_REQUEST:
            return h._json(413, {"error": "That request is too large."})
        body = h.rfile.read(n) if n > 0 else b""
    url = sp.path[len(PREFIX):] or "/"
    if sp.query:
        url += "?" + sp.query
    conn = http.client.HTTPConnection(st["host"], st["port"], timeout=TIMEOUT)
    try:
        conn.request("GET" if method == "HEAD" else method, url, body=body, headers=request_headers(h, st))
        r = conn.getresponse()
        data = r.read(MAX_RESPONSE + 1)
        status, rh = r.status, r.getheaders()
    except (OSError, http.client.HTTPException) as e:
        log.warning("renewal tool unreachable: %s", e)
        return _page(h, 502, "The renewal tool is not answering", "Platform Manager could not reach the Microsoft Renewal tool on this server. Try again in a minute; if it keeps happening, tell the administrator.")
    finally:
        conn.close()
    if len(data) > MAX_RESPONSE:
        return _page(h, 502, "Too large", "The renewal tool's answer was too large to pass on.")
    ctype, extra, cookies, encoded = "application/octet-stream", {}, [], False
    for k, v in rh:
        lk = k.lower()
        if lk == "content-type":
            ctype = v
        elif lk == "location":
            extra["Location"] = rewrite_location(v, st)
        elif lk == "set-cookie":
            cookies.append(rewrite_set_cookie(v))
        elif lk == "content-encoding" and v.lower() not in ("", "identity"):
            encoded = True
        elif lk in PASS_HEADERS:
            extra[k] = v
    if cookies:
        extra["Set-Cookie"] = cookies
    if ctype.split(";")[0].strip().lower() in TEXT_TYPES and not encoded:
        text = data.decode("utf-8", "replace")
        data = rewrite_text(text).encode("utf-8")
        if "charset" not in ctype.lower():
            ctype += "; charset=utf-8"
    extra.setdefault("Cache-Control", "no-store")
    extra["Content-Security-Policy"] = CSP
    extra["X-Frame-Options"] = "SAMEORIGIN"
    h._send(status, data, ctype, method == "HEAD", extra)
