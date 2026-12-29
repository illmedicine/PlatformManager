"""Sign-in and roles for Platform Manager. Python 3.9+ stdlib only, commercial Microsoft 365 cloud only.

People sign in with their normal company account through Microsoft Entra (OpenID Connect, authorization code flow with PKCE and a
client secret). The server keeps the session; the browser only holds an opaque, HttpOnly cookie. Nothing in this module is reachable
until "sso": {"enabled": true} is set in config/powerplatform.json, so an existing install keeps working until it is switched on.

Three roles, lowest to highest:
    user       the personal profile overview and the AI Builder pages
    contracts  everything a user has, plus the whole renewal and contracts area
    admin      everything: read access to all data, and every action the configuration allows (sync, remediation, uploads...)

A role comes from, in order of strength: the user list in the config, an Entra app role on the enterprise application, or membership of
a configured Entra group. The highest role found wins; nobody found gets "sso.defaultRole" (or is refused when that is null).
Authorization is decided here, on the server, for every API call. The browser only hides what the person may not open.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.parse
from collections import deque
from datetime import datetime, timezone
from http.cookies import SimpleCookie

import ppm_roster
import ppm_snapshot
import ppm_sspi
from ppm_http import GUID_RE, HOSTS, LOGIN, ApiError, _jwt_claims, http, post_json
import posixpath

log = logging.getLogger("ppm.auth")

ROLES = ("user", "contracts", "admin")  # lowest to highest
ROLE_LABEL = {"user": "User", "contracts": "Contracts user", "admin": "Admin"}
ROLE_SUMMARY = {
    "user": "Personal profile overview, the AI Builder and Microsoft Renewal.",
    "contracts": "Everything a user has, plus the renewal and contracts area: uploads, validation, contract review, advisor and reference.",
    "admin": "Full read access to every page and data source, and every action the configuration allows.",
}
CAPS = {
    "user": frozenset({"self", "builder", "renewal", "capacity"}),  # "renewal": the Microsoft Renewal tool under /renewal/ (it still asks each dashboard's own PIN); "capacity": the resource capacity planner, where each group's leads and viewers decide who sees what
    "contracts": frozenset({"self", "builder", "renewal", "capacity", "contracts"}),
    "admin": frozenset({"self", "builder", "renewal", "capacity", "contracts", "admin"}),
}
DEFAULT_APP_ROLES = {"admin": "Admin", "contracts": "Contracts", "user": "User"}
LOGIN_TTL = 600  # seconds a sign-in may take between leaving for Microsoft and coming back
MAX_PENDING, MAX_SESSIONS = 2000, 20000
AUDIT_MAX_BYTES = 5 * 1024 * 1024
FAIL_LIMIT, FAIL_WINDOW = 8, 900  # refused Windows sign-ins from one address before it is blocked, and for how many seconds
# What anyone who can reach the server may fetch without signing in: the sign-in and error pages, and the home page (the explanation page everyone starts on).
# The home page's scripts are listed one by one, so the rest of the application stays behind the sign-in; a test keeps this list equal to what the home page imports.
PUBLIC_STATIC = frozenset({
    "/", "/index.html", "/assets/css/app.css", "/assets/img/favicon.svg", "/assets/js/theme-init.js", "/assets/js/devicelogin.js", "/assets/js/boot-check.js", "/assets/js/boot.js", "/assets/js/publichome.js",
    "/assets/js/api.js", "/assets/js/dom.js", "/assets/js/exportui.js", "/assets/js/pages/common.js", "/assets/js/pages/fabriclabels.js", "/assets/js/pages/fabrictopology.js", "/assets/js/pages/foundry.js", "/assets/js/pages/foundrykit.js", "/assets/js/pages/foundrylandscape.js",
    "/assets/js/pages/foundrylearn.js", "/assets/js/pages/foundryspend.js", "/assets/js/pages/foundrystory.js", "/assets/js/pages/home.js"})
PUBLIC_PREFIXES = ("/assets/img/",)  # logos and product artwork only
PUBLIC_API = frozenset({"/api/home/topology", "/api/home/landscape"})  # the two topology maps on the home page


def is_public(path):
    """True when this request path may be answered without a session. The path is normalised first, so `/assets/img/../js/x.js` is judged as what it really is."""
    p = posixpath.normpath(urllib.parse.unquote(path or ""))
    if p.startswith("//"):
        p = p[1:]
    return p in PUBLIC_STATIC or p in PUBLIC_API or (p.startswith(PUBLIC_PREFIXES) and ".." not in p)

# The person that is "signed in" when SSO is off: today's behaviour, everything allowed.
LOCAL_ADMIN = {"upn": "", "name": "", "oid": "", "role": "admin", "local": True}


class AuthError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _b64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _low(s):
    return str(s or "").strip().lower()


# ------------------------------------------------------------------ what each role may call

def allowed(role, cap):
    return cap in CAPS.get(role, ())


def _is_self(user, upn):
    return bool(user.get("upn")) and _low(upn) == _low(user["upn"])


def authorize(user, method, parts, query=None, body=None):
    """None when the call is allowed, else (status, message). Anything not listed here needs the admin role.

    `parts` is the path split on "/" (["api", "people", "profile"]); `query` the parsed query string; `body` the parsed JSON body of a POST.
    """
    role = user.get("role")
    if role == "admin":
        return None
    q = query or {}
    first = lambda k: (q.get(k) or [""])[0]  # noqa: E731
    route = "/".join(parts[1:]) if parts[:1] == ["api"] else ""
    deny = (403, "Your role does not allow this.")
    if role not in CAPS:
        return deny
    if route.startswith(("flowrepair/", "browser/", "maker/")):  # the module itself then checks the person owns the flow or window
        return None if allowed(role, "builder") else deny
    if route.startswith("contractmgmt/"):  # vendors, contracts and the documents behind them: the contracts role and above
        return None if allowed(role, "contracts") else deny
    if route.startswith("capacity/"):  # the module then checks the person leads or may view the group on every call
        return None if allowed(role, "capacity") else deny

    if method == "GET":
        if route in ("me", "me/insights", "privacy"):
            return None
        if route in ("ai/status", "builder/environments"):
            return None if allowed(role, "builder") else deny
        if route in ("tenant/profile", "workspace/suggest", "uploads", "search", "decisions", "decision-insights", "e7/evidence") or route.startswith("uploads/"):
            return None if allowed(role, "contracts") else deny
        if route in ("people/profile", "people/products"):
            if _is_self(user, first("upn")):
                return None
            return None if route == "people/profile" and allowed(role, "contracts") else deny
        if route == "people/product":
            if _is_self(user, first("upn")) or (allowed(role, "contracts") and first("product") == "copilot"):
                return None
            return deny
        return deny
    if method == "POST":
        if route == "builder/assist" and (body or {}).get("product") == "contracts":  # the renewal agent works from contract material
            return None if allowed(role, "contracts") else deny
        if route in ("builder/generate", "builder/assist"):
            return None if allowed(role, "builder") else deny
        if route == "foundry/use":  # an open of the Contract Renewal pages is counted for whoever may open them
            return None if allowed(role, "contracts") else deny
        if route == "foundry/feedback":  # the server checks the answer was this person's own
            return None if allowed(role, "builder") else deny
        if route == "uploads" or (route.startswith("uploads/") and route.endswith("/delete")):
            return None if allowed(role, "contracts") else deny
        if route == "people/copilot-compare":
            return None if _is_self(user, (body or {}).get("upn")) else deny
        return deny
    return deny


def redact_profile(p, role, me=None):
    """A person's profile as a non-admin may see it: other people are counted, never named, and renewal-workbook rows are for the contracts role and above."""
    if role == "admin":
        return p
    p = dict(p)
    if not _is_self({"upn": me or ""}, p.get("upn")):  # a workstation name is for the person themselves and administrators
        p.pop("devices", None)
    groups = p.get("groups")
    if isinstance(groups, dict) and isinstance(groups.get("peers"), dict):
        p["groups"] = dict(groups, peers=dict(groups["peers"], exact=[], close=[], hidden=True))
    if not allowed(role, "contracts"):
        p["workbook"] = []
    return p


