"""The privacy and security statement, written from what the application is actually set to do.

Nothing here is typed text that can go out of date: every row is read from the running configuration (sign-in mode, session lengths, who
may reach the server, which data sources are switched on, whether the AI keeps data on the server, which write paths are enabled) or from
constants in the modules that enforce the rule. When a setting changes, the statement changes with it. Each section is digested; a change is
recorded in data/policy_history.jsonl with the sections that changed, so people can see when the policy last moved.

It describes controls and names the gaps and the compensating controls. It does not certify compliance with NIST or with your standards:
that decision belongs to your security team, and the standard numbers it maps to come from `privacy.orgStandards` in the configuration.
"""
import hashlib
import json
import os
import threading
from datetime import datetime, timezone

import ppm_auth
import ppm_hub

_LOCK = threading.Lock()

MODULE_DATA = {
    "licensing": ("Microsoft Graph", "Names, company addresses, departments, job titles, licences and last sign-in dates of every user.", "Find unused licences and renewal savings."),
    "productusage": ("Microsoft Graph", "Per-person sign-ins to Dynamics 365 and Dataverse.", "Show whether a Dynamics licence is used."),
    "platform": ("Power Platform admin", "Environments, flows, apps, connections and data policies, with their owners.", "Governance, ownership and failing-flow findings."),
    "capacity": ("Power Platform admin", "Dataverse storage by environment.", "Capacity planning."),
    "costmgmt": ("Azure Cost Management", "Pay-as-you-go spend for Power Platform and Copilot.", "Cost visibility."),
    "servicenow": ("ServiceNow (read only)", "Counts, states, priorities, categories and timings of tickets in the groups the connected account belongs to, ticket numbers, and the vendor and contract records that account may read. Ticket text is used only to count topics and is not kept; caller names are not read.", "Service-desk analytics and a starting point for the contract register."),
    "usage": ("Microsoft Graph", "Per-person sign-ins to Power Platform portals.", "Show who uses Power Apps and Power Automate."),
    "powerbi": ("Power BI admin", "Workspaces, datasets, reports and activity events by person; the Fabric items on each capacity (type, name, workspace name, last update; not who created them).", "Power BI and Fabric usage and sizing."),
    "pbisources": ("Power BI admin", "For each Power BI model in a shared workspace, the data sources it connects to: type, server or path, database, and whether it goes through a gateway. A user name, password, key or token in a connection string, or a query string in a web address, is never kept. Sizes are only what an administrator types or imports.", "List every source that has to move to Fabric and where it lives."),
    "pbigateways": ("Fabric API (gateways)", "Each gateway cluster's name, version and member count; who holds a role on it and on each of its connections (person, group or app, with the role: names are looked up in Microsoft Graph); and each connection's name, type, server or address (a web address is kept without user, query or fragment, and a key, password or token in a path is masked), credential type, privacy level and the dates it was created, last bound and last used. Saved credentials themselves are never returned by the API.", "Show how full each gateway is against its limit, who owns what, and which connections are idle or duplicated."),
    "purview": ("Purview audit log", "Audit events for Power Platform, Dynamics 365, SharePoint and Copilot, by person; the label events in it (who applied, changed or removed a sensitivity label, on which item).", "Per-person activity for each product, and label activity on the Govern pages."),
    "tableau": ("Tableau (read only)", "Counts of users by site role and last sign-in age, workbook and data source counts and sizes, per-project totals, and the 25 largest workbooks (name, project, size, views). User names are kept only to match people to Power BI and are never shown.", "Size the Tableau part of the move to Fabric: people, storage and effort."),
    "labels": ("Microsoft Graph", "The organisation's sensitivity label names and settings, and the label each Microsoft 365 group or Team carries (group names, kind, visibility; no members).", "Show which labels exist and which containers carry them."),
    "azuretags": ("Azure Resource Manager", "Subscription, resource group and resource names, types, locations and tags. A tag value that looks like a secret is counted and never kept.", "Show which Azure data resources carry the classification tag."),
    "azure": ("Azure Resource Manager", "Subscription and resource group names, locations and tags (a tag value that looks like a secret is counted and never kept), Azure Advisor recommendations (category, impact, resource name and type, the problem and fix text), daily cost by resource group and service, and every resource's name, type, region, size, state and the other resources its settings point to (Azure Resource Graph; the settings themselves, keys and connection strings are read only to find those links and are never kept).", "Show what runs and what it costs in Azure, draw it in the resource visualizer, and show what Advisor recommends."),
    "dataverse": ("Dataverse", "Flow run records.", "Find flows that fail."),
    "flowhistory": ("Power Automate service", "Failed runs of every flow for 28 days.", "Find flows that fail."),
    "datalake": ("Data Lake", "Earlier snapshots of the data above.", "History."),
}


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row(k, v, tone=""):
    return {"k": k, "v": v, "tone": tone}


