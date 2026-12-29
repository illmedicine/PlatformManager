"""Group lookup: find a group by name, and for one group see how many people are in it, whether people outside the company may send to it,
who is allowed to send to it, and who its members are.

Read on demand from Microsoft Graph for the signed-in administrator and never stored. Needs the Graph application permission Group.Read.All
(or Directory.Read.All).

What an application can and cannot read (checked against a live tenant on 2026-11-19):
  members, owners, sizes     readable. A $count answers text/plain, so it has to be asked for with that Accept header.
  allowExternalSenders,      held in Exchange. For a distribution list Graph refuses them to an application (403 AppOnlyAccessNotEnabledForTarget): they need
  acceptedSenders,           a signed-in administrator's token or Exchange Online itself. The page then says so and gives the Exchange PowerShell command
  rejectedSenders,           that shows them, rather than guessing "anyone can send".
  hideFromAddressLists
"""
import re
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

from ppm_http import ApiError, GUID_RE, HOSTS, get_json, http, paged

SAFE = re.compile(r"[^\w .@&()\-]")
LIST_FIELDS = "id,displayName,mail,mailEnabled,securityEnabled,groupTypes,onPremisesSyncEnabled,description,createdDateTime,visibility"
EXCHANGE_FIELDS = "allowExternalSenders,hideFromAddressLists,hideFromOutlookClients"
MEMBER_FIELDS = "id,displayName,userPrincipalName,mail,accountEnabled,userType,department,jobTitle"
MEMBER_CAP = 3000
SENDER_CAP = 500
COUNT_HEADERS = {"Accept": "text/plain", "ConsistencyLevel": "eventual"}  # $count answers text/plain, and needs the advanced-query header
MAIL_RE = re.compile(r"^[A-Za-z0-9._%+'\-]+@[A-Za-z0-9.\-]+$")


def clean(q):
    """What can safely go into a Graph filter or search: letters, digits, space and . _ @ & ( ) -. Quotes and other characters are dropped."""
    return SAFE.sub("", str(q or "")).strip()[:80]


def kind(g):
    types = g.get("groupTypes") or []
    if "Unified" in types:
        return "Microsoft 365 group"
    if g.get("mailEnabled") and g.get("securityEnabled"):
        return "Mail-enabled security group"
    if g.get("mailEnabled"):
        return "Distribution list"
    if g.get("securityEnabled"):
        return "Security group"
    return "Group"


def _row(g):
    return {"id": g.get("id"), "name": g.get("displayName") or "", "mail": g.get("mail") or "", "kind": kind(g), "synced": bool(g.get("onPremisesSyncEnabled")),
            "description": (g.get("description") or "")[:200]}


def search(ctx, q, limit=25):
    """Groups whose name or address starts with `q`, plus word matches in the name, best matches first."""
    q = clean(q)
    if len(q) < 2:
        return []
    g, tok = HOSTS["graph"], ctx.tok("graph")
    found, errors = {}, []

    def run(url, headers=None):
        try:
            for item in paged(url, tok, limit=limit * 2, **({"headers": headers} if headers else {})):
                found.setdefault(item["id"], item)
        except ApiError as e:
            errors.append(str(e))
    for prop in ("displayName", "mail"):
        flt = urllib.parse.quote("startswith(%s,'%s')" % (prop, q))
        run(f"{g}/v1.0/groups?$filter={flt}&$select={LIST_FIELDS}&$top=50")
    if len(found) < limit and len(q) >= 3:
        run(f"{g}/v1.0/groups?$search={urllib.parse.quote(chr(34) + 'displayName:' + q + chr(34))}&$select={LIST_FIELDS}&$top=50", {"ConsistencyLevel": "eventual"})
    if not found and errors:
        raise ApiError(502, f"Groups could not be searched ({errors[0]}). It needs the Graph permission Group.Read.All or Directory.Read.All.")
    low = q.lower()
    rank = lambda x: (0 if (x.get("displayName") or "").lower() == low else 1 if (x.get("displayName") or "").lower().startswith(low) else 2, (x.get("displayName") or "").lower())  # noqa: E731
    return [_row(x) for x in sorted(found.values(), key=rank)[:limit]]


def _principal(x):
    t = str(x.get("@odata.type") or "").rsplit(".", 1)[-1]
    return {"id": x.get("id"), "name": x.get("displayName") or "", "address": x.get("userPrincipalName") or x.get("mail") or "", "mail": x.get("mail") or "",
            "type": {"user": "Person", "group": "Group", "orgContact": "Contact"}.get(t, t or "Person"), "enabled": x.get("accountEnabled"),
            "guest": x.get("userType") == "Guest", "dept": x.get("department") or "", "title": x.get("jobTitle") or ""}