def public_user(user):
    """What the browser is told about the signed-in person."""
    role = user.get("role", "admin")
    return {"upn": user.get("upn", ""), "name": user.get("name", ""), "role": role, "roleLabel": ROLE_LABEL.get(role, role),
            "caps": sorted(CAPS.get(role, ()))}


# ------------------------------------------------------------------ configuration

def _list(v):
    return [str(x).strip() for x in (v if isinstance(v, list) else []) if str(x).strip()]


class Settings:
    """The validated "sso" section of the config."""

    def __init__(self, cfg, env_get=os.environ.get):
        sso = cfg.get("sso") or {}
        tenant = cfg.get("tenant") or {}
        self.enabled = bool(sso.get("enabled"))
        self.windows = sso.get("mode") == "windows"  # sign in with the Windows account of a domain-joined PC: no Entra app, no certificate
        self.microsoft_code = bool(sso.get("microsoftCode"))  # also let people sign in with a code at Microsoft (device code flow) when Windows will not let them in
        self.code_client_id = str(sso.get("codeClientId") or "")  # a separate public-client app for that sign-in: the device code flow cannot use this app's client secret
        self.tenant_id = str(sso.get("tenantId") or tenant.get("tenantId") or "")
        self.client_id = str(sso.get("clientId") or tenant.get("clientId") or "")
        self.secret_env = sso.get("secretEnv") or tenant.get("secretEnv") or "PPM_CLIENT_SECRET"
        self.secret = env_get(self.secret_env) or ""
        self.public_url = str(sso.get("publicUrl") or "").strip().rstrip("/")
        self.default_role = sso.get("defaultRole", "user")
        self.session_hours = max(1, min(int(sso.get("sessionHours", 8) or 8), 72))
        self.idle_minutes = max(5, min(int(sso.get("idleMinutes", 120) or 120), 1440))
        roles = sso.get("roles") or {}
        self.roles = {}
        for r in ROLES:
            c = roles.get(r) or {}
            self.roles[r] = {"appRole": str(c.get("appRole") or DEFAULT_APP_ROLES[r]), "groups": _list(c.get("groups")), "users": [_low(u) for u in _list(c.get("users"))],
                             "domains": [_low(d).lstrip("@") for d in _list(c.get("domains"))],
                             "excludeUsers": [_low(u) for u in _list(c.get("excludeUsers"))]}

    def validate(self):
        if self.windows:
            if not ppm_sspi.available():
                return "sso.mode \"windows\" needs the server to run on Windows."
            if self.default_role not in (None, *ROLES):
                return 'sso.defaultRole must be "user", "contracts", "admin" or null.'
            return None
        if not GUID_RE.match(self.tenant_id) or not GUID_RE.match(self.client_id):
            return "sso needs a tenantId and clientId that are GUIDs (they default to the tenant section)."
        if not self.secret:
            return f"the client secret environment variable {self.secret_env} is not set, so the sign-in cannot be completed."
        u = urllib.parse.urlsplit(self.public_url)
        if u.scheme not in ("https", "http") or not u.hostname or u.path not in ("", "/") or u.query or u.fragment:
            return 'sso.publicUrl must be the address people open, such as "https://platform.example.com:8780" (no path).'
        if u.scheme == "http" and u.hostname not in ("localhost", "127.0.0.1"):
            return "Microsoft Entra only accepts http redirect addresses for localhost. Serve the site over https (see the tls setting) and use an https sso.publicUrl."
        if self.default_role not in (None, *ROLES):
            return 'sso.defaultRole must be "user", "contracts", "admin" or null.'
        for r in ROLES:
            for d in self.roles[r]["domains"]:
                if "@" in d or "." not in d:
                    return f"sso.roles.{r}.domains must be domain names such as example.onmicrosoft.com: {d[:40]!r}."
            for g in self.roles[r]["groups"]:
                if not GUID_RE.match(g):
                    return f"sso.roles.{r}.groups must hold group object ids (GUIDs), not names: {g[:40]!r}."
        return None

    @property
    def secure(self):
        return self.public_url.lower().startswith("https://")

    @property
    def redirect_uri(self):
        return self.public_url + "/auth/callback"

    @property
    def public_host(self):
        return urllib.parse.urlsplit(self.public_url).netloc.lower()


# ------------------------------------------------------------------ Microsoft Entra

def graph_member_of(token_fn, oid, group_ids):
    """The subset of `group_ids` the user belongs to, nested groups included (Graph checkMemberGroups, 20 ids a call)."""
    if not GUID_RE.match(oid or ""):
        return set()
    token, found, ids = token_fn(), set(), list(group_ids)
    for i in range(0, len(ids), 20):
        res = post_json(f"{HOSTS['graph']}/v1.0/users/{oid}/checkMemberGroups", token, {"groupIds": ids[i:i + 20]})
        found.update(_low(g) for g in res.get("value", []))
    return found