def _wide(networks):
    """True when the allowed addresses cover every address, or any whole block of more than 2^24 addresses."""
    return any(n.num_addresses > 2 ** 24 for n in networks)


def _minutes(m):
    return f"{m} minutes" if m < 120 else f"{m // 60} hours"


def sections(hub, sso, networks, tls):
    cfg = hub.cfg or {}
    s = sso.s if sso else None
    windows = bool(s and s.windows)
    pri = cfg.get("privacy") or {}
    ai = cfg.get("ai") or {}
    ai_on = bool(ai.get("enabled"))
    ai_local = ai_on and ai.get("provider") == "local"
    out = []

    # ---- who this is for
    out.append({"id": "scope", "title": "What this is", "paragraphs": [
        "Platform Manager is your organization's administration workspace for Power Platform, Power BI, Dynamics 365, SharePoint and Microsoft Copilot. It reads Microsoft 365 usage and governance data so the company can govern these products and pay only for the licences it uses.",
        "This statement is generated from the application's own settings, so it changes when the settings change. It describes how the application works; it is not a certification. Whether it meets NIST and your standards is for your security team to decide, and the table below shows where each control stands, including the gaps."],
        "rows": [_row("Owner", pri.get("owner") or "The Power Platform administrators who run this server"), _row("Contact", pri.get("contact") or "Ask the Power Platform administrators (contact not yet entered in the configuration)", "" if pri.get("contact") else "warn")]})

    # ---- authentication
    if not s:
        auth_rows = [_row("Sign-in", "OFF. Everyone who can reach the server is treated as an administrator.", "risk")]
        auth_par = ["Sign-in is not switched on in this installation, so the roles and audit below do not apply."]
    elif windows:
        auth_par = [
            "Platform Manager does not use single sign-on with Microsoft Entra. People sign in with the Windows account of their domain-joined PC (integrated Windows authentication, NTLM through the Windows SSPI interface). The server never receives or stores a password: Windows and the domain controller verify the account and tell the server who it is.",
            "A signed-in person is mapped to a role (below). Anyone who proves who they are but has no role gets the default role, or is refused when no default is set."]
        auth_rows = [_row("Method", "Integrated Windows sign-in (NTLM via SSPI), verified by the domain"),
                     _row("Passwords", "Never seen, logged or stored by Platform Manager"),
                     _row("Multi-factor", "Not enforced by this application. The domain's password policy and account lockout apply; the Entra mode of this application would honour Conditional Access, but it is not in use.", "warn"),
                     _row("Failed sign-ins", f"The domain's lockout policy applies, and this server blocks an address for up to {ppm_auth.FAIL_WINDOW // 60} minutes after {ppm_auth.FAIL_LIMIT} refused sign-ins"),
                     _row("People with no role", f"Get the {ppm_auth.ROLE_LABEL.get(s.default_role, s.default_role)} role" if s.default_role else "Are refused")]
    else:
        auth_par = ["People sign in with their company account through Microsoft Entra (OpenID Connect, authorization code flow with PKCE). The server verifies the identity token's issuer, audience, tenant, nonce and expiry, and keeps the session on the server."]
        auth_rows = [_row("Method", "Microsoft Entra OpenID Connect (code flow with PKCE)"), _row("Multi-factor", "As set by the tenant's Conditional Access policies")]
    if s:
        secure = s.secure or bool(tls)
        auth_rows += [
            _row("Session length", f"{s.session_hours} hours at most, ending sooner after {_minutes(s.idle_minutes)} without activity"),
            _row("Session storage", "On the server: a file encrypted for the service account (data/sessions.dat), so a restart does not sign anyone out; it holds only sessions still inside their limits and is rewritten when a session starts or ends. The browser holds one random cookie."),
            _row("Cookie", "HttpOnly, SameSite=Lax" + (", Secure, host-locked" if secure else "; not marked Secure because the site is served over HTTP"), "" if secure else "warn"),
            _row("Sign out", "The Sign out button ends the session on the server at once")]
    if s and sso.code_enabled:
        auth_rows.append(_row("Microsoft code sign-in", "People Windows will not let in can sign in with a short code at Microsoft instead. Microsoft shows the sign-in, including multi-factor where the tenant's Conditional Access requires it, and this server learns only the name and address. "
                              "The code is tied to the browser that asked for it, expires in 15 minutes and is never shown to anyone else. Anyone who can reach the server can ask for a code, so a person could be tricked into approving one: the page tells people to type only a code they see on that page."))
    out.append({"id": "authentication", "title": "How you sign in", "paragraphs": auth_par, "rows": auth_rows})

    # ---- roles
    roles_rows = []
    if s:
        for r in ppm_auth.ROLES:
            cfgr = s.roles[r]
            n = len(cfgr["users"]) + len(sso.roster.entries(r))
            how = [f"{n} named" if n else "", f"{len(cfgr['groups'])} group(s)" if cfgr["groups"] else "", "account-domain rule" if cfgr["domains"] else ""]
            roles_rows.append(_row(ppm_auth.ROLE_LABEL[r], f"{ppm_auth.ROLE_SUMMARY[r]} Held by: {', '.join(x for x in how if x) or 'nobody listed'}."))
    out.append({"id": "roles", "title": "Roles and who can change them", "paragraphs": [
        "Access is decided on the server for every request, never in the browser, and anything not explicitly allowed to a role is refused (default deny). A page you cannot open is simply hidden from your menu.",
        "Only an administrator can give someone a role, and only to enabled, non-guest people with a company address found in the directory. An administrator can be added from the Users & roles page but cannot be removed from it: removing one means editing the configuration file on the server. Every grant, removal and refused attempt is written to the audit trail with who did it, whom it affected and when.",
        "So that Windows lets a person sign in, a scheduled task on the server (Platform Manager Access Sync, running as SYSTEM) adds people named in a role to the server's local Remote Desktop Users group. It only adds, never removes, only people found as one enabled account in the directory, and the service account may start it but not change it. That group also allows Remote Desktop to the server."],
        "rows": roles_rows})

    # ---- network and transport
    net_rows = []
    wide = _wide(networks)
    net_rows.append(_row("Who can reach the server", "Any network address (no restriction by address)" if wide else f"{len(networks)} permitted network range(s): " + ", ".join(str(n) for n in networks[:6]) + ("..." if len(networks) > 6 else ""),
                         "warn" if wide else "ok"))
    net_rows.append(_row("Encryption in transit", "TLS 1.2 or later" if tls else "None: the site is served over HTTP on the internal network", "ok" if tls else "warn"))
    net_rows.append(_row("Browser protections", "Content-Security-Policy that allows only this site's own scripts and styles, X-Frame-Options DENY, no-sniff, no referrer, no caching; every change request needs a custom header so another web page cannot make one on your behalf"))
    rt = cfg.get("renewalTool") or {}
    if rt.get("enabled"):
        net_rows.append(_row("Microsoft Renewal tool", "Hosted under /renewal/ on this site, for every signed-in user (Windows sign-in; people with no role yet are listed as Users on first sign-in). Requests are passed to the renewal tool running on this server's own network address; the real client address is passed on for its own save trace, only the tool's own cookies are passed (never your Platform Manager sign-in), and each of its dashboards still asks for its own PIN. Its pages run with their own scripting allowed (they use inline script), so they are trusted as part of this site: only the renewal tool's pages are ever passed through.", "warn"))
    out.append({"id": "network", "title": "Network and transport", "paragraphs": [], "rows": net_rows})

    # ---- audit
    audit_events = ["sign-in", "sign-out", "refused sign-in", "address blocked", "address unblocked by an administrator", "an Insights Analyzer file uploaded, removed or put to the AI", "role added", "role removed", "refused role change", "an administrator opening or reviewing a group", "an administrator asking who reports to whom or who holds a licence (the question and the manager named, never the people found)", "an administrator changing an AI agent's settings or knowledge", "a contract document, vendor, contract or assessment added, changed or removed, or a stored document downloaded", "a picture read for Contract review", "an administrator running Triage an issue (who asked and about whom)", "an administrator changing or deleting a saved triage", "a Tableau data source export imported or removed", "a resource group, person, time-off entry, project or allocation added, changed or removed in the Capacity planner, and an AI summary of a plan"]
    if (cfg.get("flowRepair") or {}).get("enabled"):
        audit_events.append("every Fix a flow step")
    if (cfg.get("fabricControl") or {}).get("enabled"):
        audit_events.append("a Fabric capacity paused or resumed, and an administrator recording the size of a data source")
    if (cfg.get("browserAssist") or {}).get("enabled"):
        audit_events.append("every step the AI takes in the flow editor window")
    studio_on = bool((cfg.get("copilotWorkspace") or {}).get("enabled"))
    out.append({"id": "audit", "title": "What is recorded about activity in this application", "paragraphs": [
        "The application keeps an audit trail of its own use. Each record has the time (UTC), who did it, their role, the address they came from, and what happened. Administrators can read the trail on the Users & roles page; the application offers no way to change or delete it."],
        "rows": [_row("Recorded", ", ".join(audit_events)), _row("Where", "Files in the application's data folder on the server (auth_audit.jsonl" + (", flow-repair-audit.jsonl" if (cfg.get("flowRepair") or {}).get("enabled") else "") + (", browser-assist-audit.jsonl" if (cfg.get("browserAssist") or {}).get("enabled") else "") + "). Not copied to another system by this application.", "warn"),
                 _row("How long", f"Until a file reaches {ppm_auth.AUDIT_MAX_BYTES // (1024 * 1024)} MB, when it is archived as one older file and a new one starts. There is no fixed number of days.", "warn"),
                 _row("What is never recorded", "Passwords, and anything a person types into the flow editor window")]})
    if (cfg.get("trace") or {}).get("enabled"):
        out[-1]["rows"].append(_row("Diagnostic trace of the AI builders", f"On: data/trace/ on the server holds, for {(cfg.get('trace') or {}).get('keepDays', 14)} days, each prompt sent to a model, its answer, the page text and controls the browser builder read, and the screenshots it showed a model, so an administrator can fix the builders. It is not served by the application and not copied elsewhere. Switch it off with trace.enabled.", "warn"))

    # ---- data collected
    mods = []
    for mid, label, default in ppm_hub.MODULES:
        if bool((cfg.get("modules") or {}).get(mid, {}).get("enabled", default)) and mid in MODULE_DATA:
            src, what, why = MODULE_DATA[mid]
            mods.append([src, what, why])
    out.append({"id": "data", "title": "What data Platform Manager reads about you", "paragraphs": [
        "It reads this data from Microsoft with a read-only application identity, once a day (at " + str((hub.schedule or {}).get("time", "01:00")) + " " + str((hub.schedule or {}).get("timezone", "America/New_York")) + "), and never writes to your mailbox, files, chats or documents. It does not request the content of messages, files, chats or meetings: it reads records of activity (which product, when, by whom, and the name of the site, file or flow involved)."
        + (" Manual refreshes are switched off." if cfg.get("manualSync") is False else "")],
        "table": {"cols": ["Source", "What is read", "Why"], "rows": mods}})

    # ---- who sees what
    out.append({"id": "visibility", "title": "Who can see your information", "paragraphs": [
        "You can open your own overview, which shows your own licences and activity compared with groups of five or more colleagues; it never shows another person's name or figures. Administrators can see usage by person for every product, because licence and governance decisions need it. People in the Contracts role also see renewal and contract data. Platform Manager does not send your information to anyone outside your organization: the AI, when it is on, runs on this server or in your own Azure tenant."]})

    # ---- AI
    ai_rows = [_row("AI", "On" if ai_on else "Off")]
    if ai_on:
        ai_rows += [_row("Where the model runs", "On this server: nothing leaves it" if ai_local else "Azure OpenAI in your own Azure tenant", "ok"),
                    _row("Personal names sent to the model", "Yes, because the administrator allowed it" if ai.get("includePersonalData") else "No: only counts and aggregates are sent", "warn" if ai.get("includePersonalData") else "ok"),
                    _row("What the model can do", "Draft text, scripts and proposals. Its answers are parsed and checked and never run automatically."),
                    _row("Group review", "Sends a group's name, size, sender settings and rule findings, never the names of its members"),
                    _row("Contract documents", "A document uploaded to Renewal documents is read here by simple wording rules and by the model: the start of the document and the passages about renewal, notice, fees, liability and privacy (about 12,000 characters) go to the model with the file name. The model's answer is checked, shown to the person, and filed only when they confirm it", "warn"),
                    _row("Pictures of contracts", "A picture (PNG, JPEG, GIF, BMP, TIFF) added to Contract review or Renewal documents is read on this server by the OCR built into Windows, with no AI model and no network. Contract review sends it only to be read: the picture is written to a temporary file, deleted at once, and only the text goes back to the person's browser. A picture added to Renewal documents is kept like any other uploaded document", "ok"),
                    _row("AI agents", "Each agent keeps a count of who asked it and when, the first 300 characters of what a builder agent was asked and the gist of its answer (so an administrator can see what it is used for and people can rate answers useful), and any files an administrator uploaded for it. Administrators can remove a kept answer or file. An agent's knowledge is sent to the model only as reference material for a request", "warn")]
    if ai_on and (cfg.get("learn") or {}).get("enabled", True) is not False:
        ai_rows.append(_row("Microsoft documentation library", "Once a day Platform Manager reads Microsoft's public Learn documentation from Microsoft's own documentation server (learn.microsoft.com) and keeps a copy on this server, so the builder agents can follow Microsoft's step-by-step procedures. The only things sent are topic phrases built into the product or added by an administrator: no tenant data and no person's request. Agents are given the few passages that fit a request or the current screen, as reference material.", "ok"))
    if studio_on:
        sp = cfg.get("copilotWorkspace") or {}
        ai_rows.append(_row("Microsoft 365 Copilot window", "On: a private browser window the server runs for the signed-in person, opened on Microsoft 365 Copilot. They sign in with their own work account and use their own Microsoft 365 Copilot licence, so Copilot works inside the Microsoft 365 service boundary under your organization's agreement with Microsoft and sees only what that person may already open. Their password and any multi-factor approval pass through this server to the window and are never logged or stored. The window forgets the sign-in when it closes, and closes after "
                            + str(sp.get("idleMinutes", 30)) + " minutes idle. It can only visit Microsoft addresses. An administrator chooses which agents work there.", "warn"))
    if ((cfg.get("triage") or {}).get("vscode") or {}).get("enabled"):
        ai_rows.append(_row("Triage through VS Code", "On: a question typed into Triage an issue (administrators only) goes to the Platform Manager bridge extension in VS Code on this PC, and from VS Code to GitHub Copilot's model service, which is outside this server and outside your own Azure tenant. "
                            "What the reads return (account, group and licence records, sign-in events, and the Power Platform inventory and a person's profile that Platform Manager has already collected) is passed to that model so it can answer; names are not replaced. The extension can ask this server for read-only GET requests to Microsoft admin APIs and read-only lookups of the collected data only, uses a token that only this PC can present, and never sees the Microsoft secret. "
                            "Each step and the answer are saved with the triage. A finding the model is confident about is added, with no names, addresses or ids, to data/triage-kb.md, which an administrator can edit or delete. Switch it off with triage.vscode.enabled.", "warn"))
    out.append({"id": "ai", "title": "AI features", "paragraphs": [], "rows": ai_rows})

    # ---- changes to Microsoft
    writes = [_row("Data collection", "Read-only. It cannot change anything in Microsoft 365.", "ok"),
              _row("Triage an issue", "Administrators only. For whatever is typed it reads, on request and read only: when a person is named, their account, group and team membership and the last 30 days of their sign-ins (interactive and background) from Microsoft Graph; and, for any report, the already collected Power Platform inventory and run history and Microsoft's open service issues (Graph, ServiceHealth.Read.All); for guest sign-in questions, the conditional access policies (Graph, Policy.Read.All) and the stored list of guests refused for sign-in frequency (module guestauth: name, home organisation, counts and times, administrators only; no addresses, devices or locations). Each finished triage is saved on the server (data/triage, administrators only, deletable): who the person is, the ranked causes with their evidence summary, and the notes the administrator adds. The raw sign-in events are not kept. Running, changing and deleting a saved triage are recorded in the audit trail. If AI is on, an investigation then starts automatically: the model chooses from a fixed list of read-only checks (an account lookup, one person's sign-ins, a bounded search of the sign-in log, the guest sign-in frequency evidence, conditional access and idle session settings, Microsoft service issues, the Power Platform inventory, earlier triages, the state of the collected data), each validated by the server, and reasons over what they return. People are shown to the model only as person-1, person-2 and so on; names and addresses stay on this server and are put back by the page, and the steps and conclusion are saved with the triage. The model cannot change anything and cannot call anything outside that list.", "ok"),
              _row("HTML snapshots", "Administrators only. The Export button on a product's pages builds one standalone HTML file in the administrator's own browser and saves it to that computer. The file holds the application's own scripts and a copy of the data those pages loaded when they were opened (which can include more people and rows than are on screen), so the pages work offline as they do in the application; it holds no password, token or secret, and nothing that needs the live server works in it. The server stores nothing and only records who exported which product and when (html-export in the audit trail). Passing the file on is the administrator's decision: it is a copy of tenant data and does not update or check who opens it.", "ok")]
    fr, ba = bool((cfg.get("flowRepair") or {}).get("enabled")), bool((cfg.get("browserAssist") or {}).get("enabled"))
    writes.append(_row("Fix a flow", "On: only a person who can edit a flow (named on it, through a group they belong to, or because it is shared with the whole organisation with edit) can have it changed, only for the exact change they reviewed and confirmed, only while they have opened a time-limited repair session, and only where Power Automate itself lets the application edit that flow; the old version is saved first and the change is read back and checked. To list the flows a person can edit, who can edit each flow (user and group ids, no names) is read from Power Automate every few hours and kept in the data folder (flow-owners.json). A change can be a fix the tool proposes or a wording change the person typed (an exact piece of text swapped, never dynamic content, connections or structure); both follow the same steps." if fr else "Off", "" if fr else "ok"))
    writes.append(_row("Edit in Power Automate", ("On, in the person's own Edge: a small extension they install on their laptop opens a tab and, only when they ask the AI, reads and drives that tab. " if (cfg.get("browserAssist") or {}).get("remote") else "On: a private browser window the server runs for the signed-in person. ") + "They sign in as themselves, so Power Automate applies their own rights. The AI proposes one step at a time, risky steps always need approval, and it never types into a password field. It can only visit Microsoft sign-in and Microsoft maker or admin portals, and closes when idle." if ba else "Off", "" if ba else "ok"))
    if ba and (cfg.get("browserAssist") or {}).get("remote"):
        writes.append(_row("The Edge extension", "Built for this server: its manifest lists only Microsoft sign-in and maker hosts (plus any added in the config), so Edge itself stops it reading any other site. It takes commands only from this server, only for the person who paired it with a short one-time code, and cannot run code the server sends. Edge shows a bar while it is debugging the tab. Its token is kept hashed on the server (edge.json) and in Edge's session storage, and expires after a day; pairing and removal are recorded in edge-audit.jsonl."))
    if (cfg.get("makerApi") or {}).get("enabled"):
        writes.append(_row("Build and change flows as yourself", "On: for the signed-in person only, in the environments an administrator connected, Platform Manager creates and changes cloud flows through the Dataverse Web API acting on that person's behalf. "
                           "The flow is theirs (owner and creator), Dataverse applies their own security roles, and the audit trail records the application as having acted for them. New flows start switched off; turning one on or changing one needs the person to type its name, "
                           "a changed flow's old version is saved first and read back after, and connections are never created or shared. Every write is recorded in maker-audit.jsonl.", "warn"))
    fc = cfg.get("fabricControl") or {}
    writes.append(_row("Pause and resume a Fabric capacity", ("On: an administrator can pause or resume only " + (", ".join(str(n) for n in (fc.get("capacities") or [])) or "the capacities named in fabricControl.capacities") + ", an Azure Fabric capacity, by typing its name to confirm, and only in " + (", ".join(str(s) for s in (fc.get("subscriptions") or [])) or "a subscription named in fabricControl.subscriptions (none is named, so nothing can be changed)") + ". "
                       "It is two Azure Resource Manager actions (suspend and resume) and nothing else about the capacity changes; the application's own Azure role decides whether Azure allows them, so a role limited to that resource group is enough. Each one is recorded in the audit trail with who asked.") if fc.get("enabled")
                       else "Off. Platform Manager only shows whether each Fabric capacity is running.", "warn" if fc.get("enabled") else "ok"))
    writes.append(_row("Data source sizes", "An administrator can type or import the size of a data source on the Data sources to migrate page. Only the figure, a note and who entered it are kept (data/source-sizes.json), and each change is recorded in the audit trail.", "ok"))
    out.append({"id": "changes", "title": "Changes Platform Manager can make", "paragraphs": [], "rows": writes})

    # ---- storage
    snap = (cfg.get("snapshot") or {}).get("enabled", True) is not False
    out.append({"id": "storage", "title": "How your information is stored", "paragraphs": [], "rows": [
        _row("Last sync", "Kept on the server, compressed and encrypted so only this service account can read it" if snap else "Not saved: it is rebuilt at the next sync", "ok"),
        _row("Saved secrets", "Encrypted for the service account with Windows DPAPI; never written into the configuration or the repository", "ok"),
        _row("Uploaded workbooks", "Stored on the server in the data folder, readable by anyone with access to that folder, until an administrator deletes them", "warn"),
        _row("Contract documents and the vendor register", "Every document uploaded to Renewal documents (kept as the original file), the text read from it and the vendor, contract and assessment records are kept in the data folder (contractmgmt), unencrypted, until a person with the Contracts role removes them. Contracts can name people and carry health-plan terms: treat the folder like a file share of contracts", "warn"),
        _row("Insights Analyzer files", "Any Excel or CSV export an administrator uploads (it can hold names, addresses and other personal data), kept in the data folder, unencrypted, until the administrator removes it. The AI sees only counts and totals from queries run here, with names and addresses replaced by labels unless ai.includePersonalData is on", "warn"),
        _row("Audit trail and roster", "Stored as plain files in the data folder (see above)", "warn"),
        _row("Capacity planner", "The resource groups, people (name, title, department and sign-in address copied from the directory), time off, projects, scores and allocations that team leads type in (data/capacity), kept unencrypted in the data folder until a lead deletes them. A group is visible only to its leads, its viewers and administrators. Making someone a lead or viewer lists them as a User (unless a role already names them) so they can sign in, and the server's access sync then lets their Windows sign-in through; nobody is removed or given a higher role this way. Cost figures use one salary assumption for everyone, not anyone's real pay. The AI sees totals with people labelled by number, never names, unless ai.includePersonalData is on.", "warn"),
        _row("Tableau data source export", "The export the Tableau team supplies (data source, project, workbook, flow and view names, the owners' names, database server names and the connection user names, such as service accounts) is kept in the data folder (tableau), unencrypted, until an administrator removes it on the Tableau estate page. Only administrators can open it. It holds no password and none of the data in the sources.", "warn"),
        _row("AI agent knowledge and use", "Files an administrator uploads for an agent, their extracted text, and the record of requests to agents (who, when, which agent, and for builder agents the start of the request) are kept in the data folder, unencrypted, until an administrator removes them", "warn"),
        _row("Backups of changed flows", "Kept in the data folder when Fix a flow changes a flow" if fr else "Not applicable: Fix a flow is off")]})
    return out