def _graph(ctx):
    return HOSTS["graph"], ctx.tok("graph")


def _base(ctx, gid):
    """The group's own properties, plus the Exchange-held ones when the app is allowed to read them: (props, exchange_blocked, errors)."""
    g, tok = _graph(ctx)
    errors = []
    try:
        props = get_json(f"{g}/v1.0/groups/{gid}?$select={LIST_FIELDS}", tok)
    except ApiError as e:
        if e.status == 404:
            raise ApiError(404, "That group does not exist any more.") from None
        raise
    blocked = False
    try:
        props.update(get_json(f"{g}/v1.0/groups/{gid}?$select={EXCHANGE_FIELDS}", tok))
    except ApiError as e:
        if e.status == 403:
            blocked = True
        else:
            errors.append(f"Exchange settings: {e}")
    return props, blocked, errors


def _count(ctx, gid, rel, flt=None):
    g, tok = _graph(ctx)
    url = f"{g}/v1.0/groups/{gid}/{rel}/$count" + ("?$filter=" + urllib.parse.quote(flt) if flt else "")
    try:
        _, body, _ = http("GET", url, tok, headers=COUNT_HEADERS)
        return int(body.decode().strip())
    except (ApiError, ValueError):
        return None


def _list(ctx, gid, rel, cap, select=None):
    """([principals], error text, refused): refused is True when Microsoft will not give this list to an application."""
    g, tok = _graph(ctx)
    url = f"{g}/v1.0/groups/{gid}/{rel}?$top=999" + (f"&$select={select}" if select else "")
    try:
        return [_principal(x) for x in paged(url, tok, limit=cap)], None, False
    except ApiError as e:
        return [], (None if e.status == 403 else f"{rel}: {e}"), e.status == 403


def exchange_check(g):
    """The Exchange Online PowerShell that shows what Graph will not show an application: outside senders, allowed senders and moderation."""
    mail = g.get("mail") or ""
    if not MAIL_RE.match(mail):
        return ""
    ident = mail.replace("'", "''")
    if kind(g) == "Microsoft 365 group":
        return (f"Connect-ExchangeOnline\nGet-UnifiedGroup -Identity '{ident}' | Format-List DisplayName,RequireSenderAuthenticationEnabled,AcceptMessagesOnlyFromSendersOrMembers,RejectMessagesFromSendersOrMembers,ModerationEnabled,HiddenFromAddressListsEnabled")
    return (f"Connect-ExchangeOnline\nGet-DistributionGroup -Identity '{ident}' | Format-List DisplayName,RequireSenderAuthenticationEnabled,AcceptMessagesOnlyFrom,AcceptMessagesOnlyFromDLMembers,"
            "AcceptMessagesOnlyFromSendersOrMembers,RejectMessagesFromSendersOrMembers,ModerationEnabled,ManagedBy,HiddenFromAddressListsEnabled")


def detail(ctx, gid, directory=None, nested=False):
    """Everything the page shows for one group. A part that cannot be read is left empty and its error listed under `errors`.
    With `nested` the people inside nested groups are listed as well, each marked as nested."""
    if not GUID_RE.match(str(gid or "")):
        raise ApiError(400, "That is not a valid group id.")
    props, blocked, errors = _base(ctx, gid)
    with ThreadPoolExecutor(max_workers=6) as pool:
        f_members = pool.submit(_list, ctx, gid, "members", MEMBER_CAP, MEMBER_FIELDS)
        f_accept = pool.submit(_list, ctx, gid, "acceptedSenders", SENDER_CAP)
        f_reject = pool.submit(_list, ctx, gid, "rejectedSenders", SENDER_CAP)
        f_owners = pool.submit(_list, ctx, gid, "owners", 50, "id,displayName,userPrincipalName,mail,accountEnabled")
        f_total = pool.submit(_count, ctx, gid, "members")
        f_nested = pool.submit(_count, ctx, gid, "transitiveMembers/microsoft.graph.user")
        members, e1, _ = f_members.result()
        accepted, e2, r2 = f_accept.result()
        rejected, e3, r3 = f_reject.result()
        owners, e4, _ = f_owners.result()
        total, nested = f_total.result(), f_nested.result()
    errors += [e for e in (e1, e2, e3, e4) if e]
    if nested:
        deep, e5, _ = _list(ctx, gid, "transitiveMembers/microsoft.graph.user", MEMBER_CAP, MEMBER_FIELDS)
        have = {m["id"] for m in members}
        members += [{**m, "nested": True} for m in deep if m["id"] not in have]
        errors += [e5] if e5 else []
    directory = directory or {}
    for m in members:
        d = directory.get(m["id"]) or {}
        m["dept"] = m["dept"] or d.get("dept", "")
        m["title"] = m["title"] or d.get("title", "")
        if m["enabled"] is None and m["type"] == "Person" and d:
            m["enabled"] = d.get("enabled")
    out = shape(props, members, accepted, rejected, total, nested, errors, None if e4 else owners, blocked or r2 or r3)
    out["exchangeCheck"] = exchange_check(props)
    return out


