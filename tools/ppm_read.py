"""One read-only GET against a Microsoft admin API with the app's own token, for triage done in VS Code chat.

Not a use-case tool: whatever the question, chat chooses the URL. Only https GETs to the hosts below are possible, a next-page link is held to the same list,
and the token is never printed. The secret comes from the environment (scripts\\Invoke-PpmRead.ps1 loads it from the DPAPI file for this one process).
"""
import argparse
import json
import os
import sys
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ppm_http import ApiError, Auth, SCOPES, http  # noqa: E402

HOST_SCOPE = {"graph.microsoft.com": "graph", "api.bap.microsoft.com": "bap", "api.powerplatform.com": "ppapi", "api.powerapps.com": "powerapps",
              "api.flow.microsoft.com": "flow", "api.powerbi.com": "powerbi", "api.fabric.microsoft.com": "fabric", "management.azure.com": "arm"}


def scope_for(url):
    p = urlsplit(url)
    if p.scheme != "https" or p.hostname not in HOST_SCOPE:
        raise ValueError("Only https GETs to " + ", ".join(sorted(HOST_SCOPE)) + " are allowed.")
    return SCOPES[HOST_SCOPE[p.hostname]]


def read(auth, url, pages=1, text=False):
    """The parsed JSON of the first `pages` pages (value lists merged), or the plain text of a $count request."""
    out, n = None, 0
    while url and n < pages:
        tok = auth.token(scope_for(url))
        _, body, _ = http("GET", url, tok, headers={"ConsistencyLevel": "eventual", **({"Accept": "text/plain"} if text else {})}, retries=2, timeout=120)
        if text:
            return body.decode("utf-8", "replace")
        j = json.loads(body) if body else {}
        n += 1
        url = (j.get("@odata.nextLink") or j.get("nextLink")) if isinstance(j, dict) else None
        if out is None:
            out = j
        elif isinstance(j, dict) and isinstance(out.get("value"), list) and isinstance(j.get("value"), list):
            out["value"] += j["value"]
    if url and isinstance(out, dict):
        out["morePagesAvailable"] = True
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("url")
    ap.add_argument("--pages", type=int, default=1, help="how many pages to follow (default 1, at most 20)")
    ap.add_argument("--text", action="store_true", help="ask for text/plain, as $count needs")
    ap.add_argument("--max-chars", type=int, default=20000)
    ap.add_argument("--config", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config", "powerplatform.json"))
    a = ap.parse_args(argv)
    try:
        scope_for(a.url)
        with open(a.config, encoding="utf-8") as f:
            auth = Auth(json.load(f)["tenant"], os.environ.get)
        bad = auth.validate()
        if bad:
            raise ValueError(bad)
        res = read(auth, a.url, max(1, min(a.pages, 20)), a.text)
    except (ApiError, ValueError, OSError, KeyError) as e:
        print(f"ERROR {getattr(e, 'status', '')} {str(e)[:300]}".strip())
        return 1
    s = res if isinstance(res, str) else json.dumps(res, indent=1, ensure_ascii=False)
    print(s if len(s) <= a.max_chars else s[:a.max_chars] + f"\n... cut at {a.max_chars} of {len(s)} characters")
    return 0


if __name__ == "__main__":
    sys.exit(main())