CONTROLS = [
    ("IA-2", "Identification and authentication of users", "Windows or Entra identity verified on every sign-in; server-side sessions.", "auth"),
    ("IA-2(1)", "Multi-factor authentication", "Windows sign-in: not enforced by this application. Compensating: domain password policy and lockout, address blocking after repeated failures, least-privilege roles, audit of every sign-in. Entra sign-in: as set by the tenant's Conditional Access.", "mfa"),
    ("IA-5", "Authenticator management", "The application never receives, stores or logs a password.", "auth"),
    ("AC-2", "Account management", "Roles are held in the configuration and in a roster that administrators can add to; every change is audited; administrators cannot be removed from the page.", "auth"),
    ("AC-3 / AC-6", "Access enforcement and least privilege", "Default-deny authorisation on the server for every request; three roles; a person can open only their own profile.", "auth"),
    ("AC-7", "Unsuccessful logon attempts", f"Domain lockout policy plus a block of {ppm_auth.FAIL_LIMIT} refused sign-ins per {ppm_auth.FAIL_WINDOW // 60} minutes per address.", "windows"),
    ("AC-11 / AC-12", "Session lock and termination", "Absolute and idle session limits; sessions end on sign-out and when they time out.", "auth"),
    ("AC-17 / SC-7", "Remote access and boundary protection", "Allowed network ranges are enforced by the server.", "net"),
    ("SC-8 / SC-23", "Protection of data in transit and session authenticity", "TLS 1.2+ when a certificate is configured; Secure, host-locked cookie then.", "tls"),
    ("SC-13 / SC-28", "Cryptography and protection at rest", "The saved data and secrets are encrypted with Windows DPAPI; audit files and uploads are not encrypted at rest.", "partial"),
    ("AU-2 / AU-3 / AU-12", "Audit events, content and generation", "Sign-ins, sign-outs, refusals, blocks, role changes and each write path are logged with time, actor, role, address and detail.", "auth"),
    ("AU-9 / AU-11", "Protection and retention of audit information", "No in-application way to edit or delete; size-based archiving only; no tamper-evidence and no copy to a central log service.", "partial"),
    ("SI-10 / SC-18", "Input validation and browser protections", "Strict content security policy, request-header check against cross-site requests, validated identifiers.", "auth"),
    ("CM-7", "Least functionality", "Write paths (Fix a flow, flow editor window) and the AI are off unless an administrator turns them on.", "auth"),
]


