"""A person's own Edge on their own laptop as the browser the flow-editor AI works in. Off unless `browserAssist.remote` is true.

Platform Manager cannot reach into a laptop, so the person installs the Platform Manager Browser Agent extension in Edge. The extension asks this server for work
(long poll, so the laptop needs no inbound connection) and carries it out in a tab it opened itself: read the page's controls, take a picture with the numbered
boxes, click, type, press a key, scroll. The person signs in to Microsoft in that tab as themselves, so Windows single sign-on works and nothing runs with the
server's identity.

  - Pairing: a signed-in person asks for a short code in Platform Manager; the page hands it to the extension on this same address, which exchanges it (once, within
    minutes) for a random token for that person only. The token is kept hashed here and in the browser's session storage there.
  - The extension is built for this server by `extension_zip`: its address and the allowed Microsoft hosts are written into its manifest, so the browser itself stops it
    from reading or driving any other site. Its code is fixed; the server can only send the commands listed in OPS, each with checked arguments, never code.
  - A command goes only to the extension of the person whose window it is. Page text and pictures come back to this server's own model, as they did from the server-side browser.
"""
import base64
import hashlib
import json
import os
import re
import secrets
import threading
import time
import uuid
import zipfile
from io import BytesIO

import ppm_trace
from ppm_http import ApiError

DEFAULTS = {"pairMinutes": 5, "tokenDays": 1, "seenSeconds": 60, "callSeconds": 45}
ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
OPS = {"open", "info", "snapshot", "mark", "act", "close"}
KEYS = {"Tab", "Escape", "Backspace", "ArrowDown", "ArrowUp", "ArrowLeft", "ArrowRight", "Enter"}
POLL_SECONDS, MAX_RESULT = 20, 4_000_000
EXT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "edge_extension")
EXT_VERSION = "0.1.0"
HOST_RE = re.compile(r"^[A-Za-z0-9.\-]{1,100}(:\d{2,5})?$")


def _low(s):
    return str(s or "").strip().lower()


def _hash(token):
    return hashlib.sha256(str(token).encode()).hexdigest()


