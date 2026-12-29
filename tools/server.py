#!/usr/bin/env python3
"""Platform Manager server. Python 3.9+ stdlib only.

    python tools/server.py                      # uses config/powerplatform.json, or demo data if it does not exist
    python tools/server.py --demo               # force demo data
    python tools/server.py --port 8780 --host 127.0.0.1

Serves index.html and assets/ only, plus a JSON API under /api (restricted to allowedCidrs, loopback by default):
    GET  /api/status            connector health + sign-in state
    GET  /api/data/<module>     platform | licensing | usage | powerbi | purview | dataverse | datalake
    GET  /api/insights          governance findings derived from the data
    GET  /api/access            client IP and machine name of everyone who has opened the app
    GET  /api/history           trend points (Data Lake, local file, or demo)
    POST /api/sync              refresh now (optional {"module": "platform"}); requires header X-PPM: 1
    POST /api/auth/start        begin delegated device-code sign-in
    GET  /api/auth/state        device-code progress
    POST /api/uploads           ingest an .xlsx or .csv export; raw body, name in header X-PPM-Filename
    GET  /api/uploads           list ingested exports
    GET  /api/uploads/<id>      one export; ?sheet=&offset=&limit= returns rows
    POST /api/uploads/<id>/delete   remove an ingested export
    GET  /api/analyzer          admin: Insights Analyzer. POST /api/analyzer uploads any .xlsx/.csv (raw body, X-PPM-Filename); GET /api/analyzer/<id>?sheet=&join= profile, findings and the match to live tenant data, /rows, /column; POST /api/analyzer/<id>/ask|ai|delete
    GET  /api/search?q=         plain-English search across ingested exports
    GET  /api/latest?product=   admin: the latest-activity panel for powerplatform, m365, powerbi, sharepoint, copilot or dynamics
    GET  /api/fabric            live Power BI capacities, measured utilisation from uploads, planning defaults
    POST /api/fabric/plan       Premium to Fabric sizing options (JSON body)
    GET  /api/azure/fabric      admin: every Azure Fabric capacity the application can read and whether it is running; POST /api/azure/fabric/action {id, action: suspend|resume, confirm} pauses or resumes one named in fabricControl.capacities (off unless fabricControl.enabled; audited)
    GET  /api/azure/subscription/<id>  admin: one subscription from the top down (resource groups, resources and links, cost, Advisor, Fabric capacities)
    GET  /api/fabric/topology   interactive migration topology (data/docs/fabric-topology, git-ignored)
    GET  /api/fabric/sources    admin: data sources behind the Power BI models, where each lives, the recorded size, and a capacity cross-check; POST /api/fabric/sources/size {key, gb} or {rows} records sizes (audited)
    GET  /api/fabric/gateways   admin: Power BI gateways (people and groups held against the limit, roles) and their connections (owners, use, duplicates), read through the Fabric API
    GET  /api/tableau/inventory admin: the imported Tableau data source export, assessed for the move to Fabric; POST /api/tableau/inventory imports one (raw body, X-PPM-Filename; audited), POST /api/tableau/inventory/delete removes it (audited)
    GET  /api/govern/labels     admin: Purview sensitivity labels (definitions, labelled groups, label events from the audit log and Power BI); /api/govern/tags Azure resource tags and the classification tag
    GET  /api/docs              reference decks kept under data/docs (git-ignored)
    GET  /api/docs/<id>         one deck: slides and review notes
    GET  /api/docs/<id>/<file>  a slide image, or the original deck as a download
    GET  /api/person?q=         everything held about one person
    GET  /api/people?q=         find people by name or address (live directory)
    GET  /api/people/profile?upn=   one person: licences, last sign-in and the latest trace per application
    GET  /api/people/usage?product=  per-person usage for powerplatform | m365 | powerbi | dynamics | sharepoint | copilot
    GET  /api/people/product?product=&upn=  one person inside one product: what they built, ran or opened, and what went wrong
    GET  /api/people/products?upn=  headline numbers and first problems for every product (the overview lookup)
    GET  /api/e7/evidence       who holds E5, Copilot and Power Platform premium licences, and how much of Copilot is used (the E5 vs E7 decision)
    POST /api/builder/assist    {product, description}: a draft (script, query or design) from that product's AI Builder agent; nothing is run
    POST /api/people/copilot-compare  {upn}: an AI read of that person's Copilot use against their peers (aggregates only are sent to the model)
    POST /api/pull              {source: copilot | sharepoint, wait?: true}: read that product's audit events on their own, deeper than the sweep, and merge them in; wait queues it behind a running sync or pull
    GET  /api/decisions?dataset=    check recorded licence decisions against live data; &insight=&days= limits it to one insight
    GET  /api/decision-insights?dataset=  statistics, insight tiles and high-risk recommendations from a decision sheet
    GET  /api/me                who is signed in, their role and what that role may open
    GET  /api/me/insights       the signed-in person's own overview against their department and job-title peers
    GET  /api/builder/environments  the environment picker for the Power Automate agent (id, name, type only)
    GET  /api/auth/audit        admin: how roles are assigned, who is signed in and recent sign-ins
    GET  /api/roster            admin: who holds each role; /api/roster/search?q= finds company users; POST /api/roster/add and /remove {role, upn} (admins can be added, never removed here); GET /api/roster/blocked and POST /api/roster/unblock {ip} list and clear addresses blocked after refused sign-ins; all audited
    GET  /api/groups/search?q=  admin: groups whose name or address starts with q; /api/groups/detail?id= one group's size, outside-sender setting, authorised senders and members (audited); POST /api/groups/insights {ids} rule findings and an AI review of up to ten groups (audited)
    GET  /api/privacy           any signed-in person: the privacy and security statement, generated from the running settings
    GET  /api/foundry/overview|models|landscape  admin: the AI agents with their usage and learning meters, the model catalogue, and the AI landscape with its cost estimate; GET /api/foundry/agents/<id> (and /preview?q=) one agent's settings, knowledge and learning
    POST /api/foundry/agents/<id>  admin: save settings; /knowledge uploads a file (raw body), /knowledge/<file>/delete, /test {prompt}, /forget {id}; all audited
    POST /api/foundry/use {agent} and /feedback {id, useful}: any role that may use the agent counts an open, or rates its own answer

With "sso" switched on in the config, everything except /healthz and /auth/* needs a signed-in session (Microsoft Entra), and every /api call is
checked against the person's role (see ppm_auth.authorize): user, contracts or admin. /auth/login, /auth/callback, /auth/logout and /auth/signed-out run the sign-in.
    /api/flowrepair/{status,flows,check,session,assess,apply,restore,backups}  fix a failing flow from the AI Builder: only for a signed-in owner or co-owner of that flow (see ppm_flowrepair)
    /api/browser/{status,state,frame,start,input,ai/next,ai/decide,stop}  a private browser window in which the person edits or builds a flow as themselves, optionally with the AI working it (see ppm_browser)
    /edge/{pair,hello,poll,result,disconnect}  the Edge browser extension that works a tab of the person's own Edge for the flow editor AI; off unless browserAssist.remote
    /api/maker/{status,whoami,solutions,flows,connections,flow,create,state,update}  cloud flows built and changed as the signed-in person through the Dataverse Web API; off unless makerApi.enabled (see ppm_maker)
"""
import argparse
import base64
import gzip
import html
import ipaddress
import json
import logging
import os
import posixpath
import re
import socket
import ssl
import sys
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DATA_DIR = os.environ.get("PPM_DATA_DIR") or os.path.join(ROOT, "data")  # a mounted volume on a container host
sys.path.insert(0, HERE)

from ppm_hub import MODULES, Hub  # noqa: E402
from ppm_http import SCOPES, ApiError  # noqa: E402
import ppm_auth  # noqa: E402
import ppm_rdpsync  # noqa: E402
import ppm_docs  # noqa: E402
import ppm_flowrepair  # noqa: E402
import ppm_foundry  # noqa: E402
import ppm_setup  # noqa: E402
import ppm_browser  # noqa: E402
import ppm_contractmgmt  # noqa: E402
import ppm_capacity  # noqa: E402
import ppm_learn  # noqa: E402
import ppm_edge  # noqa: E402
import ppm_vscode  # noqa: E402
import ppm_maker  # noqa: E402
import ppm_policy  # noqa: E402
import ppm_renewal  # noqa: E402
import ppm_ingest  # noqa: E402
import ppm_sspi  # noqa: E402
import ppm_schedule  # noqa: E402
import ppm_pbisources  # noqa: E402

