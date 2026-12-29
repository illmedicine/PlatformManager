"""A local copy of the Microsoft Learn procedures the builder agents need, kept current by reading Microsoft's own public documentation server.

Source: the Microsoft Learn MCP Server (https://learn.microsoft.com/api/mcp), which Microsoft offers free and without sign-in for AI agents (Microsoft Learn Terms of Use apply).
It is asked two things only: to search for a topic phrase written here or typed by an administrator, and to fetch a Learn article by address. No tenant data, no person's
request and no page text ever goes to it, so the only thing that leaves this server is a list of public documentation topics. Learn refreshes its own index daily, so
each page here is read again once it is `maxAgeDays` old, and a daily sync reads again what has aged.

What is kept (data/learn/library.json): for each article its address, title, product, the date it was read, and its text with images and links removed. Articles are cut into
sections by heading and found by word match (BM25) against the request and the current screen, so an agent is given the three or so passages that fit, as reference material
and never as instructions. Screenshots are not kept: Learn's step text describes the controls by name, which is what the agents act on.
"""
import hashlib
import html
import json
import math
import os
import re
import threading
import time
import urllib.parse
from collections import Counter
from datetime import datetime, timezone

from ppm_http import ApiError, http

ENDPOINT = "https://learn.microsoft.com/api/mcp"
UA = "PlatformManager-LearnSync/1.0 (internal documentation cache)"
DEFAULTS = {"enabled": True, "maxPages": 700, "maxAgeDays": 7, "maxFetch": 500, "pauseSeconds": 0.3}
LICENCE = "Microsoft Learn content is (c) Microsoft; it is read through Microsoft's Learn MCP Server under the Microsoft Learn Terms of Use and shown to agents with its source address."
PAGE_MAX = 40_000
CHUNK_MAX = 1000
MAX_TOPICS = 400

# key: (label, path prefixes on learn.microsoft.com, path fragments that mean developer or legacy material)
PRODUCTS = {
    "power-automate": ("Power Automate", ("power-automate/",), ("/desktop-flows/actions-reference", "/developer", "/guidance/")),
    "power-apps": ("Power Apps", ("power-apps/maker/",), ("/developer",)),
    "power-platform": ("Power Platform admin and Dataverse", ("power-platform/admin/", "power-platform/alm/"), ()),
    "sharepoint": ("SharePoint", ("sharepoint/",), ("/dev/", "/spfx/", "/sp-add-ins/", "/general-development/")),
    "power-bi": ("Power BI", ("power-bi/",), ("/developer/", "/embedded/")),
    "m365-admin": ("Microsoft 365 admin center", ("microsoft-365/admin/",), ()),
    "entra": ("Microsoft Entra", ("entra/identity/", "entra/id-governance/"), ("/saas-apps/", "/develop/")),
    "exchange": ("Exchange Online", ("exchange/recipients-in-exchange-online/", "exchange/mail-flow-best-practices/", "exchange/clients-and-mobile-in-exchange-online/"), ()),
    "teams": ("Microsoft Teams", ("microsoftteams/",), ("/platform/", "/direct-routing", "/location-based-routing")),
    "copilot-studio": ("Copilot Studio", ("microsoft-copilot-studio/",), ("/developer",)),
    "m365-copilot": ("Microsoft 365 Copilot", ("copilot/microsoft-365/", "microsoft-365-copilot/"), ("/extensibility/",)),
    "onedrive": ("OneDrive", ("onedrive/",), ("/developer",)),
}

