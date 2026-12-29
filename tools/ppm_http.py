"""HTTP and OAuth helpers for PowerPlatform Manager (commercial Microsoft 365 cloud only). Python 3.9+ stdlib only.

Secrets stay in process memory. Tokens, secrets and refresh tokens are never logged or returned by the API.
"""
import base64
import gzip
import json
import logging
import math
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from http.client import HTTPException as HttpException  # not `import http.client`: this module's http() function would shadow it

log = logging.getLogger("ppm.http")
SLEEP = time.sleep  # patched in tests
STATS = {"throttled": 0}  # HTTP 429 responses seen, so a long read can say how often Microsoft slowed it down


class Hold:
    """A cool-down shared by the requests of one read: when one is throttled, all of them wait, instead of retrying into the same limit."""
    until = 0.0

UA = "PowerPlatformManager/1.0"

# Python 3.13+ rejects some corporate TLS-inspection CA certificates that lack an Authority Key Identifier.
# Only the strict-X.509 flag is cleared: chain, hostname and expiry checks against the system store stay on.
SSL_CONTEXT = ssl.create_default_context()
SSL_CONTEXT.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
GUID_RE = re.compile(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")

LOGIN = "https://login.microsoftonline.com"
HOSTS = {
    "graph": "https://graph.microsoft.com",
    "bap": "https://api.bap.microsoft.com",
    "ppapi": "https://api.powerplatform.com",
    "powerapps": "https://api.powerapps.com",
    "flow": "https://api.flow.microsoft.com",
    "powerbi": "https://api.powerbi.com",
    "fabric": "https://api.fabric.microsoft.com",
    "o365": "https://manage.office.com",
    "arm": "https://management.azure.com",
    "dfs_suffix": "dfs.core.windows.net",
}
SCOPES = {
    "graph": "https://graph.microsoft.com/.default",
    "bap": "https://service.powerapps.com/.default",
    "ppapi": "https://api.powerplatform.com/.default",
    "powerapps": "https://service.powerapps.com/.default",
    "flow": "https://service.flow.microsoft.com/.default",
    "powerbi": "https://analysis.windows.net/powerbi/api/.default",
    "fabric": "https://api.fabric.microsoft.com/.default",
    "o365": "https://manage.office.com/.default",
    "arm": "https://management.azure.com/.default",
    "storage": "https://storage.azure.com/.default",
    "purview": "https://purview.azure.com/.default",
}


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _error_text(body, status):
    text = ""
    try:
        j = json.loads(body)
        err = j.get("error", j)
        if isinstance(err, dict):
            text = f"{err.get('code', '')}: {err.get('message', '')}".strip(": ")
        elif isinstance(err, str):
            text = f"{err}: {j.get('error_description', '')}".strip(": ")
    except (ValueError, AttributeError):
        pass
    if not text:
        text = body.decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else str(body)
    text = re.sub(r"\s+", " ", text).strip()[:300]
    return f"HTTP {status}: {text}" if text else f"HTTP {status}"


def http(method, url, token=None, data=None, headers=None, timeout=60, retries=4, hold=None, compress=False):
    """Returns (status, body_bytes, response_headers). Retries 429/5xx honouring Retry-After. A shared `hold` makes every request that uses it wait out one request's 429. `compress` asks for gzip, which shrinks big JSON downloads several times over."""
    if not url.lower().startswith("https://"):
        raise ApiError(0, "refusing non-HTTPS URL")
    hdrs = {"Accept": "application/json", "User-Agent": UA}
    if token:
        hdrs["Authorization"] = "Bearer " + token
    if headers:
        hdrs.update(headers)
    if compress:
        hdrs["Accept-Encoding"] = "gzip"
    if isinstance(data, (dict, list)):
        data = json.dumps(data).encode()
        hdrs.setdefault("Content-Type", "application/json")
    elif isinstance(data, str):
        data = data.encode()
    for attempt in range(retries + 1):
        if hold and hold.until - time.time() > 0:
            SLEEP(math.ceil(min(hold.until - time.time(), 60)))
        req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CONTEXT) as r:
                body = r.read()
                if "gzip" in str(r.headers.get("Content-Encoding", "")).lower():
                    body = gzip.decompress(body)
                return r.status, body, r.headers
        except urllib.error.HTTPError as e:
            body = e.read()
            if e.code == 429:
                STATS["throttled"] += 1
            if e.code in (429, 502, 503, 504) and attempt < retries:
                try:
                    wait = int(e.headers.get("Retry-After", ""))
                except ValueError:
                    wait = 2 ** attempt
                wait = min(max(wait, 1), 60)
                if hold and e.code == 429:
                    hold.until = max(hold.until, time.time() + wait)
                SLEEP(wait)
                continue
            raise ApiError(e.code, _error_text(body, e.code)) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            if isinstance(getattr(e, "reason", None), ssl.SSLCertVerificationError):
                raise ApiError(0, f"TLS certificate verification failed: {e.reason}") from None
            if attempt < retries:
                SLEEP(2 ** attempt)
                continue
            raise ApiError(0, f"network error: {getattr(e, 'reason', e)}") from None
        except (HttpException, EOFError, zlib.error) as e:
            # A response cut off part-way (IncompleteRead, a dropped connection, a half-sent gzip body) is not an OSError, so it used to escape as a crash.
            if attempt < retries:
                SLEEP(2 ** attempt)
                continue
            raise ApiError(0, f"network error: the response was cut off ({type(e).__name__})") from None