class Edge:
    def __init__(self, hub):
        self.hub = hub
        self.cond = threading.Condition()
        self.pairs, self.conns, self.jobs, self.waiting, self.fails = {}, {}, {}, {}, {}
        self.tokens = self._load()

    @property
    def pol(self):
        return {**DEFAULTS, **((self.hub.cfg or {}).get("browserAssist") or {}).get("edge", {})}

    @property
    def enabled(self):
        return bool(((self.hub.cfg or {}).get("browserAssist") or {}).get("remote"))

    def _path(self, name):
        return os.path.join(self.hub.data_dir, name)

    def _load(self):
        try:
            with open(self._path("edge.json"), encoding="utf-8") as fh:
                return {k: v for k, v in json.load(fh).items() if isinstance(v, dict) and v.get("upn")}
        except (OSError, ValueError):
            return {}

    def _save(self):
        tmp = self._path("edge.json.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.tokens, fh)
        os.replace(tmp, self._path("edge.json"))

    def _audit(self, upn, action, **extra):
        rec = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "who": upn, "action": action, **extra}
        with self.cond, open(self._path("edge-audit.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")

    def _throttle(self, ip, add=False):
        now = time.time()
        recent = [t for t in self.fails.get(ip, []) if now - t < 300]
        if add:
            recent.append(now)
        if len(self.fails) > 2000:
            self.fails.clear()
        self.fails[ip] = recent
        if len(recent) > 10:
            raise ApiError(429, "Too many wrong attempts from this address. Wait five minutes.")

    # -- pairing
    def pair_start(self, user):
        if not self.enabled:
            raise ApiError(403, "Working in your own Edge is switched off (browserAssist.remote in the config).")
        upn, now = _low(user.get("upn")), time.time()
        for c, (u, exp) in list(self.pairs.items()):
            if u == upn or exp < now:
                self.pairs.pop(c, None)
        code = "".join(secrets.choice(ALPHABET) for _ in range(8))
        self.pairs[code] = (upn, now + int(self.pol["pairMinutes"]) * 60)
        return {"code": code, "minutes": int(self.pol["pairMinutes"])}

    def pair_finish(self, code, ip):
        if not self.enabled:
            raise ApiError(404, "not found")
        self._throttle(ip)
        hit = self.pairs.pop(re.sub(r"[^A-Za-z0-9]", "", str(code or "")).upper(), None)
        if not hit or hit[1] < time.time():
            self._throttle(ip, add=True)
            raise ApiError(403, "That code is wrong or has expired. Open the flow editor page in Platform Manager again.")
        upn = hit[0]
        for h, rec in list(self.tokens.items()):
            if rec["upn"] == upn:
                self.tokens.pop(h)
        token = secrets.token_urlsafe(32)
        self.tokens[_hash(token)] = {"upn": upn, "created": time.time(), "expires": time.time() + float(self.pol["tokenDays"]) * 86400}
        self._save()
        self._audit(upn, "paired", ip=ip)
        return {"token": token, "upn": upn}

    def authenticate(self, token, ip):
        if not self.enabled:
            raise ApiError(404, "not found")
        self._throttle(ip)
        rec = self.tokens.get(_hash(token or ""))
        if not rec or rec["expires"] < time.time():
            self._throttle(ip, add=True)
            raise ApiError(401, "This browser is no longer connected. Open the flow editor page in Platform Manager to connect it again.")
        return rec["upn"]

    def revoke(self, upn):
        upn = _low(upn)
        with self.cond:
            for h, rec in list(self.tokens.items()):
                if rec["upn"] == upn:
                    self.tokens.pop(h)
            self.conns.pop(upn, None)
            self.jobs.pop(upn, None)
            for w in self.waiting.values():
                if w["upn"] == upn:
                    w["error"] = "The connection to your browser was removed."
                    w["event"].set()
            self.cond.notify_all()
        self._save()
        self._audit(upn, "revoked")
        return {"disconnected": True}

    # -- what the extension does
    def hello(self, upn, version):
        self.conns[upn] = {"seen": time.time(), "version": str(version or "")[:20]}
        return {"ok": True}

    def poll(self, upn, wait=POLL_SECONDS):
        end = time.time() + wait
        with self.cond:
            while True:
                self.conns.setdefault(upn, {"version": ""})["seen"] = time.time()
                if self.jobs.get(upn):
                    return self.jobs[upn].pop(0)
                left = end - time.time()
                if left <= 0:
                    return None
                self.cond.wait(min(left, 5))

    def result(self, upn, job, ok, data, error):
        w = self.waiting.get(str(job))
        if not w or w["upn"] != upn:
            raise ApiError(404, "That request is no longer waiting.")
        w["ok"], w["data"], w["error"] = bool(ok), data, str(error or "")[:300]
        w["event"].set()
        return {"ok": True}

    # -- what the server asks of it
    def connected(self, upn):
        c = self.conns.get(_low(upn))
        return bool(c) and time.time() - c["seen"] < int(self.pol["seenSeconds"])

    def paired(self, upn):
        return any(r["upn"] == _low(upn) and r["expires"] > time.time() for r in self.tokens.values())

    def status(self, user):
        upn = _low(user.get("upn"))
        return {"enabled": self.enabled, "paired": self.paired(upn), "connected": self.connected(upn), "version": (self.conns.get(upn) or {}).get("version", ""), "latest": EXT_VERSION}

    def call(self, upn, op, args=None, timeout=None):
        upn = _low(upn)
        if op not in OPS:
            raise ApiError(400, "Unknown browser command.")
        if not self.connected(upn):
            raise ApiError(409, "Your Edge is not connected to Platform Manager. Open the flow editor page to connect it, and keep Edge open.")
        job = {"id": uuid.uuid4().hex, "op": op, "args": args or {}}
        w = {"upn": upn, "event": threading.Event(), "ok": False, "data": None, "error": ""}
        t0 = time.time()
        with self.cond:
            self.waiting[job["id"]] = w
            self.jobs.setdefault(upn, []).append(job)
            self.cond.notify_all()
        err = ""
        try:
            if not w["event"].wait(timeout or int(self.pol["callSeconds"])):
                raise ApiError(504, "Your Edge did not answer. Is Edge open, and is the Platform Manager extension turned on?")
            if not w["ok"]:
                msg = w["error"] or "Your Edge could not do that."
                raise ApiError(410 if msg.startswith("closed:") else 409, msg.removeprefix("closed:").strip())
            return w["data"]
        except ApiError as e:
            err = str(e)
            raise
        finally:
            with self.cond:
                self.waiting.pop(job["id"], None)
                if job in self.jobs.get(upn, []):
                    self.jobs[upn].remove(job)
            if op != "info":  # the window's address is asked for every few seconds: not worth a line each time
                ppm_trace.log("edge-call", op=op, ms=round((time.time() - t0) * 1000), ok=not err, error=err or None)


def service_for(hub):
    svc = getattr(hub, "_edge", None)
    if svc is None:
        svc = hub._edge = Edge(hub)
    return svc


class EdgeDriver:
    """The same calls as the server-side browser, carried out in the person's own Edge by the extension."""

    def __init__(self, hub):
        self.edge, self.who = service_for(hub), {}

    def available(self):
        return True

    def _call(self, sid, op, args=None, timeout=None):
        upn = self.who.get(sid)
        if not upn:
            raise ApiError(410, "That browser window is closed.")
        return self.edge.call(upn, op, {"sid": sid, **(args or {})}, timeout)

    def open(self, sid, url, extra, viewport, who=None, **_):
        self.who[sid] = _low(who)
        try:
            self._call(sid, "open", {"url": url})
        except ApiError:
            self.who.pop(sid, None)
            raise

    def info(self, sid):
        d = self._call(sid, "info") or {}
        return {"url": str(d.get("url", "")), "title": str(d.get("title", ""))[:200], "blocked": []}

    def snapshot(self, sid):
        d = self._call(sid, "snapshot")
        if not isinstance(d, dict) or not isinstance(d.get("elements"), list):
            raise ApiError(502, "Your Edge sent back a page the AI could not read.")
        return d

    def marked_frame(self, sid):
        d = self._call(sid, "mark") or {}
        try:
            return base64.b64decode(d.get("jpeg", ""), validate=True)
        except ValueError:
            raise ApiError(502, "Your Edge sent back a picture that could not be read.") from None

    def act(self, sid, step):
        self._call(sid, "act", {"step": {k: step.get(k) for k in ("action", "element", "typed", "key", "direction")}})

    def close(self, sid):
        upn = self.who.pop(sid, None)
        if upn and self.edge.connected(upn):
            try:
                self.edge.call(upn, "close", {"sid": sid}, 10)
            except ApiError:
                pass

    def frame(self, sid):
        raise ApiError(404, "This window is your own Edge tab: there is no picture of it here.")


# ---------------------------------------------------------------- the extension, built for this server on request

def _read(name):
    with open(os.path.join(EXT_DIR, name), encoding="utf-8") as fh:
        return fh.read()


def build_manifest(origin, extra_hosts):
    import ppm_browser as B
    hosts = [f"https://*.{h}/*" for h in (*B.HOST_SUFFIXES, *[_low(x) for x in extra_hosts if re.match(r"^[a-z0-9.\-]{1,100}$", _low(x))])]
    return {"manifest_version": 3, "name": "Platform Manager Browser Agent", "version": EXT_VERSION,
            "description": "Lets Platform Manager's AI work in a tab of your own Edge, one approved step at a time. It can only see Microsoft sign-in and maker pages.",
            "permissions": ["tabs", "scripting", "debugger", "storage", "alarms"],
            "host_permissions": [origin + "/*", *hosts],
            "background": {"service_worker": "background.js"},
            "content_scripts": [{"matches": [origin + "/*"], "js": ["content.js"], "run_at": "document_start"}],
            "action": {"default_title": "Platform Manager Browser Agent", "default_popup": "popup.html"}}


def extension_zip(origin, extra_hosts=()):
    """The extension as a zip for this server's address: the person unzips it and loads the folder in edge://extensions (Developer mode)."""
    import ppm_browser as B
    if not re.match(r"^https?://" + HOST_RE.pattern[1:-1] + "$", origin):
        raise ApiError(400, "The address this server was reached on cannot be used for the extension.")
    cfg = {"server": origin, "version": EXT_VERSION, "hosts": [*B.HOST_SUFFIXES, *[_low(x) for x in extra_hosts if re.match(r"^[a-z0-9.\-]{1,100}$", _low(x))]]}
    bg = (_read("background.js").replace("/*CONFIG*/ null", json.dumps(cfg)).replace("/*SNAPSHOT*/ null", B.SNAPSHOT_JS).replace("/*MARK*/ null", B.MARK_JS))
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(build_manifest(origin, extra_hosts), indent=2))
        z.writestr("background.js", bg)
        z.writestr("content.js", _read("content.js").replace("/*CONFIG*/ null", json.dumps(cfg)))
        z.writestr("popup.html", _read("popup.html"))
        z.writestr("popup.js", _read("popup.js").replace("/*CONFIG*/ null", json.dumps(cfg)))
        z.writestr("INSTALL.txt", _read("INSTALL.txt").replace("{server}", origin))
    return buf.getvalue()