# What to look up, as plain task phrases. Each phrase is a Learn search; the best articles it finds are kept.
TOPICS = {
    "power-automate": ["create a cloud flow in Power Automate", "add an action to a flow", "use dynamic content and expressions in a flow", "add a condition to a flow",
                       "apply to each loop in a flow", "create an instant cloud flow with a button trigger", "create a scheduled flow with recurrence trigger",
                       "configure run after to handle failures in a flow", "create an approval flow", "send an email from a flow", "trigger a flow when a SharePoint item is created",
                       "use variables in a flow", "troubleshoot a failed flow run", "share a flow and add co-owners", "use the SharePoint connector in Power Automate",
                       "post a message in Teams from a flow", "use the flow checker and test a flow", "manage connections in Power Automate", "child flows and solutions in Power Automate"],
    "power-apps": ["create a canvas app from scratch", "add a form to a canvas app", "connect a canvas app to SharePoint", "use Patch function in canvas app", "add a gallery to a canvas app",
                   "Power Fx formulas for canvas apps", "publish and share a canvas app", "create a model-driven app", "use the formula bar in Power Apps Studio", "variables in canvas apps",
                   "add data source to canvas app", "delegation in canvas apps", "Navigate between screens in a canvas app", "submit a form SubmitForm", "create a component in Power Apps"],
    "power-platform": ["create a Dataverse table", "add a column to a Dataverse table", "create a relationship between Dataverse tables", "create a solution in Power Apps", "create a business rule in Dataverse",
                       "create a security role in Power Platform", "create an environment in Power Platform admin center", "data loss prevention policies in Power Platform", "export and import a solution",
                       "assign security roles to users in an environment", "Dataverse forms and views"],
    "sharepoint": ["create a site in SharePoint admin center", "manage sites in the SharePoint admin center", "external sharing settings in SharePoint", "site permissions and groups in SharePoint",
                   "create a SharePoint site template", "hub sites in SharePoint", "manage site storage limits", "restore a deleted SharePoint site", "SharePoint admin center settings",
                   "modern site pages in SharePoint", "SharePoint lists and libraries settings", "SharePoint site lifecycle management", "SharePoint sharing and permissions overview", "change a SharePoint site address"],
    "power-bi": ["create a report in the Power BI service", "create a Power BI workspace", "publish a report from Power BI Desktop", "schedule data refresh in Power BI", "create a measure with DAX in Power BI",
                 "add a visual to a Power BI report", "create a dashboard in the Power BI service", "share a Power BI report", "row-level security in Power BI", "Power BI gateway configure",
                 "create a Power BI app", "Power BI workspace roles and permissions", "build a report in the Power BI service from a dataset", "Power BI slicers and filters", "Power BI paginated reports create"],
    "m365-admin": ["add users in the Microsoft 365 admin center", "assign licenses to users in Microsoft 365", "create a Microsoft 365 group", "create a shared mailbox", "reset a user password in the admin center",
                   "assign admin roles in Microsoft 365", "set up a custom domain in Microsoft 365", "delete a user and restore a deleted user", "manage Microsoft 365 groups", "create a distribution list",
                   "view usage reports in the Microsoft 365 admin center", "manage guest users", "set up multifactor authentication for users", "add and manage domains in Microsoft 365", "bulk add users with a CSV file"],
    "entra": ["create a user in Microsoft Entra", "create a group in Microsoft Entra ID", "create a Conditional Access policy", "register an application in Microsoft Entra", "grant admin consent to an application",
              "assign Microsoft Entra roles", "Privileged Identity Management activate roles", "configure self-service password reset", "view sign-in logs in Microsoft Entra", "invite external users B2B",
              "dynamic membership rules for groups", "manage enterprise applications and assign users", "add a client secret to an app registration", "set up access reviews"],
    "exchange": ["create a shared mailbox in Exchange Online", "manage mailbox permissions in Exchange Online", "create a mail flow rule transport rule", "create a distribution group in Exchange Online",
                 "set up mailbox forwarding", "create an equipment or room mailbox", "manage mail contacts", "configure anti-spam policies"],
    "teams": ["create a team in Microsoft Teams admin center", "manage teams policies", "manage channels in Teams", "create a private channel", "assign Teams policies to users", "manage Teams apps permission policies",
              "Teams meeting policies configure", "manage guest access in Teams", "create a team from a group", "Teams admin center manage users"],
    "copilot-studio": ["create an agent in Copilot Studio", "add knowledge sources to a Copilot Studio agent", "create a topic in Copilot Studio", "add a tool to a Copilot Studio agent", "publish a Copilot Studio agent",
                       "test your agent in Copilot Studio", "author topic trigger phrases", "use variables in Copilot Studio topics", "Copilot Studio authentication settings", "add a Power Automate flow to a Copilot Studio agent"],
    "m365-copilot": ["Microsoft 365 Copilot admin settings", "assign Microsoft 365 Copilot licenses", "build agents with Microsoft 365 Copilot Agent Builder", "Copilot data security and permissions overview"],
    "onedrive": ["share files and folders in OneDrive admin", "OneDrive sync settings for admins", "restore a OneDrive", "manage OneDrive storage limits for users"],
}