def scan(ctx, gid):
    """(properties, counts, owners) of one group from a handful of small count calls: enough to review many groups at once. Falls back to listing
    the members when this kind of group will not answer a count (an Exchange-held distribution list can refuse it)."""
    if not GUID_RE.match(str(gid or "")):
        raise ApiError(400, "That is not a valid group id.")
    props, _blocked, _errors = _base(ctx, gid)
    jobs = {"total": ("members", None), "people": ("members/microsoft.graph.user", None), "guests": ("members/microsoft.graph.user", "userType eq 'Guest'"),
            "disabled": ("members/microsoft.graph.user", "accountEnabled eq false"), "nestedGroups": ("members/microsoft.graph.group", None)}
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {k: pool.submit(_count, ctx, gid, *v) for k, v in jobs.items()}
        owners = pool.submit(_list, ctx, gid, "owners", 50, "id,accountEnabled")
        accepted = pool.submit(_list, ctx, gid, "acceptedSenders", 50)
        counts = {k: f.result() for k, f in futures.items()}
        owner_rows, owner_err, _ = owners.result()
        senders, sender_err, refused = accepted.result()
    if counts["total"] is None:  # no count available: read the members and count them here
        rows, _err, _ = _list(ctx, gid, "members", MEMBER_CAP, MEMBER_FIELDS)
        if rows or _err is None:
            people = [m for m in rows if m["type"] == "Person"]
            counts.update(total=len(rows), people=len(people), guests=sum(m["guest"] for m in people), disabled=sum(m["enabled"] is False for m in people), nestedGroups=sum(m["type"] == "Group" for m in rows))
    counts["senders"] = None if (sender_err or refused) else len(senders)
    return props, counts, (None if owner_err else owner_rows)


def shape(props, members, accepted, rejected, total, nested, errors, owners=None, exchange_blocked=False):
    direct = [m for m in members if not m.get("nested")]
    people = [m for m in direct if m["type"] == "Person"]
    allow = props.get("allowExternalSenders")
    blocked_note = ("Microsoft does not let Platform Manager read this for this kind of group: it is held in Exchange and needs a signed-in administrator. "
                    "Run the Exchange command below as an Exchange administrator: RequireSenderAuthenticationEnabled False means people outside can send.")
    return {
        "id": props.get("id"), "name": props.get("displayName") or "", "mail": props.get("mail") or "", "description": props.get("description") or "", "kind": kind(props),
        "synced": bool(props.get("onPremisesSyncEnabled")), "created": props.get("createdDateTime"), "visibility": props.get("visibility"),
        "hiddenFromAddressLists": props.get("hideFromAddressLists"),
        "members": {"total": total if total is not None else len(direct), "direct": len(direct), "people": len(people), "groups": sum(m["type"] == "Group" for m in direct),
                    "contacts": sum(m["type"] == "Contact" for m in direct), "guests": sum(m["guest"] for m in people), "disabled": sum(m["enabled"] is False for m in people),
                    "peopleIncludingNested": nested, "includesNested": any(m.get("nested") for m in members), "truncated": len(members) >= MEMBER_CAP, "list": members},
        "external": {"allowed": allow if isinstance(allow, bool) else None, "blocked": bool(exchange_blocked),
                     "note": "" if isinstance(allow, bool) else (blocked_note if exchange_blocked else "Microsoft Graph did not report this setting for this group.")},
        "senders": {"known": not exchange_blocked, "restricted": (bool(accepted) if not exchange_blocked else None), "accepted": accepted, "rejected": rejected,
                    "note": (blocked_note if exchange_blocked else "Only these people and groups may send to it." if accepted else "Nobody is named, so there is no sender restriction beyond the outside-senders setting.")},
        "errors": errors, "owners": owners,
    }