log = logging.getLogger("ppm")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".svg": "image/svg+xml", ".json": "application/json", ".png": "image/png", ".ico": "image/x-icon"}
HEADERS = {
    "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin", "Cache-Control": "no-store",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                               "connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
}
DATA_MODULES = {m[0] for m in MODULES}
COMPRESSIBLE = {"text/html", "text/javascript", "text/css", "application/json", "image/svg+xml"}


class Server(ThreadingHTTPServer):
    allow_reuse_address = False
    # The default queue of 5 overflows when a browser opens many connections at once while a sync keeps the accept loop busy:
    # the extra connections are dropped and the browser reports ERR_CONNECTION_TIMED_OUT.
    request_queue_size = 128
    tls = None  # an ssl.SSLContext when the config has a "tls" section

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def get_request(self):
        sock, addr = super().get_request()
        if self.tls:  # the handshake runs in the request's own thread (Handler.setup), so a slow client never stalls the accept loop
            sock = self.tls.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
        return sock, addr

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ssl.SSLError, ConnectionError, TimeoutError)):  # a dropped connection or a browser that distrusts the certificate is not a server fault
            log.debug("connection from %s ended: %s", client_address[0], sys.exc_info()[1])
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    server_version = "PPManager"
    sys_version = ""
    protocol_version = "HTTP/1.1"  # keep-alive: a page's ~50 files share a few connections instead of opening one each
    timeout = 30  # an idle kept-alive connection frees its thread
    hub = None
    root = ROOT
    networks = []
    sso = None  # ppm_auth.Sso when sign-in is switched on
    sso_error = None  # set when sign-in is switched on but cannot work: the server then answers nothing but an error
    fixed_user = None  # demo previews only (--as-role): a fixed person with a role, no sign-in
    user = None  # the person making the current request
    _hs = None  # a Windows sign-in in progress on this connection (NTLM is tied to the connection)

    def setup(self):
        if isinstance(self.request, ssl.SSLSocket):
            self.request.settimeout(10)
            self.request.do_handshake()
        super().setup()

    def finish(self):
        if self._hs:
            self._hs.close()
        super().finish()

    def log_message(self, fmt, *args):
        log.info("%s %s", self.client_address[0], fmt % args)

    def _send(self, status, body, ctype, head=False, extra=None):
        headers = {**HEADERS, **(extra or {})}
        if len(body) > 1400 and ctype.split(";")[0] in COMPRESSIBLE:
            headers["Vary"] = "Accept-Encoding"
            if "gzip" in (self.headers.get("Accept-Encoding") or "").lower():
                body = gzip.compress(body, 3 if len(body) > 1_000_000 else 6, mtime=0)
                headers["Content-Encoding"] = "gzip"
        if self.close_connection:
            headers["Connection"] = "close"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in headers.items():
            for item in (v if isinstance(v, list) else [v]):  # a list sends the header once per value, e.g. several Set-Cookie
                self.send_header(k, item)
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _json(self, status, obj, head=False):
        self._send(status, json.dumps(obj, separators=(",", ":")).encode(), "application/json", head)

    def _redirect(self, location, cookies=(), head=False):
        self._send(302, b"", "text/plain", head, {"Location": location, "Set-Cookie": list(cookies)})

    def _auth_page(self, status, title, message, links=(), cookies=()):
        e = html.escape
        buttons = "".join(f'<a class="btn{" primary" if i == 0 else ""}" href="{e(href)}">{e(text)}</a> ' for i, (text, href) in enumerate(links))
        page = ('<!doctype html><html lang="en" data-theme="light"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
                f'<title>{e(title)} - Platform Manager</title><link rel="icon" type="image/svg+xml" href="/assets/img/favicon.svg">'
                '<link rel="stylesheet" href="/assets/css/app.css"><script src="/assets/js/theme-init.js"></script></head>'
                f'<body><main class="signin"><div class="card"><h2>{e(title)}</h2><p>{e(message)}</p><div class="toolbar">{buttons}</div></div></main></body></html>')
        self._send(status, page.encode(), "text/html; charset=utf-8", False, {"Set-Cookie": list(cookies)})

    def _read_body(self, cap=ppm_ingest.MAX_BYTES):
        """Read a raw upload body, refusing anything oversized before buffering it."""
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            raise ApiError(400, "No file was sent.")
        if n > cap:
            raise ApiError(413, f"That file is larger than {cap // (1024 * 1024)} MB.")
        buf = bytearray()
        while len(buf) < n:
            chunk = self.rfile.read(min(65536, n - len(buf)))
            if not chunk:
                break
            buf += chunk
        return bytes(buf)

    def _allowed(self):
        try:
            ip = ipaddress.ip_address(self.client_address[0].split("%")[0])
        except ValueError:
            return False
        return any(ip in n for n in self.networks)

    def _static(self, path, head):
        rel = posixpath.normpath(unquote(path)).lstrip("/")
        if rel in ("", "."):
            rel = "index.html"
        if rel != "index.html" and not rel.startswith("assets/"):
            return self._json(404, {"error": "not found"}, head)
        full = os.path.realpath(os.path.join(self.root, rel))
        allowed_root = os.path.realpath(self.root)
        ext = os.path.splitext(full)[1].lower()
        if not full.startswith(allowed_root + os.sep) or ext not in TYPES or not os.path.isfile(full):
            return self._json(404, {"error": "not found"}, head)
        with open(full, "rb") as f:
            body = f.read()
        st = os.stat(full)
        etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
        extra = {"Cache-Control": "no-cache", "ETag": etag}  # always revalidated, so a deploy shows at once, but unchanged files cost a 304
        if self.headers.get("If-None-Match") == etag:
            return self._send(304, b"", TYPES[ext], True, extra)
        self._send(200, body, TYPES[ext], head, extra)

    def _refuse(self, method, parts, q=None, body=None):
        """True, after answering 403, when the signed-in person's role does not allow this call."""
        deny = ppm_auth.authorize(self.user, method, parts, q, body)
        if not deny:
            return False
        log.info("%s (%s) refused %s /%s", self.user.get("upn") or "-", self.user.get("role"), method, "/".join(parts))
        self._json(deny[0], {"error": deny[1]})
        return True

    def _api(self, method):
        hub, parts = self.hub, [p for p in urlsplit(self.path).path.split("/") if p]
        user = self.user
        who = user.get("upn") or None  # the AI throttle is per person
        try:
            if parts[:2] == ["api", "flowrepair"]:  # the signed-in person's own flows only: ppm_flowrepair decides, on every call
                if hasattr(self, "_refuse") and self._refuse(method, parts, parse_qs(urlsplit(self.path).query)):
                    return
                return ppm_flowrepair.handle(self, hub, method, parts, getattr(self, "user", None))
            if parts[:2] == ["api", "browser"]:  # a browser window for the signed-in person's own Power Automate session: ppm_browser decides, on every call
                if self._refuse(method, parts, parse_qs(urlsplit(self.path).query)):
                    return
                return ppm_browser.handle(self, hub, method, parts, getattr(self, "user", None))
            if parts[:2] == ["api", "maker"]:  # flows built and changed as the signed-in person through Dataverse: ppm_maker decides, on every call
                if self._refuse(method, parts, parse_qs(urlsplit(self.path).query)):
                    return
                return ppm_maker.handle(self, hub, method, parts, getattr(self, "user", None))
            if parts[:2] == ["api", "contractmgmt"]:  # vendors, contracts and their documents: ppm_contractmgmt, for the contracts role and above
                if self._refuse(method, parts, parse_qs(urlsplit(self.path).query)):
                    return
                return ppm_contractmgmt.handle(self, hub, method, parts, getattr(self, "user", None))
            if parts[:2] == ["api", "capacity"]:  # the resource capacity planner: ppm_capacity checks the person's access to the group on every call
                if self._refuse(method, parts, parse_qs(urlsplit(self.path).query)):
                    return
                return ppm_capacity.handle(self, hub, method, parts, getattr(self, "user", None))
            if parts[:2] == ["api", "roster"]:
                return self._roster(method, parts)
            if parts == ["api", "export", "audit"]:  # the snapshot is built in the administrator's browser; the server only records that it happened
                if self._refuse(method, parts):
                    return
                if method != "POST":
                    return self._json(404, {"error": "not found"})
                if self.headers.get("X-PPM") != "1":
                    return self._json(403, {"error": "missing X-PPM header"})
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if 0 < n <= 4096 else {}
                section = re.sub(r"[^\w &.-]", "", str(body.get("section") or ""))[:60]
                pages = [re.sub(r"[^\w-]", "", str(p))[:40] for p in (body.get("pages") if isinstance(body.get("pages"), list) else [])[:30]]
                if self.sso:
                    self.sso.audit("html-export", user.get("upn", ""), user.get("role", ""), self.client_address[0], f"exported a static HTML snapshot of {section} ({len(pages)} page(s): {', '.join(pages)})", target=section)
                return self._json(200, {"ok": True})
            if parts[:2] == ["api", "triage"]:  # an administrator types an issue; the answer is read-only evidence from the tenant, and every finished triage is saved for later
                if self._refuse(method, parts):
                    return
                st, audit = hub.triage_store, (lambda ev, detail, target="": self.sso.audit(ev, user.get("upn", ""), user.get("role", ""), self.client_address[0], detail, target=target) if self.sso else None)
                if method == "GET":
                    if parts == ["api", "triage", "history"]:
                        return self._json(200, {"records": st.list(), "library": st.library()})
                    if len(parts) == 4 and parts[3] == "investigation":
                        return self._json(200, hub.investigation(parts[2]))
                    if len(parts) == 3:
                        rec = st.get(parts[2])
                        return self._json(200, dict(rec, similar=st.similar(rec["result"], exclude=rec["id"])))
                    return self._json(404, {"error": "not found"})
                if method != "POST":
                    return self._json(404, {"error": "not found"})
                if self.headers.get("X-PPM") != "1":
                    return self._json(403, {"error": "missing X-PPM header"})
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if 0 < n <= 16384 else {}
                if parts == ["api", "triage", "run"]:
                    out = hub.triage(body.get("text"), body.get("userId"), who, body.get("saveId"))
                    if out.get("state") == "done":
                        p = out["person"]
                        audit("triage-run", f"read the sign-in and account data of {p['upn']}" if p else "read the platform inventory and service health for a reported issue", p.get("id", "") if p else "")
                    return self._json(200, out)
                if len(parts) == 4 and parts[3] == "investigate":
                    audit("triage-investigate", "started an AI investigation of a saved triage (names and addresses removed; read only)", parts[2])
                    return self._json(200, hub.investigate(parts[2], who))
                if len(parts) == 4 and parts[3] == "update":
                    r = st.update(parts[2], body)
                    audit("triage-updated", f"notes or status of a saved triage about {r['person'].get('upn', '')}", r["id"])
                    return self._json(200, {k: v for k, v in r.items() if k != "result"})
                if len(parts) == 4 and parts[3] == "delete":
                    gone = st.get(parts[2])
                    audit("triage-deleted", f"removed a saved triage about {gone['person'].get('upn', '')}", parts[2])
                    return self._json(200, st.delete(parts[2]))
                return self._json(404, {"error": "not found"})
            if method == "GET" and self._refuse("GET", parts, parse_qs(urlsplit(self.path).query)):
                return
            if method == "GET" and parts == ["api", "me"]:
                return self._json(200, {**ppm_auth.public_user(user), "sso": bool(self.sso), "mode": "demo" if hub.demo else "live", "dataAsOf": hub.data_as_of(),
                                        "manualSync": hub.manual_sync_allowed(), "how": user.get("how", "")})
            if method == "GET" and parts == ["api", "privacy"]:
                you = {**ppm_auth.public_user(user), "how": user.get("how", "")}
                mine = [{"time": e["time"], "event": e["event"], "ip": e["ip"]} for e in (self.sso.recent(500) if self.sso else []) if e.get("upn") == user.get("upn") and e.get("event") in ("signin", "signout")][:10]
                return self._json(200, {**ppm_policy.build(hub, self.sso, self.networks, bool(getattr(self.server, "tls", None))), "you": {**you, "signIns": mine}})
            if method == "GET" and parts == ["api", "me", "insights"]:
                if not user.get("upn"):
                    return self._json(404, {"error": "Sign-in is not switched on, so there is no personal profile."})
                return self._json(200, hub.my_insights(user["upn"]))
            if method == "GET" and parts == ["api", "builder", "environments"]:
                return self._json(200, hub.builder_environments())
            if method == "GET" and parts == ["api", "auth", "audit"]:
                if not self.sso:
                    return self._json(200, {"enabled": False})
                d, names = self.sso.describe(), hub.directory_names()
                d["recent"] = [{**r, "name": r.get("name") or names.get(str(r.get("upn") or "").lower(), "")} for r in d["recent"]]  # older records carry no name: the directory supplies it
                return self._json(200, d)
            if method == "GET" and parts == ["api", "status"]:
                return self._json(200, hub.describe())
            if method == "GET" and len(parts) == 3 and parts[:2] == ["api", "data"]:
                if parts[2] not in DATA_MODULES or parts[2] not in hub.data:
                    return self._json(404, {"error": "no data yet", "status": hub.status.get(parts[2])})
                return self._json(200, hub.data[parts[2]])
            if method == "GET" and parts == ["api", "access"]:
                snap = hub.access.snapshot()
                if self.sso:  # who signed in from each address, so a machine row names its person
                    by_ip = self.sso.people_by_ip()
                    snap = {**snap, "clients": [{**c, "people": by_ip.get(c.get("ip"), [])} for c in snap.get("clients", [])]}
                return self._json(200, snap)
            if method == "GET" and parts == ["api", "insights"]:
                return self._json(200, hub.insights())
            if method == "GET" and parts == ["api", "history"]:
                return self._json(200, hub.history())
            if method == "GET" and parts == ["api", "analytics"]:
                a = hub.analytics()
                return self._json(200, a) if a else self._json(404, {"error": "no platform data yet"})
            if method == "GET" and parts == ["api", "ai", "status"]:
                return self._json(200, hub.ai_status())
            if method == "GET" and parts == ["api", "dlp"]:
                d = hub.dlp()
                return self._json(200, d) if d else self._json(404, {"error": "no DLP data yet"})
            if method == "GET" and parts == ["api", "directory"]:
                q = parse_qs(urlsplit(self.path).query).get("q", [""])[0]
                return self._json(200, hub.directory_search(q))
            if method == "GET" and parts == ["api", "groups", "search"]:
                return self._json(200, hub.group_search((parse_qs(urlsplit(self.path).query).get("q") or [""])[0]))
            if method == "GET" and parts == ["api", "groups", "detail"]:
                d = hub.group_detail((parse_qs(urlsplit(self.path).query).get("id") or [""])[0], (parse_qs(urlsplit(self.path).query).get("nested") or [""])[0] == "1")
                if self.sso:  # an administrator reading who is in a group is itself recorded
                    self.sso.audit("group-viewed", user.get("upn", ""), user.get("role", ""), self.client_address[0], f"{d['name']} ({d['id']}): {d['members']['direct']} members listed", target=d["id"])
                return self._json(200, d)
            if method == "GET" and parts == ["api", "remediation", "summary"]:
                return self._json(200, hub.remediation_summary())
            if method == "GET" and parts == ["api", "auth", "state"]:
                return self._json(200, hub.auth.device_state() if hub.auth else {"state": "none"})
            if method == "GET" and parts == ["api", "uploads"]:
                return self._json(200, {"datasets": hub.datasets()})
            if method == "GET" and len(parts) == 3 and parts[:2] == ["api", "uploads"]:
                p = parse_qs(urlsplit(self.path).query)
                return self._json(200, hub.dataset(parts[2], (p.get("sheet") or [None])[0],
                                                   (p.get("offset") or ["0"])[0], (p.get("limit") or ["100"])[0]))
            if method == "GET" and parts == ["api", "search"]:
                p = parse_qs(urlsplit(self.path).query)
                return self._json(200, hub.search_uploads((p.get("q") or [""])[0], (p.get("limit") or ["100"])[0]))
            if method == "GET" and parts[:2] == ["api", "analyzer"] and len(parts) <= 4:
                p = parse_qs(urlsplit(self.path).query)
                one = lambda k: (p.get(k) or [""])[0]  # noqa: E731
                if len(parts) == 2:
                    return self._json(200, {"files": hub.analyzer_list()})
                if len(parts) == 3:
                    return self._json(200, hub.analyzer_view(parts[2], one("sheet") or None, one("join")))
                if parts[3] == "rows":
                    return self._json(200, hub.analyzer_rows(parts[2], one("sheet") or None, one("offset") or 0, one("limit") or 100, one("q"), one("join")))
                if parts[3] == "column":
                    return self._json(200, hub.analyzer_column(parts[2], one("sheet") or None, one("col"), one("join")))
            if method == "GET" and parts == ["api", "latest"]:
                return self._json(200, hub.latest((parse_qs(urlsplit(self.path).query).get("product") or [""])[0]))
            if method == "GET" and parts[:2] == ["api", "setup"]:
                sq = parse_qs(urlsplit(self.path).query)
                one = lambda k: (sq.get(k) or [""])[0]  # noqa: E731
                if parts == ["api", "setup", "guide"]:
                    return self._json(200, ppm_setup.guide(hub))
                if parts == ["api", "setup", "requests"]:
                    p = {"sources": [x for x in one("sources").split(",") if x], "appName": one("appName"), "clientId": one("clientId"), "tenantId": one("tenantId"), "contact": one("contact"), "publicUrl": one("publicUrl")}
                    return self._json(200, {"text": ppm_setup.request_pack(p), "ticket": ppm_setup.ticket_fields(p), "sso": ppm_setup.sso_request(p)})
            if method == "GET" and parts[:2] == ["api", "foundry"]:
                fq = parse_qs(urlsplit(self.path).query)
                if parts == ["api", "foundry", "overview"]:
                    return self._json(200, hub.foundry.overview())
                if parts == ["api", "foundry", "models"]:
                    return self._json(200, {"models": hub.foundry.models(), "ai": hub.ai_status(), "azure": bool(hub.foundry.azure())})
                if parts == ["api", "foundry", "landscape"]:
                    return self._json(200, hub.foundry.landscape())
                if parts == ["api", "foundry", "learn"]:
                    return self._json(200, ppm_learn.library_for(hub).status())
                if len(parts) == 4 and parts[2] == "agents":
                    return self._json(200, hub.foundry.detail(parts[3]))
                if len(parts) == 5 and parts[2] == "agents" and parts[4] == "preview":
                    return self._json(200, hub.foundry.preview(parts[3], (fq.get("q") or [""])[0]))
            if method == "GET" and parts == ["api", "fabric"]:
                return self._json(200, hub.fabric_overview())
            if method == "GET" and parts == ["api", "fabric", "sources"]:
                return self._json(200, hub.pbi_sources())
            if method == "GET" and parts == ["api", "fabric", "gateways"]:
                return self._json(200, hub.pbi_gateways())
            if method == "GET" and parts == ["api", "tableau", "inventory"]:
                return self._json(200, hub.tableau_inventory())
            if method == "GET" and parts == ["api", "azure", "fabric"]:
                return self._json(200, hub.fabric_capacities())
            if method == "GET" and len(parts) == 4 and parts[:3] == ["api", "azure", "subscription"]:
                return self._json(200, hub.azure_subscription(parts[3]))
            if method == "GET" and parts == ["api", "govern", "labels"]:
                return self._json(200, hub.govern_labels())
            if method == "GET" and parts == ["api", "govern", "tags"]:
                return self._json(200, hub.govern_tags())
            if method == "GET" and parts == ["api", "fabric", "topology"]:
                t = ppm_docs.topology(hub.data_dir)
                return self._json(200, t) if t else self._json(404, {"error": "no topology yet: run the topology generator"})
            if method == "GET" and parts[:2] == ["api", "docs"] and len(parts) <= 4:
                if len(parts) == 2:
                    return self._json(200, {"docs": ppm_docs.listing(hub.data_dir)})
                if len(parts) == 3:
                    doc = ppm_docs.manifest(hub.data_dir, parts[2])
                    return self._json(200, doc) if doc else self._json(404, {"error": "no such document"})
                got = ppm_docs.read(hub.data_dir, parts[2], unquote(parts[3]))
                return self._send(200, got[0], got[1], False, got[2]) if got else self._json(404, {"error": "no such file"})
            if method == "GET" and parts == ["api", "people"]:
                return self._json(200, hub.people_search((parse_qs(urlsplit(self.path).query).get("q") or [""])[0]))
            if method == "GET" and parts == ["api", "tenant", "profile"]:
                return self._json(200, hub.tenant_profile())
            if method == "GET" and parts == ["api", "workspace", "suggest"]:
                return self._json(200, hub.workspace_suggest())
            if method == "GET" and parts == ["api", "people", "profile"]:
                q = parse_qs(urlsplit(self.path).query)
                upn = (q.get("upn") or [""])[0]
                part = (q.get("part") or [""])[0]
                if part:  # one slow part (workstations, groups) of a profile already shown
                    out = hub.person_part(upn, part)
                    mail = out.pop("_mail", "")
                    if self.sso and isinstance(out.get("devices"), dict):
                        out["devices"] = {**out["devices"], "signedInFrom": self.sso.workstations_for(upn, mail)}
                    red = ppm_auth.redact_profile({"upn": upn, **out}, user["role"], user.get("upn"))
                    return self._json(200, {k: red[k] for k in out if k in red})
                p = hub.person_profile(upn, deep=(q.get("fast") or [""])[0] != "1")
                if self.sso and isinstance(p.get("devices"), dict):  # the PCs this person has opened Platform Manager from, from the sign-in log
                    p["devices"] = {**p["devices"], "signedInFrom": self.sso.workstations_for(p.get("upn"), p.get("mail"))}
                return self._json(200, ppm_auth.redact_profile(p, user["role"], user.get("upn")))
            if method == "GET" and parts == ["api", "people", "usage"]:
                return self._json(200, hub.people_usage((parse_qs(urlsplit(self.path).query).get("product") or [""])[0]))
            if method == "GET" and parts == ["api", "people", "product"]:
                p = parse_qs(urlsplit(self.path).query)
                return self._json(200, hub.person_product((p.get("product") or [""])[0], (p.get("upn") or [""])[0]))
            if method == "GET" and parts == ["api", "e7", "evidence"]:
                return self._json(200, hub.e7_evidence())
            if method == "GET" and parts == ["api", "people", "products"]:
                return self._json(200, hub.person_products((parse_qs(urlsplit(self.path).query).get("upn") or [""])[0]))
            if method == "GET" and parts == ["api", "person"]:
                p = parse_qs(urlsplit(self.path).query)
                return self._json(200, hub.person((p.get("q") or [""])[0]))
            if method == "GET" and parts == ["api", "decisions"]:
                p = parse_qs(urlsplit(self.path).query)
                ds = (p.get("dataset") or [""])[0]
                if not ds:
                    return self._json(400, {"error": "Choose an uploaded export first."})
                return self._json(200, hub.check_decisions(ds, (p.get("sheet") or [None])[0],
                                                           int((p.get("limit") or ["0"])[0] or 0) or None,
                                                           (p.get("insight") or [None])[0], (p.get("days") or ["365"])[0]))
            if method == "GET" and parts == ["api", "decision-insights"]:
                p = parse_qs(urlsplit(self.path).query)
                ds = (p.get("dataset") or [""])[0]
                if not ds:
                    return self._json(400, {"error": "Choose an uploaded export first."})
                return self._json(200, hub.decision_insights(ds, (p.get("sheet") or [None])[0], (p.get("days") or ["365"])[0]))
            if method == "POST":
                if self.headers.get("X-PPM") != "1":
                    return self._json(403, {"error": "missing X-PPM header"})
                if parts == ["api", "uploads"] or (len(parts) == 4 and parts[:2] == ["api", "uploads"] and parts[3] == "delete"):
                    if self._refuse("POST", parts):  # decided before the file is read
                        return
                if parts == ["api", "uploads"]:
                    name = unquote(self.headers.get("X-PPM-Filename") or "upload.xlsx")
                    return self._json(201, hub.ingest_upload(name, self._read_body()))
                if parts == ["api", "analyzer"]:
                    if self._refuse("POST", parts):
                        return
                    name = unquote(self.headers.get("X-PPM-Filename") or "export.xlsx")
                    out = hub.analyzer_upload(name, self._read_body())
                    if self.sso:
                        self.sso.audit("analyzer-uploaded", user.get("upn", ""), user.get("role", ""), self.client_address[0], f"{out['name']} ({out['id']})", target=out["id"])
                    return self._json(201, out)
                if parts == ["api", "tableau", "inventory"]:
                    if self._refuse("POST", parts):
                        return
                    name = unquote(self.headers.get("X-PPM-Filename") or "tableau-export.xlsx")
                    out = hub.tableau_inventory_import(name, self._read_body())
                    if self.sso:
                        self.sso.audit("tableau-export-imported", user.get("upn", ""), user.get("role", ""), self.client_address[0], f"{out['name']}: {out['rows']} rows", target=out["id"])
                    return self._json(201, out)
                if parts == ["api", "tableau", "inventory", "delete"]:
                    if self._refuse("POST", parts):
                        return
                    out = hub.tableau_inventory_delete()
                    if self.sso:
                        self.sso.audit("tableau-export-deleted", user.get("upn", ""), user.get("role", ""), self.client_address[0], "removed the imported Tableau data source export")
                    return self._json(200, out)
                if len(parts) == 4 and parts[:2] == ["api", "uploads"] and parts[3] == "delete":
                    return self._json(200, hub.delete_dataset(parts[2]))
                if len(parts) == 5 and parts[:3] == ["api", "foundry", "agents"] and parts[4] == "knowledge":
                    if self._refuse("POST", parts):  # decided before the file is read
                        return
                    name = unquote(self.headers.get("X-PPM-Filename") or "file")
                    item = hub.foundry.add_file(parts[3], name, self._read_body(ppm_foundry.MAX_FILE), user.get("upn", ""))
                    if self.sso:
                        self.sso.audit("agent-knowledge", user.get("upn", ""), user.get("role", ""), self.client_address[0], f"added {item['name']} ({item['kind']}) to {parts[3]}", target=parts[3])
                    return self._json(201, item)
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if 0 < n <= 65536 else {}
                if self._refuse("POST", parts, None, body):
                    return
                if parts == ["api", "sync"]:
                    if not hub.manual_sync_allowed():
                        return self._json(403, {"error": self._manual_off(hub)})
                    only = body.get("module")
                    if only and only not in DATA_MODULES:
                        return self._json(400, {"error": "unknown module"})
                    threading.Thread(target=self._bg_sync, args=(hub, only), daemon=True).start()
                    return self._json(202, {"started": True})
                if parts == ["api", "pull"]:
                    if not hub.manual_sync_allowed():
                        return self._json(403, {"error": self._manual_off(hub)})
                    src, queue = str(body.get("source", "")), bool(body.get("wait"))
                    hub.check_pull(src, queue)
                    threading.Thread(target=self._bg_pull, args=(hub, src, queue), daemon=True).start()
                    return self._json(202, {"started": True, "queued": queue and hub.lock.locked()})
                if parts[:2] == ["api", "analyzer"] and len(parts) == 4:
                    if parts[3] == "ask":
                        return self._json(200, hub.analyzer_ask(parts[2], body.get("sheet"), body.get("question"), body.get("join")))
                    if parts[3] == "ai":
                        out = hub.analyzer_ai(parts[2], body.get("sheet"), body.get("question"), bool(body.get("review")), who, body.get("join"))
                        if self.sso:
                            self.sso.audit("analyzer-ai", user.get("upn", ""), user.get("role", ""), self.client_address[0], f"{'reviewed' if body.get('review') else 'asked about'} {parts[2]}: {str(body.get('question', ''))[:200]}", target=parts[2])
                        return self._json(200, out)
                    if parts[3] == "delete":
                        out = hub.analyzer_delete(parts[2])
                        if self.sso:
                            self.sso.audit("analyzer-deleted", user.get("upn", ""), user.get("role", ""), self.client_address[0], f"deleted {parts[2]}", target=parts[2])
                        return self._json(200, out)
                if parts == ["api", "setup", "config"]:
                    return self._json(200, ppm_setup.build_config(body))
                if parts[:2] == ["api", "foundry"]:
                    audit = lambda event, detail, target="": self.sso and self.sso.audit(event, user.get("upn", ""), user.get("role", ""), self.client_address[0], detail, target=target)  # noqa: E731
                    if parts == ["api", "foundry", "use"]:
                        hub.foundry.opened(str(body.get("agent", "")), user.get("upn", ""))
                        return self._json(200, {"ok": True})
                    if parts == ["api", "foundry", "feedback"]:
                        return self._json(200, hub.foundry.feedback(body.get("id"), body.get("useful"), user.get("upn", "")))
                    if parts[:3] == ["api", "foundry", "learn"] and len(parts) in (4, 5):
                        lib = ppm_learn.library_for(hub)
                        if parts[3] == "refresh":
                            if hub.demo or not lib.enabled:
                                return self._json(409, {"error": "The documentation library is switched off or this is a preview."})
                            if lib.run_lock.locked():
                                return self._json(409, {"error": "The documentation library is already being updated."})
                            ppm_learn.refresh_in_background(hub, bool(body.get("force")))
                            audit("learn-refresh", "started an update of the Microsoft documentation library")
                            return self._json(202, {"started": True})
                        if parts[3] == "topic" and len(parts) == 4:
                            out = lib.add_topic(str(body.get("product", "")), body.get("query"))
                            audit("learn-topic", f"added a documentation topic for {body.get('product')}: {str(body.get('query'))[:100]}")
                            return self._json(200, out)
                        if parts[3] == "topic" and parts[4] == "remove":
                            return self._json(200, lib.remove_topic(str(body.get("product", "")), str(body.get("query", ""))))
                    if len(parts) == 4 and parts[2] == "agents":
                        out = hub.foundry.save_config(parts[3], body)
                        audit("agent-config", f"changed {parts[3]}: " + ", ".join(sorted(k for k in body if k != "instructions")) + (", instructions" if "instructions" in body else ""), parts[3])
                        return self._json(200, out)
                    if len(parts) == 5 and parts[2] == "agents":
                        if parts[4] == "test":
                            return self._json(200, hub.foundry.test(parts[3], body.get("prompt"), who))
                        if parts[4] == "forget":
                            hub.foundry.forget(parts[3], str(body.get("id", "")))
                            audit("agent-config", f"removed a learned answer from {parts[3]}", parts[3])
                            return self._json(200, {"ok": True})
                    if len(parts) == 7 and parts[2] == "agents" and parts[4] == "knowledge" and parts[6] == "delete":
                        hit = hub.foundry.remove_file(parts[3], parts[5])
                        audit("agent-knowledge", f"removed {hit['name']} from {parts[3]}", parts[3])
                        return self._json(200, {"deleted": True})
                if parts == ["api", "fabric", "plan"]:
                    return self._json(200, hub.fabric_plan(body))
                if parts == ["api", "azure", "fabric", "action"]:
                    out = hub.fabric_capacity_action(body, user.get("upn", ""))
                    if self.sso:
                        self.sso.audit("fabric-capacity", user.get("upn", ""), user.get("role", ""), self.client_address[0], f"{'paused' if out['action'] == 'suspend' else 'resumed'} the Fabric capacity {out['name']}", target=out["name"])
                    return self._json(200, out)
                if parts == ["api", "fabric", "sources", "size"]:
                    out = hub.set_source_sizes(body, user.get("upn", ""))
                    if self.sso:
                        self.sso.audit("source-size", user.get("upn", ""), user.get("role", ""), self.client_address[0], (f"imported sizes for {out['saved']} source(s)" if "rows" in body else f"set the size of one data source ({str(body.get('key') or '')[:120]})"), target=str(body.get("key") or "")[:120])
                    return self._json(200, out)
                if parts == ["api", "remediation", "script"]:
                    return self._json(200, hub.remediation_script(str(body.get("kind", "")), body.get("environmentIds") or [], str(body.get("newOwnerId") or "")))
                if parts == ["api", "ai", "insights"]:
                    return self._json(200, hub.ai_insights())
                if parts == ["api", "people", "copilot-compare"]:
                    return self._json(200, hub.copilot_compare(str(body.get("upn", "")), who))
                if parts == ["api", "people", "find"]:  # who reports to whom, who holds which licence: an administrator's question about people, so it is audited
                    out = hub.find_people(body)
                    if self.sso:
                        self.sso.audit("people-find", user.get("upn", ""), user.get("role", ""), self.client_address[0], (out.get("summary") or str(body.get("q") or "filters"))[:300])
                    return self._json(200, out)
                if parts == ["api", "groups", "insights"]:
                    out = hub.group_insights(body.get("ids"), who)
                    if self.sso:
                        self.sso.audit("group-reviewed", user.get("upn", ""), user.get("role", ""), self.client_address[0], ", ".join(g["name"] for g in out["groups"])[:300], target=",".join(g["id"] for g in out["groups"])[:400])
                    return self._json(200, out)
                if parts == ["api", "builder", "generate"]:
                    return self._json(200, hub.generate_flow(str(body.get("description", "")), str(body.get("environmentId", "")), who))
                if parts == ["api", "builder", "assist"]:
                    return self._json(200, hub.assist(str(body.get("product", "")), str(body.get("description", "")), who))
                if parts == ["api", "auth", "start"]:
                    if not hub.auth:
                        return self._json(400, {"error": "demo mode"})
                    return self._json(200, hub.auth.start_device())
        except ApiError as e:
            return self._json(e.status if 400 <= e.status < 600 else 502, {"error": str(e)})
        except (ValueError, KeyError, AttributeError, TypeError):
            return self._json(400, {"error": "bad request"})
        self._json(404, {"error": "not found"})

    def _roster(self, method, parts):
        """/api/roster: who has each role, a directory search for people to add, and add/remove. Administrators only; every change is audited by ppm_auth."""
        hub, sso, user, ip = self.hub, self.sso, self.user, self.client_address[0]
        if not sso:
            return self._json(409, {"error": "Sign-in is switched off, so roles are not used."})
        if method == "GET":
            if self._refuse("GET", parts, parse_qs(urlsplit(self.path).query)):
                return
            q = parse_qs(urlsplit(self.path).query)
            if parts == ["api", "roster"]:
                names = hub.directory_names()
                return self._json(200, sso.roster_view(lambda u: names.get(u, "")))
            if parts == ["api", "roster", "blocked"]:
                return self._json(200, {"blocked": sso.blocked_list(), "limit": ppm_auth.FAIL_LIMIT, "minutes": ppm_auth.FAIL_WINDOW // 60})
            if parts == ["api", "roster", "search"]:
                return self._json(200, [{**p, "has": sso.holds(p["upn"], p["mail"])} for p in hub.roster_search((q.get("q") or [""])[0])])
        if method == "POST":
            if self.headers.get("X-PPM") != "1":
                return self._json(403, {"error": "missing X-PPM header"})
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n)) if 0 < n <= 8192 else {}
            what = "/".join(parts[2:])
            sso.require_admin(user, ip, f"{what} {body.get('upn', '')} {body.get('role', '')}")  # a refusal is written to the audit trail before anything is looked up
            if parts == ["api", "roster", "add"]:
                done = sso.add_member(user, str(body.get("role", "")), hub.roster_person(body.get("upn")), ip)
                done["access"] = ppm_rdpsync.request_sync()  # puts them in this PC's Remote Desktop Users group so Windows lets them sign in
                return self._json(200, done)
            if parts == ["api", "roster", "unblock"]:
                return self._json(200, sso.unblock(user, str(body.get("ip", "")), ip))
            if parts == ["api", "roster", "remove"]:
                return self._json(200, sso.remove_member(user, str(body.get("role", "")), str(body.get("upn", "")), ip))
        return self._json(404, {"error": "not found"})

    @staticmethod
    def _manual_off(hub):
        s = hub.schedule or {}
        return f"Manual sync is turned off. Everything is read by the daily sync at {s.get('time', '01:00')} ({s.get('timezone', 'America/New_York')}), including the deep reads of Copilot and SharePoint."

    @staticmethod
    def _bg_pull(hub, source, wait=False):
        try:
            hub.pull(source, wait)
        except ApiError as e:
            log.warning("pull %s: %s", source, e)

    @staticmethod
    def _bg_sync(hub, only):
        try:
            hub.sync(only)
        except ApiError as e:
            log.warning("sync: %s", e)

    def _auth(self, method, path):
        """/auth/login, /auth/callback, /auth/logout and /auth/signed-out: the Microsoft Entra sign-in round trip."""
        sso, ip = self.sso, self.client_address[0]
        q = parse_qs(urlsplit(self.path).query)
        cookie = self.headers.get("Cookie")
        try:
            if sso.code_enabled and path in ("/auth/code", "/auth/code/start", "/auth/code/poll"):
                return self._code_route(method, path, cookie)
            if sso.s.windows and path == "/auth/login" and method in ("GET", "HEAD"):
                return self._windows_login(method == "HEAD", self._next_path(q))
            if sso.s.windows and path == "/auth/callback":
                return self._json(404, {"error": "not found"})
            if path == "/auth/login" and method in ("GET", "HEAD"):
                url, state = sso.start_login(switch=(q.get("switch") or [""])[0] == "1")
                return self._redirect(url, [sso.set_cookie(sso.login_cookie, state, ppm_auth.LOGIN_TTL)], method == "HEAD")
            if path == "/auth/callback" and method == "GET":
                sid, _user = sso.finish_login(q, sso.read_cookie(cookie, sso.login_cookie), ip)
                return self._redirect("/", [sso.set_cookie(sso.cookie, sid, sso.s.session_hours * 3600), sso.clear_cookie(sso.login_cookie)])
            if path == "/auth/logout" and method == "POST":
                if self.headers.get("X-PPM") != "1":
                    return self._json(403, {"error": "missing X-PPM header"})
                user = sso.session_user(cookie)
                if user:
                    sso.end_session(user["sid"])
                    sso.audit("signout", user["upn"], user["role"], ip)
                return self._send(200, b'{"ok":true}', "application/json", False, {"Set-Cookie": [sso.clear_cookie(sso.cookie)]})
            if path == "/auth/signed-out" and method == "GET":
                return self._auth_page(200, "Signed out", "You have signed out of Platform Manager. Close this window, or sign in again.",
                                       [("Sign in again", "/auth/login?switch=1")], [sso.clear_cookie(sso.cookie)])
        except ppm_auth.AuthError as e:
            return self._auth_page(e.status, "Sign-in problem", str(e), [("Sign in again", "/auth/login?switch=1")], [sso.clear_cookie(sso.login_cookie)])
        self._json(404, {"error": "not found"})

    @staticmethod
    def _next_path(q):
        """Where to send a person after signing in: a path on this server (the page they asked for), else the home page."""
        n = (q.get("next") or [""])[0]
        if n.startswith("/") and not n.startswith(("//", "/auth/")) and "\\" not in n and not any(ord(c) < 32 for c in n):
            return n[:2000]
        return "/"

    def _code_hint(self):
        """A sentence pointing a refused person at the Microsoft code sign-in, with this server's own address."""
        if not (self.sso and self.sso.code_enabled):
            return ""
        host = re.sub(r"[^A-Za-z0-9.:\-\[\]]", "", self.headers.get("Host") or "")[:80]
        return f" If Windows keeps refusing you, sign in with Microsoft instead: http://{host}/auth/code" if host else " If Windows keeps refusing you, sign in with Microsoft instead at /auth/code on this address."

    def _code_route(self, method, path, cookie):
        """/auth/code (the page), /auth/code/start and /auth/code/poll: sign in with a code at Microsoft. The device code never leaves the server."""
        sso, ip = self.sso, self.client_address[0]
        if path == "/auth/code" and method in ("GET", "HEAD"):
            page = ('<!doctype html><html lang="en" data-theme="light"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
                    '<title>Sign in with Microsoft - Platform Manager</title><link rel="icon" type="image/svg+xml" href="/assets/img/favicon.svg"><link rel="stylesheet" href="/assets/css/app.css">'
                    '<script src="/assets/js/theme-init.js"></script></head><body><main class="signin"><div class="card"><h2>Sign in with Microsoft</h2>'
                    '<p>Use this when Windows will not sign you in. You get a short code, type it at Microsoft, and sign in with your company account (with the extra check Microsoft asks for).</p>'
                    '<p class="muted">Only type a code you see on this page. Never type one that somebody sent you.</p><div id="out"></div>'
                    '<div class="toolbar"><button class="btn primary" id="go" type="button">Get a sign-in code</button></div></div></main>'
                    '<script type="module" src="/assets/js/devicelogin.js"></script></body></html>')
            return self._send(200, page.encode(), "text/html; charset=utf-8", method == "HEAD")
        if method != "POST":
            return self._json(405, {"error": "method not allowed"})
        if self.headers.get("X-PPM") != "1":
            return self._json(403, {"error": "missing X-PPM header"})
        try:
            if path == "/auth/code/start":
                ticket, info = sso.start_code(ip)
                return self._send(200, json.dumps(info).encode(), "application/json", False, {"Set-Cookie": [sso.set_cookie(sso.code_cookie, ticket, 900)]})
            done = sso.poll_code(sso.read_cookie(cookie, sso.code_cookie), ip)
            if done is None:
                return self._json(200, {"state": "pending"})
            return self._send(200, b'{"state":"done"}', "application/json", False, {"Set-Cookie": [sso.set_cookie(sso.cookie, done[0], sso.s.session_hours * 3600), sso.clear_cookie(sso.code_cookie)]})
        except ppm_auth.AuthError as e:
            return self._json(e.status, {"error": str(e)})

    def _windows_login(self, head, nxt="/"):
        """The NTLM round trips of a Windows sign-in: the browser's token, Windows' challenge, the browser's answer. All on this one connection."""
        sso, ip = self.sso, self.client_address[0]
        if sso.throttled(ip):
            return self._send(429, b"Too many refused sign-ins came from this address. Wait 15 minutes, then try again.", "text/plain; charset=utf-8", head, {"Retry-After": "900"})
        scheme, _, token = (self.headers.get("Authorization") or "").partition(" ")
        raw = b""
        if scheme.upper() in ("NTLM", "NEGOTIATE") and token.strip():
            try:
                raw = base64.b64decode(token.strip(), validate=True)
            except ValueError:
                raise ppm_auth.AuthError(400, "The browser's Windows sign-in was not understood.") from None
        challenge = lambda extra="": self._send(401, ("Platform Manager needs your Windows sign-in. Reload the page and, if asked, type your user ID with the domain (for example CORP\\user) and your password." + self._code_hint()).encode(),  # noqa: E731
                                                "text/plain; charset=utf-8", head, {"WWW-Authenticate": ("NTLM " + extra).strip()})
        if not raw or (not ppm_sspi.is_type1(raw) and self._hs is None):
            return challenge()
        if ppm_sspi.is_type1(raw):
            if self._hs:
                self._hs.close()
            self._hs = ppm_sspi.Handshake(sso.credentials)
        try:
            reply, done = self._hs.step(raw)
            sam = self._hs.identity() if done else ""
        except ppm_sspi.SspiError as e:
            log.warning("Windows sign-in refused: %s", e)
            self._hs.close()
            self._hs = None
            self._refused = getattr(self, "_refused", 0) + 1
            t3 = ppm_sspi.describe_type3(raw)
            sent = (f"domain '{t3.get('domain')}' user '{t3.get('user')}' from PC '{t3.get('workstation')}', password proof {t3.get('nt')} bytes"
                    f"{' (none: the browser had no password to send)' if t3 and not t3['nt'] else ' (NTLMv2)' if t3.get('v2') else ''}{', anonymous' if t3.get('anonymous') else ''}") if t3 else "no name sent"
            typed = ppm_sspi.typed_name(raw)
            who = sso.describe_typed(typed)
            sso.note_failure(ip, f"{typed} ({who['name']})" if who else typed, (t3 or {}).get("workstation", ""))
            sso.audit("denied", who.get("upn", ""), "", ip, f"Windows refused the sign-in ({e}); typed '{typed}'{' = ' + who['name'] if who else ' (not found in the directory: a typing mistake or not a domain account)'}; {sent}; attempt {self._refused} on this connection; "
                      f"address used '{self.headers.get('Host', '')}'; browser '{(self.headers.get('User-Agent') or '')[:90]}'", pc=str((t3 or {}).get("workstation", ""))[:40],
                      name=who.get("name", ""), account=typed[:64], listed=who.get("role", ""))
            # A 401 lets the browser ask for the password again; if the person cancels, this text is what they see.
            return self._send(401, ("Windows did not accept that sign-in. In the box, type your user ID with the domain, for example CORP\\user, and your password. "
                                    "Do not use your email address or a cloud-only admin account (name@contoso.onmicrosoft.com)." + self._code_hint()).encode(),
                              "text/plain; charset=utf-8", head, {"WWW-Authenticate": "NTLM"})
        if not done:
            return challenge(ppm_sspi.b64(reply))
        self._hs.close()
        self._hs = None
        sid, _user = sso.finish_windows(sam, ip, (ppm_sspi.describe_type3(raw) or {}).get("workstation", ""))
        self._redirect(nxt, [sso.set_cookie(sso.cookie, sid, sso.s.session_hours * 3600)], head)

    def _home_feed(self, path):
        """The two topology maps on the home page, for anyone who can reach the server: the diagram and its scan figures (not the runs or the other documents, which stay admin-only), and the AI landscape."""
        try:
            if path == "/api/home/topology":
                t = ppm_docs.topology(self.hub.data_dir)
                return self._json(200, {k: t.get(k) for k in ("svg", "figures", "scannedAt", "generatedAt")}) if t else self._json(404, {"error": "no topology yet"})
            return self._json(200, self.hub.foundry.landscape())
        except ApiError as e:
            return self._json(e.status, {"error": str(e)})

    def _dispatch(self, method):
        if not self._allowed():
            return self._json(403, {"error": "client address not allowed (allowedCidrs)"})
        path = urlsplit(self.path).path
        if path == "/healthz":
            return self._send(200, b"ok", "text/plain", method == "HEAD")
        if self.sso_error:
            return self._json(503, {"error": "Sign-in is switched on but is not set up correctly. The administrator can see why in the server log."})
        if path.startswith("/edge/") and self.hub is not None:  # the Edge browser extension: a bearer token bound to one person (see ppm_edge)
            return ppm_edge.handle(self, self.hub, method, path)
        if path.startswith("/bridge/") and self.hub is not None:  # the VS Code extension on this PC that investigates Triage questions: bearer token, loopback only (see ppm_vscode)
            return ppm_vscode.handle(self, self.hub, method, path)
        if method == "GET" and path in ppm_auth.PUBLIC_API and self.hub is not None:  # the home page is the explanation page everyone starts on, signed in or not
            return self._home_feed(path)
        if self.sso:
            host = (self.headers.get("Host") or "").lower()
            if self.sso.s.secure and method in ("GET", "HEAD") and host and host != self.sso.s.public_host:
                # Cookies belong to one host name, so a person who arrives by the short name or the IP address is moved to the address the sign-in is registered for.
                return self._redirect(self.sso.s.public_url + self.path, head=method == "HEAD")
            if path.startswith("/auth/"):
                return self._auth(method, path)
            self.user = self.sso.session_user(self.headers.get("Cookie"))
            if self.user is None and not (ppm_auth.is_public(path) and not path.startswith("/api/")) and not (path == ppm_renewal.PREFIX or path.startswith(ppm_renewal.PREFIX + "/")):
                return self._json(401, {"error": "Sign in to continue.", "login": "/auth/login"}, method == "HEAD")
        else:
            self.user = self.fixed_user or ppm_auth.LOCAL_ADMIN
        if self.hub is not None and path != "/api/access":
            self.hub.access.record(self.client_address[0], page_load=(path in ("/", "/index.html") and method == "GET"))
        if path == ppm_renewal.PREFIX or path.startswith(ppm_renewal.PREFIX + "/"):  # the Microsoft Renewal tool, hosted here: people with the contracts role and above, whatever the tool itself then asks
            if not self.user:
                if method in ("GET", "HEAD"):  # greet the visitor with the Windows sign-in and bring them back to the page they asked for
                    return self._redirect("/auth/login?next=" + quote(self.path, safe=""), head=method == "HEAD")
                return self._auth_page(401, "Sign in to continue", "Sign in to Platform Manager to open Microsoft Renewal.", [("Sign in", "/auth/login")])
            if not ppm_auth.allowed(self.user.get("role"), "renewal"):
                return self._auth_page(403, "Your role does not allow this", "Microsoft Renewal is for signed-in users who have a role in Platform Manager.", [("Back to Platform Manager", "/")])
            return ppm_renewal.handle(self, self.hub, method)
        if path.startswith("/api/"):
            return self._api(method)
        if method in ("GET", "HEAD"):
            return self._static(path, method == "HEAD")
        self._json(405, {"error": "method not allowed"})

    def do_GET(self): self._dispatch("GET")
    def do_HEAD(self): self._dispatch("HEAD")
    def do_POST(self):
        self.close_connection = True  # a POST body may be left unread on an error, so never reuse its connection
        self._dispatch("POST")