def get_json(url, token=None, **kw):
    _, body, _ = http("GET", url, token, **kw)
    return json.loads(body) if body else {}


def post_json(url, token, payload, **kw):
    _, body, _ = http("POST", url, token, data=payload, **kw)
    return json.loads(body) if body else {}


def paged(url, token, limit=None, **kw):
    """Yield items across '@odata.nextLink' / 'nextLink' pages of a {'value': [...]} response."""
    n = 0
    while url:
        j = get_json(url, token, **kw)
        items = j.get("value") if isinstance(j, dict) else j
        for it in items or []:
            yield it
            n += 1
            if limit and n >= limit:
                return
        url = j.get("@odata.nextLink") or j.get("nextLink") if isinstance(j, dict) else None


def dig(obj, path, default=None):
    for part in path.split("."):
        if isinstance(obj, dict) and part in obj:
            obj = obj[part]
        else:
            return default
    return obj if obj is not None else default


def _jwt_claims(tok):
    try:
        payload = tok.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError):
        return {}


class Auth:
    """Client-credentials ('secret') or delegated device-code ('delegated') sign-in for one tenant."""

    def __init__(self, tenant_cfg, env_get):
        self.tenant_id = tenant_cfg.get("tenantId", "")
        self.client_id = tenant_cfg.get("clientId", "")
        self.mode = tenant_cfg.get("auth", "secret")
        self.secret = env_get(tenant_cfg.get("secretEnv", "PPM_CLIENT_SECRET")) if self.mode == "secret" else None
        self.lock = threading.Lock()
        self.cache = {}
        self.refresh_token = None
        self.user = None
        self.device = None  # pending device-code state, safe subset only

    def validate(self):
        if not GUID_RE.match(self.tenant_id or "") or not GUID_RE.match(self.client_id or ""):
            return "tenantId and clientId must be GUIDs"
        if self.mode not in ("secret", "delegated"):
            return "auth must be 'secret' or 'delegated'"
        if self.mode == "secret" and not self.secret:
            return "client secret environment variable is not set"
        return None

    @property
    def signed_in(self):
        return self.mode == "secret" or bool(self.refresh_token)

    def _token_url(self):
        return f"{LOGIN}/{self.tenant_id}/oauth2/v2.0/token"

    def _form(self, url, fields):
        _, body, _ = http("POST", url, data=urllib.parse.urlencode(fields),
                          headers={"Content-Type": "application/x-www-form-urlencoded"})
        return json.loads(body)

    def token(self, scope):
        with self.lock:
            hit = self.cache.get(scope)
            if hit and hit[1] - 120 > time.time():
                return hit[0]
            if self.mode == "secret":
                j = self._form(self._token_url(), {"grant_type": "client_credentials", "client_id": self.client_id,
                                                   "client_secret": self.secret, "scope": scope})
            else:
                if not self.refresh_token:
                    raise ApiError(401, "Not signed in. Use Sign in on the Data sources page.")
                j = self._form(self._token_url(), {"grant_type": "refresh_token", "client_id": self.client_id,
                                                   "refresh_token": self.refresh_token, "scope": scope})
                self.refresh_token = j.get("refresh_token", self.refresh_token)
            tok = j["access_token"]
            self.cache[scope] = (tok, time.time() + int(j.get("expires_in", 3600)))
            return tok

    def start_device(self):
        if self.mode != "delegated":
            raise ApiError(400, "Device sign-in is only used when auth is 'delegated'.")
        j = self._form(f"{LOGIN}/{self.tenant_id}/oauth2/v2.0/devicecode",
                       {"client_id": self.client_id, "scope": "openid profile offline_access " + SCOPES["graph"]})
        self.device = {"userCode": j["user_code"], "verificationUri": j["verification_uri"],
                       "expiresAt": time.time() + int(j["expires_in"]), "state": "pending", "error": None}
        threading.Thread(target=self._poll, args=(j["device_code"], int(j.get("interval", 5))), daemon=True).start()
        return self.device_state()

    def _poll(self, device_code, interval):
        while time.time() < self.device["expiresAt"]:
            SLEEP(interval)
            try:
                j = self._form(self._token_url(), {"grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                                                   "client_id": self.client_id, "device_code": device_code})
            except ApiError as e:
                msg = str(e)
                if "authorization_pending" in msg:
                    continue
                if "slow_down" in msg:
                    interval += 5
                    continue
                self.device.update(state="error", error=msg)
                return
            with self.lock:
                self.refresh_token = j.get("refresh_token")
                self.cache[SCOPES["graph"]] = (j["access_token"], time.time() + int(j.get("expires_in", 3600)))
                claims = _jwt_claims(j.get("id_token", ""))
                self.user = claims.get("preferred_username") or claims.get("name")
            self.device.update(state="done")
            return
        self.device.update(state="error", error="Sign-in code expired.")

    def device_state(self):
        d = self.device
        if not d:
            return {"state": "none"}
        out = {"state": d["state"], "error": d["error"]}
        if d["state"] == "pending":
            out.update(userCode=d["userCode"], verificationUri=d["verificationUri"])
        return out