def controls(hub, sso, networks, tls):
    cfg = hub.cfg or {}
    s = sso.s if sso else None
    state = {"auth": "ok" if s else "risk", "mfa": "warn" if (s and s.windows) else ("ok" if s else "risk"), "windows": "ok" if (s and s.windows) else ("ok" if s else "risk"),
             "net": "warn" if _wide(networks) else "ok", "tls": "ok" if (tls or (s and s.secure)) else "warn", "partial": "warn"}
    label = {"ok": "In place", "warn": "Partly in place: see the note", "risk": "Not in place"}
    return [[cid, name, how, label[state[key]], state[key]] for cid, name, how, key in CONTROLS]


def gaps(hub, sso, networks, tls):
    """What is not as strong as it should be right now, and what makes up for it. Computed, so it disappears when the setting is fixed."""
    s = sso.s if sso else None
    out = []
    if not s:
        out.append(["Sign-in is off", "Anyone who can reach the server is an administrator.", "Switch sign-in on."])
        return out
    if not (tls or s.secure):
        out.append(["The site is served over HTTP", "Traffic, including the session cookie, is not encrypted between the browser and the server.",
                    "Use only on the internal network; sign-in uses a challenge-response so the password itself does not cross the network; the session cookie is HttpOnly and expires. Fix: add a tls certificate."])
    if _wide(networks):
        out.append(["Any network address can connect", "The server does not restrict which addresses may reach it.", "Everyone must still sign in with a domain account and hold a role. Fix: set allowedCidrs to your network ranges."])
    if s.windows:
        out.append(["No multi-factor authentication in Windows mode", "A stolen domain password is enough to sign in from a domain-joined PC.",
                    "Domain lockout and password policy, address blocking after repeated failures, least-privilege roles, per-sign-in audit, short sessions. Fix: use the Entra sign-in mode with Conditional Access."
                    + (" People who sign in with the Microsoft code get the tenant's multi-factor." if sso.code_enabled else "")])
    out.append(["Audit records stay on this server", "They are plain files in the data folder, archived by size, and are not sent to a central log service.", "Only people with access to the server's data folder can change them; the application cannot. Fix: forward them to your organization's log collection."])
    return out