# ---------------------------------------------------------------- routes

def handle_api(h, hub, method, route, user):
    """/api/browser/edge/...: the signed-in person's own side (status, pairing, the download). `route` is the part after edge/."""
    svc = service_for(hub)
    if method == "GET" and route == "status":
        return h._json(200, svc.status(user))
    if method == "GET" and route == "extension":
        if not svc.enabled:
            return h._json(404, {"error": "Working in your own Edge is switched off."})
        host = h.headers.get("Host") or ""
        if not HOST_RE.match(host):
            return h._json(400, {"error": "Open Platform Manager by its address, then download again."})
        scheme = "https" if getattr(h.server, "tls", None) else "http"
        extra = ((hub.cfg or {}).get("browserAssist") or {}).get("extraHosts") or []
        return h._send(200, extension_zip(f"{scheme}://{host}", extra), "application/zip", False, {"Content-Disposition": "attachment; filename=platform-manager-edge-agent.zip"})
    if method == "POST" and h.headers.get("X-PPM") != "1":
        return h._json(403, {"error": "missing X-PPM header"})
    if method == "POST" and route == "pair":
        return h._json(200, svc.pair_start(user))
    if method == "POST" and route == "disconnect":
        return h._json(200, svc.revoke(user.get("upn")))
    return h._json(404, {"error": "not found"})