# Which products each agent may draw on.
FOR_AGENT = {"flowbrowser": None,  # None: every product
             "flowbuilder": ("power-automate", "power-platform"), "m365": ("m365-admin", "entra", "exchange", "teams", "onedrive", "m365-copilot"),
             "sharepoint": ("sharepoint",), "powerbi": ("power-bi",), "dynamics": ("power-platform", "power-apps"), "copilot": ("copilot-studio", "m365-copilot")}

_STOP = frozenset("a an and are as at be by for from has have how in is it its of on or that the this to was what when where which with you your into can use using".split())
_WORD = re.compile(r"[a-z0-9][a-z0-9.+#-]{1,}")


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def tokens(text):
    return [t for t in _WORD.findall(str(text).lower()) if t not in _STOP]


def norm(url):
    """The article address without locale, query and fragment, or None for anything that is not a Microsoft Learn page."""
    try:
        u = urllib.parse.urlsplit(str(url))
    except ValueError:
        return None
    if u.scheme != "https" or u.netloc.lower() != "learn.microsoft.com":
        return None
    path = re.sub(r"^/[a-z]{2}-[a-z]{2}(?=/)", "", u.path).rstrip("/")
    return "https://learn.microsoft.com" + path if path else None


def product_of(url):
    path = urllib.parse.urlsplit(url).path.lstrip("/")
    for key, (_, prefixes, skip) in PRODUCTS.items():
        if any(path.startswith(p) for p in prefixes) and not any(s in "/" + path for s in skip):
            return key
    return None


def clean(md):
    """Learn markdown as plain reading text: no images, links keep their words, include markers and tab links removed."""
    out = []
    for line in str(md).replace("\r", "").split("\n"):
        s = line.rstrip()
        if re.match(r"^\s*(:::|\[!INCLUDE|\[\!VIDEO|!\[)", s) or re.match(r"^\s*>?\s*\[!(?:NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*$", s, re.I):
            continue
        s = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", s)
        s = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", s)
        s = re.sub(r"<[^>]+>", "", s)
        out.append(s)
    text = "\n".join(out)
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:PAGE_MAX]


def _sentences(text, size):
    if len(text) <= size:
        return [text]
    out, cur = [], ""
    for s in re.split(r"(?<=[.!?:])\s+", text):
        while len(s) > size:
            if cur:
                out.append(cur)
                cur = ""
            out.append(s[:size])
            s = s[size:]
        if cur and len(cur) + len(s) + 1 > size:
            out.append(cur)
            cur = ""
        cur = f"{cur} {s}".strip()
    if cur:
        out.append(cur)
    return out


def chunk_page(page):
    """[(heading, text)] for one article: a section per heading, long sections split at sentence ends."""
    title, body = page.get("title", ""), html.unescape(page.get("text", ""))
    sections, head, buf = [], title, []
    for line in body.split("\n"):
        m = re.match(r"^(#{1,4})\s+(.*)$", line)
        if m:
            if buf:
                sections.append((head, " ".join(buf)))
            head, buf = (m.group(2).strip() or title), []
        elif line.strip():
            buf.append(line.strip())
    if buf:
        sections.append((head, " ".join(buf)))
    out = []
    for head, text in sections:
        for i, piece in enumerate(_sentences(text, CHUNK_MAX)):
            if len(piece) >= 60:
                out.append((head if i == 0 else f"{head} (continued)", piece))
    return out