class Sso:
    """Sessions, the Entra sign-in round trip, role lookup and a small sign-in audit trail."""

    def __init__(self, settings, data_dir=None, token_fn=None, exchange=None, code_post=None, config_path=None):
        self.s = settings
        self.config_path = config_path  # the config file; a first-time Windows sign-in is also written to its sso.roles.user.users
        self._config_lock = threading.Lock()
        self.token_fn = token_fn  # () -> Graph access token for the app; used only to look up group membership
        self._exchange = exchange or self._redeem
        self._code_post = code_post or self._microsoft_post
        self._codes = {}
        self.code_enabled = bool(settings.microsoft_code and GUID_RE.match(settings.tenant_id or "") and (GUID_RE.match(settings.code_client_id or "") or (GUID_RE.match(settings.client_id or "") and settings.secret)))
        if settings.microsoft_code and not self.code_enabled:
            log.warning("sso.microsoftCode is on but the tenant, client id or client secret is missing, so the Microsoft code sign-in is off.")
        self.credentials = ppm_sspi.Credentials() if settings.windows else None
        self.audit_path = os.path.join(data_dir, "auth_audit.jsonl") if data_dir else None
        self.cookie = ("__Host-ppm_session" if settings.secure else "ppm_session")
        self.login_cookie = ("__Host-ppm_login" if settings.secure else "ppm_login")
        self.code_cookie = ("__Host-ppm_code" if settings.secure else "ppm_code")
        self._lock = threading.Lock()
        self._pending, self._sessions = {}, {}
        self._fails = {}
        self._who = {}  # address -> {accounts typed, PC name} of its latest refusals, so an administrator can tell whose block it is
        self._typed = {}  # typed sign-in name -> (time, person) from describe_typed
        self.roster = ppm_roster.Roster(os.path.join(data_dir, "roles.json") if data_dir else None, ROLES)
        self._recent = deque(maxlen=500)
        self._signin_cache = None
        self._sess_path = os.path.join(data_dir, "sessions.dat") if data_dir else None
        self._protect, self._unprotect = ppm_snapshot.protect, ppm_snapshot.unprotect
        self._persisted = 0.0
        self._load_recent()
        self._load_sessions()

    # ---- cookies
    def _attrs(self, max_age):
        return f"Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}" + ("; Secure" if self.s.secure else "")

    def set_cookie(self, name, value, max_age):
        return f"{name}={value}; {self._attrs(max_age)}"

    def clear_cookie(self, name):
        return f"{name}=; {self._attrs(0)}"

    @staticmethod
    def read_cookie(header, name):
        try:
            c = SimpleCookie()
            c.load(header or "")
            return c[name].value if name in c else ""
        except Exception:  # a malformed Cookie header is simply no cookie
            return ""

    # ---- sessions
    SESSION_MAGIC = b"PPMSESS1"

    def _persist(self, force=False):
        """Write the open sessions so a restart of the service does not sign everyone out. Encrypted for the service account (DPAPI): a session id is a credential."""
        if not self._sess_path:
            return
        now = time.time()
        if not force and now - self._persisted < 120:
            return
        with self._lock:
            keep = {sid: s for sid, s in self._sessions.items() if now - s["created"] <= self.s.session_hours * 3600 and now - s["seen"] <= self.s.idle_minutes * 60}
            try:
                blob = self.SESSION_MAGIC + self._protect(json.dumps(keep, separators=(",", ":")).encode())
            except Exception as e:  # noqa: BLE001 - no DPAPI (not Windows): sessions simply stay in memory
                log.info("sessions are not saved across restarts: %s", e)
                self._sess_path = None
                return
            self._persisted = now
        try:
            tmp = self._sess_path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(blob)
            os.replace(tmp, self._sess_path)
        except OSError as e:
            log.warning("sessions could not be saved: %s", e)

    def _load_sessions(self):
        if not self._sess_path or not os.path.isfile(self._sess_path):
            return
        try:
            with open(self._sess_path, "rb") as f:
                blob = f.read()
            if not blob.startswith(self.SESSION_MAGIC):
                return
            saved = json.loads(self._unprotect(blob[len(self.SESSION_MAGIC):]))
        except (OSError, ValueError):
            return
        except Exception as e:  # noqa: BLE001 - a file made by another account or machine is simply ignored
            log.info("saved sessions were not read: %s", e)
            return
        now = time.time()
        for sid, s in (saved if isinstance(saved, dict) else {}).items():
            if isinstance(s, dict) and isinstance(s.get("user"), dict) and now - s.get("created", 0) <= self.s.session_hours * 3600 and now - s.get("seen", 0) <= self.s.idle_minutes * 60:
                self._sessions[sid] = s
        if self._sessions:
            log.info("Restored %d sign-in session(s) from before the restart.", len(self._sessions))

    def session_user(self, cookie_header):
        sid = self.read_cookie(cookie_header, self.cookie)
        if not sid:
            return None
        now = time.time()
        with self._lock:
            sess = self._sessions.get(sid)
            if not sess:
                return None
            if now - sess["created"] > self.s.session_hours * 3600 or now - sess["seen"] > self.s.idle_minutes * 60:
                del self._sessions[sid]
                return None
            sess["seen"] = now
            user = dict(sess["user"], sid=sid)
        self._persist()
        return user

    def _new_session(self, user):
        sid = secrets.token_urlsafe(32)
        now = time.time()
        with self._lock:
            if len(self._sessions) >= MAX_SESSIONS:
                for k in sorted(self._sessions, key=lambda k: self._sessions[k]["seen"])[:MAX_SESSIONS // 10]:
                    del self._sessions[k]
            self._sessions[sid] = {"user": user, "created": now, "seen": now}
        self._persist(force=True)
        return sid

    def end_session(self, sid):
        with self._lock:
            sess = self._sessions.pop(sid, None)
        self._persist(force=True)
        return sess["user"] if sess else None

    def active_sessions(self):
        now = time.time()
        with self._lock:
            return [{"upn": s["user"]["upn"], "name": s["user"]["name"], "role": s["user"]["role"],
                     "since": datetime.fromtimestamp(s["created"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "last": datetime.fromtimestamp(s["seen"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
                    for s in self._sessions.values() if now - s["seen"] <= self.s.idle_minutes * 60]

    # ---- the sign-in round trip
    def start_login(self, switch=False):
        """(authorize url, state): send the browser to Microsoft and remember what must come back."""
        state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        now = time.time()
        with self._lock:
            for k in [k for k, v in self._pending.items() if now - v["t"] > LOGIN_TTL]:
                del self._pending[k]
            if len(self._pending) >= MAX_PENDING:
                raise AuthError(429, "Too many sign-ins are in progress. Try again in a minute.")
            self._pending[state] = {"nonce": nonce, "verifier": verifier, "t": now}
        q = {"client_id": self.s.client_id, "response_type": "code", "redirect_uri": self.s.redirect_uri, "response_mode": "query",
             "scope": "openid profile", "state": state, "nonce": nonce, "code_challenge": _b64url(hashlib.sha256(verifier.encode()).digest()),
             "code_challenge_method": "S256"}
        if switch:
            q["prompt"] = "select_account"
        return f"{LOGIN}/{self.s.tenant_id}/oauth2/v2.0/authorize?" + urllib.parse.urlencode(q), state

    def _redeem(self, code, verifier):
        _, body, _ = http("POST", f"{LOGIN}/{self.s.tenant_id}/oauth2/v2.0/token", retries=1,
                          data=urllib.parse.urlencode({"grant_type": "authorization_code", "client_id": self.s.client_id, "client_secret": self.s.secret,
                                                       "code": code, "redirect_uri": self.s.redirect_uri, "code_verifier": verifier, "scope": "openid profile"}),
                          headers={"Content-Type": "application/x-www-form-urlencoded"})
        return json.loads(body)

    def finish_login(self, params, login_cookie, ip=""):
        """Complete the round trip. Returns (session id, user); raises AuthError with a message that is safe to show."""
        first = lambda k: (params.get(k) or [""])[0]  # noqa: E731
        if first("error"):
            self.audit("denied", "", "", ip, f"Microsoft returned {first('error')[:60]}")
            raise AuthError(403, "Microsoft did not complete the sign-in" + (f": {first('error_description')[:200]}" if first("error_description") else "."))
        state, code = first("state"), first("code")
        if not state or not code or not login_cookie or not hmac.compare_digest(state.encode(), login_cookie.encode()):
            self.audit("denied", "", "", ip, "sign-in did not start in this browser")
            raise AuthError(400, "This sign-in did not start in this browser, or it took too long. Start again.")
        with self._lock:
            pending = self._pending.pop(state, None)
        if not pending or time.time() - pending["t"] > LOGIN_TTL:
            raise AuthError(400, "This sign-in has expired. Start again.")
        try:
            tokens = self._exchange(code, pending["verifier"])
        except ApiError as e:
            log.warning("token redemption failed: %s", e)
            self.audit("denied", "", "", ip, "token redemption failed")
            raise AuthError(502, "Microsoft refused the sign-in code. Start again; if it keeps failing, tell the administrator.") from None
        # The id token arrives straight from Microsoft's token endpoint over TLS, which OpenID Connect Core 3.1.3.7 accepts in place of a signature check.
        claims = _jwt_claims(tokens.get("id_token", ""))
        problem = self._check_claims(claims, pending["nonce"])
        if problem:
            self.audit("denied", "", "", ip, problem)
            raise AuthError(403, "The sign-in could not be verified.")
        upn = _low(claims.get("preferred_username") or claims.get("upn") or claims.get("email"))
        role, how = self.role_for(claims, upn)
        if not role:
            self.audit("denied", upn, "", ip, "no role assigned")
            raise AuthError(403, f"{upn or 'This account'} has not been given access to Platform Manager. Ask the administrator to add you to a role.")
        user = {"upn": upn, "name": str(claims.get("name") or upn), "oid": str(claims.get("oid") or ""), "role": role, "how": how}
        sid = self._new_session(user)
        self.audit("signin", upn, role, ip, how, name=user["name"])
        return sid, user

    def finish_windows(self, sam, ip="", pc=""):
        """Windows sign-in: `sam` is DOMAIN\\user as Windows proved it, `pc` the workstation name the browser's NTLM message carried. Returns (session id, user); raises AuthError with a message that is safe to show."""
        sam = _low(sam)
        upn = _low(ppm_sspi.translate_name(sam, ppm_sspi.NAME_USER_PRINCIPAL))
        found = [self.role_for({}, ident) for ident in (upn, sam) if ident]  # a person can be listed by either form
        role, how = self._best(found)
        if not role:
            self.audit("denied", upn or sam, "", ip, "no role assigned", pc=pc, name=ppm_sspi.translate_name(sam, ppm_sspi.NAME_DISPLAY))
            raise AuthError(403, f"{upn or sam} has not been given access to Platform Manager. Ask the administrator to add you to a role.")
        name = ppm_sspi.translate_name(sam, ppm_sspi.NAME_DISPLAY) or upn or sam
        if how == "default role":
            self._enroll(upn, sam, name, ip)
        user = {"upn": upn or sam, "name": name, "oid": "", "role": role, "how": f"Windows sign-in, {how}", "idents": [i for i in (upn, sam) if i]}
        sid = self._new_session(user)
        self.audit("signin", user["upn"], role, ip, user["how"], name=name, pc=str(pc or "")[:40], idents=user["idents"])
        return sid, user

    def _enroll(self, upn, sam, name, ip):
        """A Windows sign-in that no list names (so it got the default role): list the person as a User on the Users & roles page (data/roles.json) and in the config's
        sso.roles.user.users, once. Never stops the sign-in: a failed write is logged and tried again at their next sign-in."""
        who = _low(upn) or _low(sam)
        if not who or "#ext#" in who:
            return
        done = []
        try:
            if not self.roster.has("user", who):
                self.roster.add("user", who, "", name if name != who else "", "automatic (first sign-in)", [_low(sam)] if upn and sam else None)
                done.append("Users & roles page")
        except ApiError as e:
            log.warning("could not list %s on the Users & roles page: %s", who, e)
        try:
            if self._add_config_user(who):
                done.append("config file")
        except (OSError, ValueError) as e:
            log.warning("could not add %s to sso.roles.user.users in the config file: %s", who, e)
        if done:
            self.audit("role-added", who, "user", ip, "added automatically at first sign-in: " + " and ".join(done), target=who)

    def _add_config_user(self, who):
        """Append `who` to sso.roles.user.users in the config file (atomic rewrite) and to the running settings. True when it was added now."""
        if not self.config_path:
            return False
        with self._config_lock:
            with open(self.config_path, encoding="utf-8-sig") as f:
                raw = json.load(f)
            users = raw.setdefault("sso", {}).setdefault("roles", {}).setdefault("user", {}).setdefault("users", [])
            if who in [_low(u) for u in users]:
                return False
            users.append(who)
            tmp = self.config_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(raw, f, indent=2, ensure_ascii=False)
                f.write("\n")
            os.replace(tmp, self.config_path)
            if who not in self.s.roles["user"]["users"]:
                self.s.roles["user"]["users"].append(who)
            return True

    # ---- Microsoft code sign-in (OAuth device code flow): for people Windows will not let in. Microsoft does the sign-in, with multi-factor where the tenant requires it;
    #      this server learns only the name and address. The device code stays on the server: the browser holds a random ticket in an HttpOnly cookie.
    def _microsoft_post(self, path, form):
        _, body, _ = http("POST", f"{LOGIN}/{self.s.tenant_id}/oauth2/v2.0/{path}", retries=1, data=urllib.parse.urlencode(form), headers={"Content-Type": "application/x-www-form-urlencoded"})
        return json.loads(body)

    def _code_client(self):
        return self.s.code_client_id or self.s.client_id

    def start_code(self, ip=""):
        """(ticket, {userCode, verificationUri, expiresIn, interval}) for a person who asked to sign in with a code."""
        if not self.code_enabled:
            raise AuthError(404, "Signing in with a Microsoft code is not switched on.")
        now = time.time()
        with self._lock:
            for k in [k for k, v in self._codes.items() if now > v["expires"]]:
                del self._codes[k]
            if len(self._codes) >= MAX_PENDING or sum(1 for v in self._codes.values() if v["ip"] == ip) >= 10:
                raise AuthError(429, "Too many sign-in codes are open. Wait a few minutes and try again.")
        try:
            d = self._code_post("devicecode", {"client_id": self._code_client(), "scope": "openid profile"})
            code, user_code = d["device_code"], d["user_code"]
        except (ApiError, KeyError, ValueError):
            raise AuthError(502, "Microsoft would not start a sign-in code. Try again; if it keeps failing, tell the administrator.") from None
        expires, interval = int(d.get("expires_in", 900)), max(3, int(d.get("interval", 5)))
        ticket = secrets.token_urlsafe(24)
        with self._lock:
            self._codes[ticket] = {"device_code": code, "expires": now + expires, "interval": interval, "last": 0.0, "ip": ip}
        return ticket, {"userCode": user_code, "verificationUri": str(d.get("verification_uri") or "https://login.microsoft.com/device"), "expiresIn": expires, "interval": interval}

    def poll_code(self, ticket, ip=""):
        """None while the person has not finished at Microsoft; (session id, user) when they have; AuthError when it failed, was refused or ran out."""
        now = time.time()
        with self._lock:
            e = self._codes.get(ticket or "")
            if e and now > e["expires"]:
                del self._codes[ticket]
                e = None
        if not e:
            raise AuthError(410, "This sign-in code has expired. Start again.")
        if now - e["last"] < e["interval"] - 1:
            return None
        e["last"] = now
        try:
            form = {"grant_type": "urn:ietf:params:oauth:grant-type:device_code", "client_id": self._code_client(), "device_code": e["device_code"]}
            if not self.s.code_client_id:
                form["client_secret"] = self.s.secret  # the main app is confidential; a separate sign-in app is a public client and has none
            tok = self._code_post("token", form)
        except ApiError as err:
            text = str(err)
            if "authorization_pending" in text or "slow_down" in text:
                return None
            with self._lock:
                self._codes.pop(ticket, None)
            self.audit("denied", "", "", ip, "Microsoft code sign-in not completed: " + re.sub(r"\s+", " ", text)[:160])
            raise AuthError(403, "Microsoft did not complete the sign-in" + (" (it was declined or blocked by a policy)." if "declined" in text or "AADSTS53" in text else ".")) from None
        with self._lock:
            self._codes.pop(ticket, None)
        claims = _jwt_claims(tok.get("id_token", ""))
        problem = self._check_claims(claims, None, self._code_client())
        if problem:
            self.audit("denied", "", "", ip, "Microsoft code sign-in: " + problem)
            raise AuthError(403, "The sign-in could not be verified.")
        upn = _low(claims.get("preferred_username") or claims.get("upn") or claims.get("email"))
        role, how = self.role_for(claims, upn)
        if not role:
            self.audit("denied", upn, "", ip, "no role assigned (Microsoft code sign-in)")
            raise AuthError(403, f"{upn or 'This account'} has not been given access to Platform Manager. Ask the administrator to add you to a role.")
        user = {"upn": upn, "name": str(claims.get("name") or upn), "oid": str(claims.get("oid") or ""), "role": role, "how": f"Microsoft sign-in (code), {how}", "idents": [upn]}
        sid = self._new_session(user)
        self.audit("signin", upn, role, ip, user["how"], name=user["name"])
        return sid, user

    def _check_claims(self, c, nonce, client_id=None):
        if not c:
            return "no id token"
        if c.get("aud") != (client_id or self.s.client_id):
            return "wrong audience"
        if _low(c.get("tid")) != _low(self.s.tenant_id) or c.get("iss") != f"{LOGIN}/{self.s.tenant_id}/v2.0":
            return "wrong tenant or issuer"
        if nonce is not None and not hmac.compare_digest(str(c.get("nonce", "")).encode(), nonce.encode()):
            return "nonce mismatch"
        try:
            if float(c.get("exp", 0)) < time.time() - 300:
                return "expired"
        except (TypeError, ValueError):
            return "bad expiry"
        if not (c.get("preferred_username") or c.get("upn") or c.get("email")):
            return "no user name"
        return None

    # ---- roles
    def role_for(self, claims, upn):
        """(role, how) for a verified sign-in, or (None, "") when the person has no role and there is no default."""
        found = {}
        have_roles = {str(r) for r in (claims.get("roles") or [])}
        for r in ROLES:
            cfg = self.s.roles[r]
            if upn and upn in cfg["users"]:
                found[r] = "named in the config"
            elif upn and upn in self.roster.idents(r):
                found[r] = "added in Platform Manager"
            elif upn and "#ext#" not in upn and upn not in cfg["excludeUsers"] and any(upn.endswith("@" + d) for d in cfg["domains"]):  # a guest's address also ends in the tenant's domain; excludeUsers are service accounts the domain must not promote
                found[r] = "account domain"
            elif cfg["appRole"] in have_roles:
                found[r] = f"app role {cfg['appRole']}"
        want = {r: [g.lower() for g in self.s.roles[r]["groups"]] for r in ROLES if self.s.roles[r]["groups"]}
        missing = [r for r in want if r not in found]
        if missing:
            in_groups = self._groups_of(claims, sorted({g for r in missing for g in want[r]}))
            for r in missing:
                if in_groups.intersection(want[r]):
                    found[r] = "group membership"
        for r in reversed(ROLES):
            if r in found:
                return r, found[r]
        if self.s.default_role in ROLES:
            return self.s.default_role, "default role"
        return None, ""

    @staticmethod
    def _best(found):
        return max(found, key=lambda rh: ROLES.index(rh[0]) if rh[0] else -1, default=(None, ""))

    def _groups_of(self, claims, group_ids):
        token_groups = claims.get("groups")
        if isinstance(token_groups, list):
            return {_low(g) for g in token_groups}.intersection(group_ids)
        if not self.token_fn or not group_ids:
            return set()
        try:
            return graph_member_of(self.token_fn, str(claims.get("oid") or ""), group_ids)
        except ApiError as e:
            log.warning("group membership could not be checked (%s); roles from groups are ignored for this sign-in", e)
            return set()

    # ---- sign-in audit: who signed in, as what role, from where. Recorded in data/auth_audit.jsonl (git-ignored).
    def audit(self, event, upn, role, ip, detail="", **extra):
        row = {"time": now_iso(), "event": event, "upn": upn, "role": role, "ip": ip, "detail": detail, **extra}
        self._recent.appendleft(row)
        if not self.audit_path:
            return
        try:
            os.makedirs(os.path.dirname(self.audit_path), exist_ok=True)
            if os.path.isfile(self.audit_path) and os.path.getsize(self.audit_path) > AUDIT_MAX_BYTES:
                os.replace(self.audit_path, self.audit_path + ".1")
            with open(self.audit_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, separators=(",", ":")) + "\n")
        except OSError as e:
            log.warning("sign-in audit could not be written: %s", e)

    def _load_recent(self):
        try:
            with open(self.audit_path, encoding="utf-8") as f:
                for line in f.readlines()[-500:]:
                    try:
                        self._recent.appendleft(json.loads(line))
                    except ValueError:
                        continue
        except (OSError, TypeError):
            pass

    def _named(self, rows):
        """Refused Windows sign-ins recorded before names were looked up get the person's name now, from what was typed (shown only; the file is not changed)."""
        out = []
        for r in rows:
            m = re.search(r"typed '([^']+)'", r.get("detail") or "") if r.get("event") == "denied" and not r.get("name") else None
            who = self.describe_typed(m.group(1)) if m else {}
            out.append({**r, "name": who["name"], "upn": r.get("upn") or who["upn"], "account": m.group(1)[:64], "listed": who["role"]} if who else r)
        return out

    def recent(self, limit=200):
        return list(self._recent)[:limit]

    def _signin_rows(self):
        """Every successful sign-in in the audit files (cached until the files change)."""
        if not self.audit_path:
            return [r for r in self._recent if r.get("event") == "signin"]
        paths = [p for p in (self.audit_path + ".1", self.audit_path) if os.path.isfile(p)]
        key = tuple((p, os.path.getmtime(p), os.path.getsize(p)) for p in paths)
        if self._signin_cache and self._signin_cache[0] == key:
            return self._signin_cache[1]
        rows = []
        for p in paths:
            try:
                with open(p, encoding="utf-8") as f:
                    for line in f:
                        try:
                            r = json.loads(line)
                        except ValueError:
                            continue
                        if r.get("event") == "signin":
                            rows.append(r)
            except OSError:
                continue
        self._signin_cache = (key, rows)
        return rows

    def signin_index(self):
        """{address: {last, count, name, pcs: {PC: {last, count}}}} from the sign-in audit, for every address a person has signed in as."""
        out = {}
        for r in self._signin_rows():
            # A Windows sign-in may be recorded under the DOMAIN\\user form when the address could not be looked up, so every form it carried counts.
            for u in {_low(x) for x in [r.get("upn"), *(r.get("idents") or [])] if x}:
                e = out.setdefault(u, {"last": "", "count": 0, "name": "", "pcs": {}})
                e["count"] += 1
                e["last"] = max(e["last"], r.get("time", ""))
                e["name"] = r.get("name") or e["name"]
                if r.get("pc"):
                    p = e["pcs"].setdefault(str(r["pc"]).upper(), {"last": "", "count": 0})
                    p["count"] += 1
                    p["last"] = max(p["last"], r.get("time", ""))
        return out

    def _session_seen(self):
        """{address: last activity} for open sessions, so a person who is using Platform Manager on a kept session is never shown as never signed in."""
        out = {}
        with self._lock:
            for s in self._sessions.values():
                t = datetime.fromtimestamp(s["seen"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                for i in {_low(x) for x in [s["user"].get("upn"), *(s["user"].get("idents") or [])] if x}:
                    out[i] = max(out.get(i, ""), t)
        return out

    def people_summary(self):
        """One row per person who has signed in, newest first: {upn, name, role, first, last, count, pcs, now}. `now` is how many sessions they have open."""
        out = {}
        for r in self._signin_rows():
            u = _low(r.get("upn"))
            if not u:
                continue
            t = r.get("time", "")
            e = out.setdefault(u, {"upn": u, "name": "", "role": "", "first": t, "last": "", "count": 0, "pcs": {}, "now": 0})
            e["count"] += 1
            e["first"] = min(e["first"], t)
            if t >= e["last"]:
                e["last"], e["role"] = t, r.get("role") or e["role"]
            e["name"] = r.get("name") or e["name"]
            if r.get("pc"):
                e["pcs"][str(r["pc"]).upper()] = max(e["pcs"].get(str(r["pc"]).upper(), ""), t)
        for s in self.active_sessions():
            if _low(s.get("upn")) in out:
                out[_low(s["upn"])]["now"] += 1
        rows = [{**e, "pcs": [p for p, _ in sorted(e["pcs"].items(), key=lambda kv: kv[1], reverse=True)][:4]} for e in out.values()]
        return sorted(rows, key=lambda e: e["last"], reverse=True)

    def people_by_ip(self):
        """{address: [names]} of who signed in from each address, most recent first (at most three)."""
        seen = {}
        for r in sorted(self._signin_rows(), key=lambda r: r.get("time", ""), reverse=True):
            ip, who = r.get("ip"), r.get("name") or r.get("upn")
            if ip and who and who not in seen.setdefault(ip, []) and len(seen[ip]) < 3:
                seen[ip].append(who)
        return seen

    def workstations_for(self, *idents):
        """The PCs this person has opened Platform Manager from, newest first: [{name, last, count}]."""
        idx, pcs = self.signin_index(), {}
        for i in {_low(x) for x in idents if x}:
            for pc, v in (idx.get(i) or {}).get("pcs", {}).items():
                c = pcs.setdefault(pc, {"name": pc, "last": "", "count": 0})
                c["count"] += v["count"]
                c["last"] = max(c["last"], v["last"])
        return sorted(pcs.values(), key=lambda c: c["last"], reverse=True)

    def describe(self):
        """For the admin page: how roles are assigned (never the secret) and who is signed in now."""
        return {"enabled": True, "mode": "windows" if self.s.windows else "entra", "microsoftCode": self.code_enabled, "publicUrl": self.s.public_url, "defaultRole": self.s.default_role, "sessionHours": self.s.session_hours, "idleMinutes": self.s.idle_minutes,
                "roles": [{"role": r, "label": ROLE_LABEL[r], "summary": ROLE_SUMMARY[r], "appRole": self.s.roles[r]["appRole"],
                           "groups": len(self.s.roles[r]["groups"]), "users": len(self.s.roles[r]["users"]) + len(self.roster.entries(r)), "domains": self.s.roles[r]["domains"]} for r in ROLES],
                "sessions": self.active_sessions(), "recent": self._named(self.recent()), "people": self.people_summary()}

    # ---- sign-in attempts: refusals from one address are counted, and the address is blocked for a while after FAIL_LIMIT of them
    def throttled(self, ip):
        now = time.time()
        with self._lock:
            recent = [t for t in self._fails.get(ip, []) if now - t < FAIL_WINDOW]
            if recent:
                self._fails[ip] = recent
            else:
                self._fails.pop(ip, None)
            return len(recent) >= FAIL_LIMIT

    def note_failure(self, ip, typed="", pc=""):
        now = time.time()
        with self._lock:
            if len(self._fails) > 5000:
                self._fails.clear()
                self._who.clear()
            self._fails.setdefault(ip, []).append(now)
            if typed or pc:
                w = self._who.setdefault(ip, {"accounts": [], "pc": ""})
                if typed and typed.lower() not in [a.lower() for a in w["accounts"]]:
                    w["accounts"] = (w["accounts"] + [typed])[-4:]
                w["pc"] = pc or w["pc"]
            reached = len([t for t in self._fails[ip] if now - t < FAIL_WINDOW]) == FAIL_LIMIT
            typed_now = list(self._who.get(ip, {}).get("accounts", []))
            pc_now = self._who.get(ip, {}).get("pc", "")
        if reached:
            self.audit("blocked", "", "", ip, f"{FAIL_LIMIT} refused sign-ins in {FAIL_WINDOW // 60} minutes: this address is blocked for up to {FAIL_WINDOW // 60} minutes"
                       + (f". Typed: {', '.join(typed_now)}" if typed_now else ""), pc=pc_now)

    def describe_typed(self, typed):
        """Who a name typed at the Windows sign-in belongs to, asked of the domain controller: {name, upn, sam, role} (empty when the directory does not know it).
        `role` is the role the person is named for in the config or on the Users & roles page ("" when none). Cached for ten minutes."""
        t = str(typed or "").strip()[:100]
        if not t:
            return {}
        hit = self._typed.get(t.lower())
        if hit and time.time() - hit[0] < 600:
            return hit[1]
        if "@" in t:
            offered, key = ppm_sspi.NAME_USER_PRINCIPAL, t
        else:
            dom = os.environ.get("USERDOMAIN", "")
            offered, key = ppm_sspi.NAME_SAM_COMPATIBLE, (t if "\\" in t else (f"{dom}\\{t}" if dom else ""))
        who = {}
        if key:
            name = ppm_sspi.translate_name(key, ppm_sspi.NAME_DISPLAY, offered)
            if name:
                upn = _low(ppm_sspi.translate_name(key, ppm_sspi.NAME_USER_PRINCIPAL, offered))
                sam = _low(ppm_sspi.translate_name(key, ppm_sspi.NAME_SAM_COMPATIBLE, offered))
                role = ""
                for r in ROLES:
                    if any(i and (i in self.s.roles[r]["users"] or i in self.roster.idents(r)) for i in (upn, sam)):
                        role = r
                who = {"name": name, "upn": upn, "sam": sam, "role": role}
        if len(self._typed) > 500:
            self._typed.clear()
        self._typed[t.lower()] = (time.time(), who)
        return who

    def blocked_list(self):
        """Addresses blocked right now, with the accounts typed from them and when the block ends."""
        now, out = time.time(), []
        with self._lock:
            for ip, times in self._fails.items():
                recent = sorted(t for t in times if now - t < FAIL_WINDOW)
                if len(recent) >= FAIL_LIMIT:
                    w = self._who.get(ip, {})
                    out.append({"ip": ip, "accounts": list(w.get("accounts", [])), "pc": w.get("pc", ""), "attempts": len(recent),
                                "until": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(recent[len(recent) - FAIL_LIMIT] + FAIL_WINDOW))})
        return sorted(out, key=lambda b: b["until"], reverse=True)

    def unblock(self, actor, ip, from_ip=""):
        """Let a blocked address try again now. Administrators only; every call, allowed or not, is audited."""
        if not isinstance(actor, dict) or actor.get("role") != "admin" or not actor.get("upn"):
            self.audit("role-change-refused", (actor or {}).get("upn", ""), (actor or {}).get("role", ""), from_ip, f"not an administrator: unblock {ip}")
            raise ApiError(403, "Only an administrator can unblock an address.")
        with self._lock:
            known = ip in self._fails
            self._fails.pop(ip, None)
            who = self._who.pop(ip, {})
        if not known:
            raise ApiError(404, "That address is not blocked (the block may already have ended).")
        self.audit("unblocked", actor["upn"], actor["role"], from_ip, f"unblocked {ip}" + (f" (typed {', '.join(who['accounts'])})" if who.get("accounts") else "") + (f" from PC {who['pc']}" if who.get("pc") else ""), target=ip)
        return {"unblocked": ip}

    # ---- the roster on the Users & roles page
    def holds(self, upn, mail=""):
        """{role: 'config' | 'added' | 'domain'} for the roles this person has by name, by being added on the page, or by the account-domain rule."""
        out = {}
        idents = [i for i in (_low(upn), _low(mail)) if i]
        for r in ROLES:
            cfg = self.s.roles[r]
            if any(i in cfg["users"] for i in idents):
                out[r] = "config"
            elif any(self.roster.has(r, i) for i in idents):
                out[r] = "added"
            elif any("#ext#" not in i and i not in cfg["excludeUsers"] and any(i.endswith("@" + d) for d in cfg["domains"]) for i in idents):
                out[r] = "domain"
        return out

    def roster_view(self, name_of=lambda upn: ""):
        roles, idx, live = [], self.signin_index(), self._session_seen()
        last = lambda idents: max([idx[i]["last"] for i in idents if i in idx] + [live[i] for i in idents if i in live], default="")  # noqa: E731
        for r in ROLES:
            cfg = self.s.roles[r]
            members = [{"upn": u, "name": name_of(u), "source": "config", "addedBy": "", "addedAt": "", "removable": False, "lastSignIn": last([u])} for u in cfg["users"]]
            members += [{"upn": e["upn"], "name": e["name"] or name_of(e["upn"]), "source": "added", "addedBy": e["addedBy"], "addedAt": e["addedAt"], "removable": r != "admin",
                         "lastSignIn": last([_low(e["upn"]), _low(e["mail"]), *e.get("also", [])])} for e in self.roster.entries(r)]
            roles.append({"role": r, "label": ROLE_LABEL[r], "summary": ROLE_SUMMARY[r], "appRole": cfg["appRole"], "groups": len(cfg["groups"]), "domains": cfg["domains"],
                          "excluded": len(cfg["excludeUsers"]), "members": members, "canRemove": r != "admin"})
        return {"roles": roles, "defaultRole": self.s.default_role}

    def ensure_listed(self, person, actor_upn, reason, ip=""):
        """Make sure someone who must be able to sign in is named in a role. A person already named in any role (in the config or added on the page) is left as they are;
        anyone else is listed as a User, which is also what lets the server's access sync allow their Windows sign-in. Returns True when they were added."""
        upn = _low(person.get("upn"))
        if not upn:
            return False
        have = self.holds(upn, person.get("mail", ""))
        if any(src in ("config", "added") for src in have.values()):
            return False
        self.roster.add("user", upn, person.get("mail", ""), person.get("name", ""), f"{reason} ({_low(actor_upn)})"[:200], person.get("also"))
        names = [n for n in dict.fromkeys([upn, _low(person.get("mail")), *[_low(x) for x in person.get("also") or []]]) if n]
        self.refresh_sessions(set(names))
        self.audit("role-added", _low(actor_upn), "user", ip, f"listed {upn} ({person.get('name', '')}) as User: {reason}", target=upn)
        return True

    def require_admin(self, actor, ip, what):
        if not isinstance(actor, dict) or actor.get("role") != "admin" or not actor.get("upn"):
            self.audit("role-change-refused", (actor or {}).get("upn", ""), (actor or {}).get("role", ""), ip, f"not an administrator: {what}")
            raise ApiError(403, "Only an administrator can change who has a role.")

    def add_member(self, actor, role, person, ip=""):
        """Give `person` ({upn, mail, name}, already checked against the directory) a role. Every call, allowed or not, is audited."""
        self.require_admin(actor, ip, f"add {person.get('upn')} to {role}")
        if role not in ROLES:
            raise ApiError(400, "Choose User, Contracts user or Admin.")
        have = self.holds(person["upn"], person.get("mail", ""))
        if role in have:
            raise ApiError(409, f"{person.get('name') or person['upn']} already has the {ROLE_LABEL[role]} role.")
        self.roster.add(role, person["upn"], person.get("mail", ""), person.get("name", ""), actor["upn"], person.get("also"))
        names = [n for n in dict.fromkeys([_low(person["upn"]), _low(person.get("mail")), *[_low(x) for x in person.get("also") or []]]) if n]
        refreshed = self.refresh_sessions(set(names))
        self.audit("role-added", actor["upn"], role, ip, f"added {person['upn']} ({person.get('name', '')}) as {ROLE_LABEL[role]}" + (f"; {refreshed} open session(s) updated" if refreshed else ""),
                   target=_low(person["upn"]))
        return {"added": True, "role": role, "name": person.get("name", ""), "signInNames": names, "saved": True}

    def remove_member(self, actor, role, upn, ip=""):
        """Take away a role that was added on the page. Admins are never removed here; people named in the config are changed in the config file."""
        self.require_admin(actor, ip, f"remove {upn} from {role}")
        if role not in ROLES:
            raise ApiError(400, "Choose User, Contracts user or Admin.")
        if role == "admin":
            self.audit("role-change-refused", actor["upn"], role, ip, f"tried to remove {upn} from Admin: administrators cannot be removed from this page", target=_low(upn))
            raise ApiError(403, "Administrators cannot be removed here. Removing one means changing the configuration file on the server.")
        gone = self.roster.remove(role, upn)
        if not gone:
            if _low(upn) in self.s.roles[role]["users"]:
                raise ApiError(409, "This person is named in the configuration file, which only the server owner changes.")
            raise ApiError(404, "That person was not added to this role from this page.")
        refreshed = self.refresh_sessions({_low(gone["upn"]), _low(gone["mail"]), *gone.get("also", [])})
        self.audit("role-removed", actor["upn"], role, ip, f"removed {gone['upn']} ({gone['name']}) from {ROLE_LABEL[role]}" + (f"; {refreshed} open session(s) updated" if refreshed else ""), target=_low(gone["upn"]))
        return {"removed": True, "role": role}

    def refresh_sessions(self, idents):
        """After a roster change, bring the open sessions of those people in line at once (Windows sign-in only: a role from Entra is only known at sign-in)."""
        idents = {i for i in idents if i}
        if not self.s.windows or not idents:
            return 0
        with self._lock:
            sessions = list(self._sessions.items())
        changed = 0
        for sid, s in sessions:
            known = {_low(i) for i in s["user"].get("idents") or [s["user"]["upn"]]}
            if not known & idents:
                continue
            role, how = self._best([self.role_for({}, i) for i in known])
            with self._lock:
                if role is None:
                    self._sessions.pop(sid, None)
                    changed += 1
                elif role != s["user"].get("role"):
                    s["user"]["role"], s["user"]["how"] = role, f"Windows sign-in, {how}"
                    changed += 1
        if changed:
            self._persist(force=True)
        return changed


def make(cfg, data_dir, env_get=os.environ.get, token_fn=None, config_path=None):
    """(Sso or None, error). None with no error means SSO is off; None with an error means it is on but cannot work, so the server must not start open."""
    settings = Settings(cfg, env_get)
    if not settings.enabled:
        return None, None
    problem = settings.validate()
    if problem:
        return None, problem
    try:
        return Sso(settings, data_dir, token_fn, config_path=config_path), None
    except ppm_sspi.SspiError as e:
        return None, str(e)