def load_config(path):
    with open(path, encoding="utf-8-sig") as f:  # PowerShell 5.1 writes a BOM
        return json.load(f)


def make_tls(tls):
    """An SSL context from the config's "tls": {"certFile", "keyFile", "keyPasswordEnv"} (PEM). Never falls back to plain HTTP: a bad file stops the server."""
    path = lambda p: p if os.path.isabs(p) else os.path.join(ROOT, p)  # noqa: E731
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        ctx.load_cert_chain(path(tls["certFile"]), path(tls["keyFile"]) if tls.get("keyFile") else None,
                            os.environ.get(tls["keyPasswordEnv"]) if tls.get("keyPasswordEnv") else None)
    except (OSError, ssl.SSLError) as e:
        raise SystemExit(f"The tls certificate could not be loaded ({e}). Fix tls.certFile and tls.keyFile in the config; the server will not fall back to plain HTTP.")
    return ctx


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.path.join(ROOT, "config", "powerplatform.json"))
    ap.add_argument("--host", default=None, help="listen address (default: PPM_HOST, config 'host' or 127.0.0.1)")
    ap.add_argument("--port", type=int, default=None, help="listen port (default: PORT or PPM_PORT, config 'port' or 8780)")
    ap.add_argument("--demo", action="store_true", help="serve generated demo data, make no network calls")
    ap.add_argument("--as-role", choices=ppm_auth.ROLES, help="demo previews only: act as a signed-in person with this role, with no sign-in")
    ap.add_argument("--as-upn", default="avery.chen@example.com", help="with --as-role: who the person is (an address in the demo directory)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if a.as_role and not a.demo:
        raise SystemExit("--as-role only works together with --demo: a live server always uses real sign-in.")

    demo = a.demo
    cfg = {}
    if not demo:
        try:
            cfg = json.loads(os.environ["PPM_CONFIG_JSON"]) if os.environ.get("PPM_CONFIG_JSON") else load_config(a.config)  # PPM_CONFIG_JSON: the whole config as an environment setting, for hosts with no config file
        except (OSError, ValueError) as e:
            log.warning("No usable config (%s): serving DEMO data. Open the Setup page to build one, or copy config/powerplatform.example.json.", e)
            demo = True
    hub = Hub(cfg, DATA_DIR, demo=demo)
    Handler.hub = hub
    if a.as_role:
        entry = next((u for u in hub._directory().values() if str(u.get("upn", "")).lower() == a.as_upn.lower()), None)
        Handler.fixed_user = {"upn": a.as_upn.lower(), "name": (entry or {}).get("name", a.as_upn), "oid": "", "role": a.as_role, "how": "demo preview"}
    host = a.host or os.environ.get("PPM_HOST") or cfg.get("host", "127.0.0.1")
    port = a.port or int(os.environ.get("PORT") or os.environ.get("PPM_PORT") or cfg.get("port", 8780))
    Handler.networks = [ipaddress.ip_network(c, strict=False) for c in cfg.get("allowedCidrs", ["127.0.0.1/32", "::1/128"])]

    Handler.sso, Handler.sso_error = ppm_auth.make(cfg, DATA_DIR, token_fn=(lambda: hub.auth.token(SCOPES["graph"])) if hub.auth else None,
                                                   config_path=None if demo or os.environ.get("PPM_CONFIG_JSON") else os.path.abspath(a.config))
    if not Handler.sso and not a.as_role and not ipaddress.ip_address(host if host != "localhost" else "127.0.0.1").is_loopback and any(n.prefixlen == 0 for n in Handler.networks):
        raise SystemExit("Refusing to start: the server would listen on a public address, accept any client address and have no sign-in. Turn on sso in the config, or narrow allowedCidrs.")
    if Handler.sso_error:
        log.error("Sign-in (sso) is switched on but cannot work: %s The server answers nothing but an error until this is fixed.", Handler.sso_error)
    tls = cfg.get("tls") or {}
    if tls.get("certFile"):
        Server.tls = make_tls(tls)
    if Handler.sso:
        if Handler.sso.s.secure and Server.tls is None:
            log.info("sso.publicUrl is https but this server does not serve TLS itself: it must sit behind an HTTPS reverse proxy, or add a tls section.")
        log.info("Sign-in with Microsoft Entra is ON. Roles: user, contracts, admin. Default role: %s.", Handler.sso.s.default_role or "none (people without a role are refused)")
    elif not ipaddress.ip_address(host if host != "localhost" else "127.0.0.1").is_loopback and not a.as_role:
        log.warning("Listening on %s with NO sign-in. Only these addresses can connect: %s", host, ", ".join(str(n) for n in Handler.networks))

    if not demo and not hub.error:
        def loop():
            refresh = int(cfg.get("refreshMinutes", 0) or 0)  # 0 (default): no timed refresh, only the daily sync and manual Sync
            refresh = max(5, refresh) if refresh > 0 else 0
            ds = cfg.get("dailySync") or {}
            daily_on = ds.get("enabled", True) is not False

            def daily_after(moment):
                return ppm_schedule.next_daily(moment, ds.get("time", ppm_schedule.DEFAULT_TIME), ds.get("timezone", ppm_schedule.DEFAULT_ZONE)) if daily_on else None
            due_interval = time.time() + hub.next_sync_in(refresh or 24 * 60)  # a fresh saved snapshot is served until it is due; with no timed refresh, until it is a day old
            if due_interval > time.time():  # serving a snapshot: read only what it lacks, e.g. a module switched on since it was saved
                for mid in hub.missing_modules():
                    try:
                        hub.sync(mid)
                    except ApiError as e:
                        log.warning("sync %s: %s", mid, e)
            due_daily = daily_after(datetime.now(timezone.utc))
            hub.schedule = {"daily": due_daily.strftime("%Y-%m-%dT%H:%M:%SZ") if due_daily else None, "time": ds.get("time", ppm_schedule.DEFAULT_TIME),
                            "timezone": ds.get("timezone", ppm_schedule.DEFAULT_ZONE)}
            log.info("Next sync in %d minutes; full sync every day at %s %s.", max(0, due_interval - time.time()) // 60, ds.get("time", ppm_schedule.DEFAULT_TIME), ds.get("timezone", ppm_schedule.DEFAULT_ZONE))
            while True:
                due, why = ppm_schedule.next_due(due_interval, due_daily.timestamp() if due_daily else None)
                if due is None or due > time.time():
                    threading.Event().wait(300 if due is None else min(due - time.time(), 300))  # look again at least every 5 minutes: a changed clock cannot skip a run
                    continue
                try:
                    hub.sync()
                except ApiError as e:
                    log.warning("sync: %s", e)
                due_interval = time.time() + refresh * 60 if refresh else None
                if why == "daily" or (due_daily and due_daily.timestamp() <= time.time()):
                    due_daily = daily_after(datetime.now(timezone.utc))
                    hub.schedule["daily"] = due_daily.strftime("%Y-%m-%dT%H:%M:%SZ") if due_daily else None
        if hub.auth.mode == "secret":
            threading.Thread(target=loop, daemon=True).start()
        else:
            log.info("Delegated auth: open the app and use Sign in on the Data sources page.")
            def after_signin():
                while not hub.auth.signed_in:
                    threading.Event().wait(3)
                loop()
            threading.Thread(target=after_signin, daemon=True).start()
    elif hub.error:
        log.error("Config problem: %s", hub.error)

    srv = Server((host, port), Handler)
    if not demo:
        def learn_loop():  # the Microsoft documentation the builder agents read: looked at once a day, only aged articles are read again
            threading.Event().wait(90)
            while True:
                if ppm_learn.due(hub):
                    ppm_learn.refresh_in_background(hub)
                threading.Event().wait(3600)
        threading.Thread(target=learn_loop, name="ppm-learn-schedule", daemon=True).start()

        def sources_loop():  # Power BI limits the data source call, so an unfinished read carries on by itself once the wait it asked for is over
            threading.Event().wait(300)
            while True:
                try:
                    if hub.status.get("pbisources", {}).get("enabled") and ppm_pbisources.unfinished(hub.data.get("pbisources"), time.time()):
                        hub.sync("pbisources")
                except ApiError as e:
                    log.info("data source read: %s", e)
                except Exception:
                    log.exception("data source read failed")
                threading.Event().wait(300)
        threading.Thread(target=sources_loop, name="ppm-sources", daemon=True).start()
    log.info("Platform Manager on %s://%s:%d/ (%s)", "https" if Server.tls else "http", host, port, "DEMO data" if demo else "live")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