class Mcp:
    """A minimal client for Microsoft's Learn MCP Server (JSON-RPC over streamable HTTP; the answers arrive as server-sent events)."""

    def __init__(self, pause=0.3, post=None):
        self.sid, self.n, self.pause, self.post = None, 0, pause, post or self._post

    @staticmethod
    def _post(body, headers):
        _, raw, hdr = http("POST", ENDPOINT, data=body, headers=headers, retries=2, timeout=90)
        return (raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)), {str(k).lower(): v for k, v in (hdr or {}).items()}

    @staticmethod
    def parse(text):
        for line in text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:].strip())
        return json.loads(text)

    def _rpc(self, method, params=None, notify=False):
        self.n += 1
        body = {"jsonrpc": "2.0", "method": method}
        if not notify:
            body["id"] = self.n
        if params is not None:
            body["params"] = params
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json", "User-Agent": UA}
        if self.sid:
            headers["Mcp-Session-Id"] = self.sid
        time.sleep(self.pause)
        text, hdr = self.post(body, headers)
        self.sid = hdr.get("mcp-session-id") or self.sid
        if notify or not text.strip():
            return {}
        try:
            msg = self.parse(text)
        except ValueError:
            raise ApiError(502, "Microsoft Learn answered in a form that was not understood.") from None
        if msg.get("error"):
            raise ApiError(502, "Microsoft Learn refused the request: " + str(msg["error"].get("message", ""))[:160])
        return msg.get("result") or {}

    def open(self):
        self.sid = None
        self._rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "platform-manager", "version": "1.0"}})
        self._rpc("notifications/initialized", notify=True)

    def call(self, tool, args):
        if self.sid is None:
            self.open()
        res = self._rpc("tools/call", {"name": tool, "arguments": args})
        if res.get("isError"):
            raise ApiError(502, "Microsoft Learn could not do that: " + "".join(c.get("text", "") for c in res.get("content", []))[:160])
        return res

    def search(self, query):
        res = self.call("microsoft_docs_search", {"query": query})
        items = (res.get("structuredContent") or {}).get("results") or []
        return [{"title": str(i.get("title") or ""), "url": str(i.get("contentUrl") or ""), "content": str(i.get("content") or "")} for i in items if isinstance(i, dict)]

    def fetch(self, url):
        res = self.call("microsoft_docs_fetch", {"url": url})
        return "".join(c.get("text", "") for c in res.get("content", []) if isinstance(c, dict))