def build(hub, sso, networks, tls, state_dir=None):
    secs = sections(hub, sso, networks, tls)
    ctl, gp = controls(hub, sso, networks, tls), gaps(hub, sso, networks, tls)
    pri = (hub.cfg or {}).get("privacy") or {}
    std = [[str(x.get("id", ""))[:60], str(x.get("title", ""))[:160], str(x.get("note", ""))[:300]] for x in (pri.get("orgStandards") or []) if isinstance(x, dict)]
    body = {"sections": secs, "controls": ctl, "gaps": gp, "standards": std}
    digests = {"sections": {s["id"]: hashlib.sha256(json.dumps(s, sort_keys=True).encode()).hexdigest()[:12] for s in secs},
               "controls": hashlib.sha256(json.dumps(ctl).encode()).hexdigest()[:12], "gaps": hashlib.sha256(json.dumps(gp).encode()).hexdigest()[:12],
               "standards": hashlib.sha256(json.dumps(std).encode()).hexdigest()[:12]}
    version = hashlib.sha256(json.dumps(digests, sort_keys=True).encode()).hexdigest()[:10]
    changed_at, history = _track(state_dir or hub.data_dir, version, digests)
    return {"version": version, "changedAt": changed_at, "generatedAt": _now(), "history": history, **body}