def handle(h, hub, method, path):
    """Answer a request from the extension under /edge/ (a bearer token bound to one person, not a browser session). `h` is the request handler."""
    svc, route, ip = service_for(hub), path[len("/edge/"):], h.client_address[0]
    if h.headers.get("X-PPM") != "1":
        return h._json(403, {"error": "missing X-PPM header"})
    body = {}
    if method == "POST":
        n = int(h.headers.get("Content-Length") or 0)
        body = json.loads(h.rfile.read(n)) if 0 < n <= MAX_RESULT else {}
    try:
        if method == "POST" and route == "pair":
            return h._json(200, svc.pair_finish(body.get("code"), ip))
        auth = h.headers.get("Authorization") or ""
        upn = svc.authenticate(auth[7:].strip() if auth[:7].lower() == "bearer " else "", ip)
        if method == "POST" and route == "hello":
            return h._json(200, svc.hello(upn, body.get("version")))
        if method == "GET" and route == "poll":
            return h._json(200, {"cmd": svc.poll(upn)})
        if method == "POST" and route == "result":
            return h._json(200, svc.result(upn, body.get("id"), body.get("ok"), body.get("data"), body.get("error")))
        if method == "POST" and route == "disconnect":
            return h._json(200, svc.revoke(upn))
        return h._json(404, {"error": "not found"})
    except (ValueError, TypeError):
        return h._json(400, {"error": "That request was not understood."})
    except ApiError as e:
        return h._json(e.status, {"error": str(e)})