class Library:
    def __init__(self, data_dir, cfg=None):
        self.dir = os.path.join(data_dir, "learn") if data_dir else None
        self.cfg = cfg or {}
        self.lock, self.run_lock = threading.Lock(), threading.Lock()
        self.pages, self.extra_topics, self.known = {}, {}, {}
        self.updated, self.last_run = "", {}
        self.progress = {"running": False, "step": "", "done": 0, "total": 0}
        self._index = None
        self._load()

    @property
    def pol(self):
        return {**DEFAULTS, **(self.cfg.get("learn") or {})}

    @property
    def enabled(self):
        return bool(self.pol["enabled"])

    # -- storage
    def _path(self):
        return os.path.join(self.dir, "library.json") if self.dir else None

    def _load(self):
        p = self._path()
        try:
            with open(p, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, TypeError, ValueError):
            return
        self.pages = {u: v for u, v in (d.get("pages") or {}).items() if isinstance(v, dict) and v.get("text")}
        self.extra_topics = {k: [str(q) for q in v][:100] for k, v in (d.get("topics") or {}).items() if k in PRODUCTS and isinstance(v, list)}
        self.known = {u: v for u, v in (d.get("known") or {}).items() if isinstance(v, str)}
        self.updated, self.last_run = d.get("updated", ""), d.get("lastRun") or {}

    def _save(self):
        p = self._path()
        if not p:
            return
        os.makedirs(self.dir, exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "updated": self.updated, "lastRun": self.last_run, "topics": self.extra_topics, "known": self.known, "pages": self.pages}, fh, separators=(",", ":"))
        os.replace(tmp, p)

    # -- topics
    def topics(self):
        out = {k: list(v) for k, v in TOPICS.items()}
        for k, qs in self.extra_topics.items():
            out.setdefault(k, []).extend(q for q in qs if q not in out[k])
        return out

    def add_topic(self, product, query):
        query = re.sub(r"\s+", " ", str(query or "")).strip()
        if product not in PRODUCTS:
            raise ApiError(400, "Choose a product from the list.")
        if not 4 <= len(query) <= 120:
            raise ApiError(400, "Describe the topic in 4 to 120 characters, for example: create a calculated column in a SharePoint list.")
        with self.lock:
            if sum(len(v) for v in self.extra_topics.values()) >= MAX_TOPICS:
                raise ApiError(409, "That is the most topics that can be added. Remove some first.")
            if query in self.topics().get(product, []):
                raise ApiError(409, "That topic is already looked up.")
            self.extra_topics.setdefault(product, []).append(query)
            self._save()
        return {"added": True}

    def remove_topic(self, product, query):
        with self.lock:
            if query not in self.extra_topics.get(product, []):
                raise ApiError(404, "That topic was not added by an administrator, so it cannot be removed here.")
            self.extra_topics[product].remove(query)
            self._save()
        return {"removed": True}

    # -- reading Learn
    def refresh(self, mcp=None, force=False):
        """Find the articles the topics point to and read the new or aged ones. One run at a time; raises 409 when another is running."""
        if not self.run_lock.acquire(blocking=False):
            raise ApiError(409, "The documentation library is already being updated.")
        started, errors = time.time(), []
        pol = self.pol
        try:
            self.progress = {"running": True, "step": "Finding articles", "done": 0, "total": 0}
            mcp = mcp or Mcp(float(pol["pauseSeconds"]))
            topics = self.topics()
            queries = [(p, q) for p, qs in topics.items() for q in qs]
            self.progress["total"] = len(queries)
            found = {}
            for i, (product, q) in enumerate(queries, 1):
                self.progress.update(done=i, step=f"Finding articles: {q}")
                try:
                    for r in mcp.search(q):
                        u = norm(r["url"])
                        if u and product_of(u):
                            found.setdefault(u, r["title"])
                except ApiError as e:
                    errors.append(f"{q}: {e}")
                    if len(errors) >= 8 and not found:
                        raise ApiError(502, "Microsoft Learn is not answering: " + errors[0]) from None
            with self.lock:
                self.known.update({u: t for u, t in found.items()})
            age = float(pol["maxAgeDays"]) * 86400
            now = time.time()
            todo = [u for u in self.known if u not in self.pages]
            todo += sorted((u for u in self.pages if force or now - self.pages[u].get("ts", 0) > age), key=lambda u: self.pages[u].get("ts", 0))
            room = max(0, int(pol["maxPages"]) - len(self.pages))
            todo = [u for u in todo if u in self.pages or room > 0][:int(pol["maxFetch"])]
            self.progress.update(step="Reading articles", done=0, total=len(todo))
            new = changed = 0
            for i, u in enumerate(todo, 1):
                self.progress.update(done=i, step=f"Reading: {self.known.get(u) or u}")
                if u not in self.pages and len(self.pages) >= int(pol["maxPages"]):
                    continue
                try:
                    text = clean(mcp.fetch(u))
                except ApiError as e:
                    errors.append(f"{u}: {e}")
                    continue
                if len(text) < 300:
                    continue
                h = hashlib.sha1(text.encode()).hexdigest()
                old = self.pages.get(u)
                title = (re.match(r"^#\s+(.+)$", text, re.M) or [None, self.known.get(u) or u])[1].strip()
                with self.lock:
                    if not old:
                        new += 1
                    elif old.get("hash") != h:
                        changed += 1
                    self.pages[u] = {"title": title, "product": product_of(u), "text": text, "hash": h, "ts": time.time(), "read": now_iso()}
                    self._index = None
                if i % 40 == 0:
                    with self.lock:
                        self._save()
            with self.lock:
                self.updated = now_iso()
                self.last_run = {"at": self.updated, "seconds": int(time.time() - started), "new": new, "changed": changed, "pages": len(self.pages), "errors": errors[:5], "errorCount": len(errors)}
                self._save()
            return self.last_run
        finally:
            self.progress = {"running": False, "step": "", "done": 0, "total": 0}
            self.run_lock.release()

    # -- finding passages
    def _build(self):
        chunks, df, post = [], Counter(), {}
        for url, page in self.pages.items():
            for head, text in chunk_page(page):
                words = tokens(f"{page['title']} {head} {head} {text}")
                if not words:
                    continue
                i = len(chunks)
                chunks.append({"url": url, "title": page["title"], "heading": head, "text": text, "product": page["product"], "len": len(words)})
                for w, c in Counter(words).items():
                    df[w] += 1
                    post.setdefault(w, []).append((i, c))
        avg = (sum(c["len"] for c in chunks) / len(chunks)) if chunks else 1
        return {"chunks": chunks, "df": df, "post": post, "avg": avg}

    def index(self):
        with self.lock:
            if self._index is None:
                self._index = self._build()
            return self._index

    def search(self, query, products=None, k=3):
        """The k best passages for the request: [{title, url, heading, text, product, score}], BM25 over every kept article of the allowed products."""
        q = set(tokens(query))
        if not q or not self.pages:
            return []
        ix = self.index()
        n, scores = len(ix["chunks"]), {}
        for w in q:
            d = ix["df"].get(w)
            if not d:
                continue
            idf = math.log(1 + (n - d + .5) / (d + .5))
            for i, tf in ix["post"][w]:
                c = ix["chunks"][i]
                if products is not None and c["product"] not in products:
                    continue
                scores[i] = scores.get(i, 0) + idf * tf * 2.5 / (tf + 1.5 * (.25 + .75 * c["len"] / ix["avg"]))
        best, seen, out = sorted(scores.items(), key=lambda x: -x[1]), set(), []
        for i, s in best:
            c = ix["chunks"][i]
            key = (c["url"], c["heading"])
            if key in seen:
                continue
            seen.add(key)
            out.append({**{x: c[x] for x in ("title", "url", "heading", "text", "product")}, "score": round(s, 2)})
            if len(out) >= k:
                break
        return out

    def status(self):
        counts = Counter(p["product"] for p in self.pages.values())
        newest = {}
        for p in self.pages.values():
            newest[p["product"]] = max(newest.get(p["product"], ""), p.get("read", ""))
        topics = self.topics()
        return {"enabled": self.enabled, "pages": len(self.pages), "updated": self.updated, "running": self.run_lock.locked(), "progress": dict(self.progress), "lastRun": self.last_run,
                "products": [{"id": k, "label": v[0], "pages": counts.get(k, 0), "read": newest.get(k, ""), "topics": len(topics.get(k, [])), "added": list(self.extra_topics.get(k, []))} for k, v in PRODUCTS.items()],
                "maxPages": int(self.pol["maxPages"]), "maxAgeDays": float(self.pol["maxAgeDays"]), "licence": LICENCE, "endpoint": ENDPOINT}


def library_for(hub):
    lib = getattr(hub, "_learn", None)
    if lib is None:
        lib = hub._learn = Library(None if getattr(hub, "demo", False) else getattr(hub, "data_dir", None), getattr(hub, "cfg", None) or {})
    return lib


def products_for(agent_id):
    """The product keys an agent may draw on, None for all of them, () for an agent with no documentation."""
    return FOR_AGENT[agent_id] if agent_id in FOR_AGENT else ()


def refresh_in_background(hub, force=False):
    """Start a refresh on its own thread unless one is running, the library is switched off, or it is a preview. Never raises."""
    lib = library_for(hub)
    if getattr(hub, "demo", False) or not lib.enabled or lib.run_lock.locked():
        return False

    def go():
        try:
            lib.refresh(force=force)
        except ApiError:
            pass
        except Exception:  # noqa: BLE001 - a documentation refresh must never take the server down
            pass
    threading.Thread(target=go, name="ppm-learn", daemon=True).start()
    return True


def due(hub):
    """True when the library is empty or its last full read is more than a day old."""
    lib = library_for(hub)
    if not lib.updated:
        return True
    try:
        return time.time() - datetime.strptime(lib.updated, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp() > 86400
    except ValueError:
        return True