def _track(data_dir, version, digests):
    """Remember each version of the statement: (when this one first appeared, the last few changes). Never raises: a read-only data folder only costs the history."""
    state_path, hist_path = os.path.join(data_dir, "policy_state.json"), os.path.join(data_dir, "policy_history.jsonl")
    with _LOCK:
        try:
            with open(state_path, encoding="utf-8") as fh:
                prev = json.load(fh)
        except (OSError, ValueError):
            prev = {}
        if prev.get("version") != version:
            old = prev.get("digests") or {}
            changed = sorted([f"section:{k}" for k, v in digests["sections"].items() if (old.get("sections") or {}).get(k) != v]
                             + [k for k in ("controls", "gaps", "standards") if old.get(k) != digests[k]])
            prev = {"version": version, "changedAt": _now(), "digests": digests}
            try:
                os.makedirs(data_dir, exist_ok=True)
                with open(state_path, "w", encoding="utf-8") as fh:
                    json.dump(prev, fh)
                with open(hist_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"time": prev["changedAt"], "version": version, "changed": changed}) + "\n")
            except OSError:
                pass
        history = []
        try:
            with open(hist_path, encoding="utf-8") as fh:
                for line in fh.readlines()[-10:]:
                    try:
                        history.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            pass
    return prev.get("changedAt", ""), list(reversed(history))
