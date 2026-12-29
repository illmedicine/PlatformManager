"""Setup guide: what each data source needs, who can grant it, and ready-to-send requests for the people who can.

Pure functions plus the guide's data. Nothing here calls Microsoft or writes a file: the page shows what to do, builds a request an administrator can paste
into an email or a service ticket, and prints a configuration to save. Application permissions are read-only for every data source.
"""
import json
import os
import re

from ppm_http import ApiError, GUID_RE

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_NAME = "Platform Manager"

# Who can do what in Microsoft Entra, in plain words. Application Administrator and Cloud Application Administrator cannot consent to
# Microsoft Graph application permissions (Microsoft's documented limit), so those need Privileged Role Administrator or Global Administrator.
ROLE_CREATE_APP = "Application Administrator, Cloud Application Administrator or Application Developer (or any user, when the tenant lets users register applications)"
ROLE_CONSENT_GRAPH = "Privileged Role Administrator or Global Administrator"
ROLE_CONSENT_OTHER = "Application Administrator, Cloud Application Administrator, Privileged Role Administrator or Global Administrator"

GRAPH = "Microsoft Graph"
SOURCES = [
    {"id": "identity", "name": "The app registration", "module": None, "required": True, "api": "Microsoft Entra",
     "reads": "Nothing. This is the identity Platform Manager signs in with: one single-tenant app registration, its client secret and the permissions below.",
     "perms": [], "extra": [],
     "global": ["Run: python tools/provision_entra_app.py --tenant <tenant-id>  (signs you in with a device code, creates the app, grants the Graph, Power BI and Office 365 Management permissions, and saves the secret on this machine).",
                "Or on Windows PowerShell: .\\scripts\\Initialize-EntraApp.ps1 -TenantId <tenant-id> -SaveSecret"],
     "limited": {"can": ["Create the app registration yourself if you are one of: " + ROLE_CREATE_APP + ".", "Create the client secret on your own app (App registrations, Certificates and secrets, New client secret; 6 months is a sensible lifetime)."],
                 "ask": ["Ask for the application permissions to be granted admin consent (see each data source below): that needs " + ROLE_CONSENT_GRAPH + " for Microsoft Graph, and " + ROLE_CONSENT_OTHER + " for the rest."]},
     "verify": "The Data sources page shows the tenant ID and client ID."},
    {"id": "licensing", "name": "Licences, people and groups", "module": "licensing", "required": True, "api": GRAPH,
     "reads": "Licence plans and who holds them, the directory (name, department, title, enabled), last sign-in, and on demand a person's groups.",
     "perms": [{"resource": GRAPH, "type": "Application", "name": "User.Read.All"}, {"resource": GRAPH, "type": "Application", "name": "Organization.Read.All"},
               {"resource": GRAPH, "type": "Application", "name": "AuditLog.Read.All"}, {"resource": GRAPH, "type": "Application", "name": "Directory.Read.All"},
               {"resource": GRAPH, "type": "Application", "name": "Reports.Read.All", "optional": True}, {"resource": GRAPH, "type": "Application", "name": "Group.Read.All", "optional": True},
               {"resource": GRAPH, "type": "Application", "name": "RoleManagement.Read.Directory", "optional": True},
               {"resource": GRAPH, "type": "Application", "name": "Policy.Read.All", "optional": True, "note": "Issue triage: lets it read conditional access and cross-tenant access settings"}],
     "extra": ["Microsoft Entra ID P1 or P2: last sign-in (signInActivity) is only returned with it; without it the module still reads everything else."],
     "global": ["Granted by the app provisioning step above, or: Entra admin center, App registrations, your app, API permissions, Add a permission, Microsoft Graph, Application permissions, tick the ones listed, then Grant admin consent."],
     "limited": {"can": ["Add the permissions to your own app registration's list (this does not grant them)."], "ask": ["Admin consent for the Microsoft Graph application permissions: " + ROLE_CONSENT_GRAPH + "."]},
     "verify": "Sync, then the Licences page lists people and tiers."},
    {"id": "usage", "name": "Power Platform sign-ins", "module": "usage", "required": False, "api": GRAPH,
     "reads": "Entra sign-in logs for the Power Apps and Power Automate maker portals (30 days are kept by Entra).",
     "perms": [{"resource": GRAPH, "type": "Application", "name": "AuditLog.Read.All"}, {"resource": GRAPH, "type": "Application", "name": "Directory.Read.All"}],
     "extra": ["Microsoft Entra ID P1 or P2 for sign-in logs."],
     "global": ["Covered by the Licensing permissions."], "limited": {"can": [], "ask": ["The same Graph consent as Licensing: nothing extra."]},
     "verify": "The Usage page shows sign-ins per day."},
    {"id": "productusage", "name": "Dynamics 365 sign-ins", "module": "productusage", "required": False, "api": GRAPH,
     "reads": "Who signed in to Dataverse (interactive and non-interactive) from the Entra sign-in logs.",
     "perms": [{"resource": GRAPH, "type": "Application", "name": "AuditLog.Read.All"}],
     "extra": ["Entra ID P1 or P2.", "No permission at all is needed if an administrator downloads the Entra sign-in log (CSV or JSON) and you upload it on the Renewal documents tab of Validate renewal decisions."],
     "global": ["Covered by the Licensing permissions; switch the module on in the config (modules.productusage.enabled)."],
     "limited": {"can": ["Upload an Entra sign-in log export instead of connecting."], "ask": ["A sign-in log download for the last 30 days from someone with the Reports Reader role or above."]},
     "verify": "The Dynamics 365 Usage page lists people."},
    {"id": "guestauth", "name": "Guest sign-in frequency errors", "module": "guestauth", "required": False, "api": GRAPH,
     "reads": "Guests refused with errors 70043 and 70044 (a conditional access sign-in frequency check) from the Entra sign-in logs: who, how often, in which app and from which organisation. Triage an issue uses it as evidence.",
     "perms": [{"resource": GRAPH, "type": "Application", "name": "AuditLog.Read.All"}, {"resource": GRAPH, "type": "Application", "name": "Policy.Read.All", "note": "optional: lets Triage show the conditional access policies themselves"}],
     "extra": ["Entra ID P1 or P2.", "Without Policy.Read.All the sign-in log does not name the policy or its interval; Triage then shows the observed gap between forced sign-ins as an estimate."],
     "global": ["AuditLog.Read.All is covered by the Licensing permissions; switch the module on in the config (modules.guestauth.enabled).", "Policy.Read.All: add it to the app registration and grant admin consent."],
     "limited": {"can": ["Switch the module on if AuditLog.Read.All is already consented."], "ask": ["Admin consent for Policy.Read.All, if the policy itself should be shown."]},
     "verify": "Triage an issue answers 'show me guests made to sign in again' with counts, trend and the people affected."},
    {"id": "platform", "name": "Power Platform inventory", "module": "platform", "required": True, "api": "Power Platform admin APIs",
     "reads": "Environments, cloud flows, canvas apps, connections, custom connectors and DLP policies. Also feeds capacity and flow failure history.",
     "perms": [{"resource": GRAPH, "type": "Application", "name": "Directory.Read.All", "note": "owner names"}],
     "extra": ["The app must be registered as a Power Platform management app: New-PowerAppManagementApp -ApplicationId <client-id>. Microsoft requires a Power Platform Administrator (or Global Administrator) to run it. This is not an Entra permission."],
     "global": ["Run: .\\scripts\\Register-ManagementApp.ps1 -ApplicationId <client-id>   (Windows PowerShell; signs you in as the Power Platform administrator).",
                "Or in any PowerShell: Install-Module Microsoft.PowerApps.Administration.PowerShell; Add-PowerAppsAccount; New-PowerAppManagementApp -ApplicationId <client-id>"],
     "limited": {"can": ["Read only the environments you administer, by connecting with delegated sign-in instead of the app (tenant.auth set to delegated, then Sign in on the Data sources page)."],
                 "ask": ["A Power Platform Administrator (or Global Administrator) to run the management app registration above."]},
     "verify": "The Cloud flows, Apps and Environments pages fill in."},
    {"id": "dataverse", "name": "Dataverse flow runs (optional)", "module": "dataverse", "required": False, "api": "Dataverse Web API",
     "reads": "Flow run history for solution-aware flows, per environment, about 28 days.",
     "perms": [], "extra": ["An application user for the app in each Dataverse environment you want read, with a security role that can read flow runs (start with System Customizer; move to System Administrator only if the module still reports 403)."],
     "global": ["Run: .\\scripts\\Add-DataverseAppUser.ps1 -ApplicationId <client-id> -EnvironmentId <env-id> -WhatIf   (review, then run without -WhatIf)."],
     "limited": {"can": ["Add the application user yourself in every environment where you are an Environment Admin (Power Platform admin center, Environments, Settings, Users, App users)."],
                 "ask": ["The Environment Admin of each other environment to add the application user."]},
     "verify": "The Cloud flows page shows run counts for those environments."},
    {"id": "powerbi", "name": "Power BI and Fabric", "module": "powerbi", "required": False, "api": "Power BI REST admin API",
     "reads": "Capacities, workspaces and their contents, and tenant activity events.",
     "perms": [{"resource": "Power BI Service", "type": "Application", "name": "Tenant.Read.All"}],
     "extra": ["In the Fabric admin portal, Tenant settings: turn on \"Service principals can use read-only admin APIs\" and apply it to a security group that contains the app. Changing tenant settings needs the Fabric Administrator role.",
               "Optional, to look up gateway and connection names when diagnosing a model: also add that group to \"Service principals can call Fabric public APIs\", then give the group a role on each gateway to be read. Without a role it reads nothing, and a gateway Admin role can also change connections, so grant it only where that is acceptable."],
     "global": ["Granted by the app provisioning step above; then in the Fabric admin portal enable the setting and add the app's security group."],
     "limited": {"can": ["Nothing alone, unless you hold the Fabric Administrator role."], "ask": ["Admin consent for Tenant.Read.All: " + ROLE_CONSENT_OTHER + ".", "A Fabric Administrator to enable the read-only admin API setting for your security group."]},
     "verify": "The Power BI Activity & capacities page lists capacities."},
    {"id": "pbisources", "name": "Power BI data sources (for the Fabric move)", "module": "pbisources", "required": False, "api": "Power BI REST admin API",
     "reads": "For each model in a shared workspace, the data sources it connects to (type, server or path, database, gateway or not). Power BI does not report how large a source is, so sizes are entered or imported by an administrator.",
     "perms": [{"resource": "Power BI Service", "type": "Application", "name": "Tenant.Read.All", "note": "the same as the Power BI module"}],
     "extra": ["Power BI limits this call to a few hundred an hour, so the first full read takes several syncs; it carries on where it stopped.", "The tenant scanner would be faster but returns no data source detail until the Fabric setting 'Enhance admin APIs responses with detailed metadata' is on."],
     "global": ["Nothing beyond the Power BI module. Enable it in the config (modules.pbisources.enabled: true; modules.pbisources.internalDomains lists your internal DNS suffixes)."],
     "limited": {"can": ["Nothing alone."], "ask": ["The same Fabric Administrator step as the Power BI module."]},
     "verify": "Power BI & Fabric, Optimize, Data sources to migrate lists the sources."},
    {"id": "pbigateways", "name": "Power BI gateways and connections", "module": "pbigateways", "required": False, "api": "Fabric REST API (gateways and connections)",
     "reads": "Each gateway cluster, who holds a role on it (people, groups and apps against the limit of 100 per cluster), and each connection on it with its owners, who else holds access, when it was last used and whether it duplicates another. Names come from Microsoft Graph.",
     "perms": [],
     "extra": ["No Microsoft Entra API permission is needed. In the Fabric admin portal, Tenant settings, Developer settings: add the app's security group to \"Service principals can call Fabric public APIs\" (the same group as for the read-only admin APIs).",
               "Then, in Manage connections and gateways, open each gateway to be read, Manage users, and give that security group the Admin role. Admin is the only role that lists every connection on a gateway and who holds each one; it can also change or delete connections, so the app reads only and the group should hold nothing else. A gateway the group holds no role on is not listed. The Fabric API allows 50 calls a minute, so a full read of a few hundred connections takes several minutes."],
     "global": ["Fabric admin portal, Tenant settings, Service principals can call Fabric public APIs, Specific security groups: add the app's group, Apply. Then Manage connections and gateways, each gateway, Manage users, add the group as Admin. Enable the module in the config (modules.pbigateways.enabled: true)."],
     "limited": {"can": ["Add the group to a gateway's users if you are an Admin of that gateway."], "ask": ["A Fabric Administrator to add the group to the Fabric public APIs setting.", "An Admin of each gateway to add the group as Admin."]},
     "verify": "Power BI & Fabric, Govern, Gateways lists each gateway with how many of its places are used."},
    {"id": "purview", "name": "Audit log (Purview) and Data Map", "module": "purview", "required": False, "api": "Office 365 Management Activity API",
     "reads": "The unified audit feed: Copilot, SharePoint, OneDrive, Teams, Dynamics and Power Platform activity. Optionally the Purview Data Map asset counts.",
     "perms": [{"resource": "Office 365 Management APIs", "type": "Application", "name": "ActivityFeed.Read"}],
     "extra": ["Audit log search must be turned on for the tenant (Microsoft Purview portal, Audit). Content can take up to 12 hours to appear after the first subscription; the feed keeps 7 days.",
               "Data Map (optional): the app needs the Data Reader role on the root collection, given by a Collection Admin in the Purview governance portal."],
     "global": ["Granted by the app provisioning step above. Enable the module in the config (modules.purview.enabled: true)."],
     "limited": {"can": ["Check whether audit search is on (Purview portal, Audit)."], "ask": ["Admin consent for ActivityFeed.Read: " + ROLE_CONSENT_OTHER + ".", "A Compliance or Global Administrator to turn audit log search on if it is off.", "Optional: a Purview Collection Admin to give the app Data Reader on the root collection."]},
     "verify": "The Microsoft 365 and Copilot Activity pages show events after the first full day."},
    {"id": "costmgmt", "name": "Azure cost (Copilot Studio and AI)", "module": "costmgmt", "required": False, "api": "Azure Cost Management",
     "reads": "Pay-as-you-go cost lines for Power Platform, Copilot Studio and Azure AI, by month.",
     "perms": [{"resource": "Azure RBAC", "type": "Role", "name": "Cost Management Reader", "note": "on each subscription or billing scope"}, {"resource": "Azure RBAC", "type": "Role", "name": "Reader", "note": "only to list subscriptions"}],
     "extra": ["Only what is billed to an Azure subscription appears; prepaid licences do not."],
     "global": ["Azure portal, the subscription, Access control (IAM), Add role assignment, Cost Management Reader, select the app. Or: az role assignment create --assignee <client-id> --role \"Cost Management Reader\" --scope /subscriptions/<subscription-id>"],
     "limited": {"can": ["Nothing alone, unless you are an Owner or User Access Administrator on the subscription."], "ask": ["The subscription Owner or User Access Administrator to assign Cost Management Reader to the app."]},
     "verify": "The Spend & capacity page shows Azure lines."},
    {"id": "labels", "name": "Purview sensitivity labels", "module": "labels", "required": False, "api": GRAPH,
     "reads": "The organisation's sensitivity label names and settings, and which Microsoft 365 groups and Teams carry a label. Label events (who applied, changed or removed a label) come from the Purview audit and Power BI modules, so switch those on too.",
     "perms": [{"resource": GRAPH, "type": "Application", "name": "InformationProtectionPolicy.Read.All", "note": "label definitions"}, {"resource": GRAPH, "type": "Application", "name": "Group.Read.All", "note": "labels on groups and Teams; Directory.Read.All also works"}],
     "extra": ["The label definitions endpoint is documented for application permissions in Microsoft Graph beta: unverified against this tenant. If it is refused, the page still shows labels seen on groups, in the audit log and in Power BI."],
     "global": ["Entra admin center, App registrations, your app, API permissions, Add a permission, Microsoft Graph, Application permissions, InformationProtectionPolicy.Read.All, then Grant admin consent. Enable the module in the config (modules.labels.enabled: true)."],
     "limited": {"can": ["Add the permission to your own app registration's list (this does not grant it)."], "ask": ["Admin consent for InformationProtectionPolicy.Read.All: " + ROLE_CONSENT_GRAPH + "."]},
     "verify": "Power BI & Fabric, Govern, Sensitivity labels lists the labels."},
    {"id": "azuretags", "name": "Azure resource tags", "module": "azuretags", "required": False, "api": "Azure Resource Manager",
     "reads": "Subscription, resource group and resource names, types, locations and tags, to show which Azure SQL, storage and data lake resources carry the classification tag. A tag value that looks like a secret is counted and never kept.",
     "perms": [{"resource": "Azure RBAC", "type": "Role", "name": "Reader", "note": "on each subscription whose resources should be read"}],
     "extra": ["Reading tags needs Reader, not Cost Management Reader: the cost module's role does not cover it."],
     "global": ["Azure portal, the subscription, Access control (IAM), Add role assignment, Reader, select the app. Or: az role assignment create --assignee <client-id> --role Reader --scope /subscriptions/<subscription-id>. Enable the module in the config (modules.azuretags.enabled: true)."],
     "limited": {"can": ["Nothing alone, unless you are an Owner or User Access Administrator on the subscription."], "ask": ["The subscription Owner or User Access Administrator to assign Reader to the app."]},
     "verify": "Power BI & Fabric, Govern, Azure resource tags lists the tags."},
    {"id": "azure", "name": "Azure overview", "module": "azure", "required": False, "api": "Azure Resource Manager",
     "reads": "Per subscription: the resource groups and their tags, Azure Advisor recommendations, and daily cost by resource group and service. Each part is read on its own, so a missing role costs only that part.",
     "perms": [{"resource": "Azure RBAC", "type": "Role", "name": "Reader", "note": "resource groups, tags and Advisor, on each subscription"}, {"resource": "Azure RBAC", "type": "Role", "name": "Cost Management Reader", "note": "cost by resource group"}],
     "extra": ["Reader is what lists resources (the resource visualizer), resource groups, tags and Advisor; Cost Management Reader reads cost. Showing whether an Azure Fabric capacity is running needs nothing more.",
               "To pause and resume a capacity from Platform Manager: give the app a custom role with Microsoft.Fabric/capacities/read, suspend/action and resume/action on that capacity's resource group, then set fabricControl.enabled, name the capacity in fabricControl.capacities and its subscription in fabricControl.subscriptions (pausing is refused anywhere else). Monitoring Reader and Security Reader are for later views (activity log, Defender)."],
     "global": ["Azure portal, the subscription, Access control (IAM), Add role assignment, Reader and Cost Management Reader, select the app. Or: az role assignment create --assignee <client-id> --role Reader --scope /subscriptions/<subscription-id>. Enable the module in the config (modules.azure.enabled: true)."],
     "limited": {"can": ["Nothing alone, unless you are an Owner or User Access Administrator on the subscription."], "ask": ["The subscription Owner or User Access Administrator to assign Reader and Cost Management Reader to the app."]},
     "verify": "Azure, Summary lists the subscriptions, resource groups and Advisor findings."},
    {"id": "tableau", "name": "Tableau (optional)", "module": "tableau", "required": False, "api": "Tableau REST API (read only)",
     "reads": "Users by site role and last sign-in age, workbook and data source counts and sizes, and how much each workbook is viewed. The Fabric planner uses it to add the Tableau people, storage and migration effort to the plan.",
     "perms": [{"resource": "Tableau", "type": "Role", "name": "A personal access token owned by a site administrator", "note": "any other token sees only the content it may open"}],
     "extra": ["Tableau Server or Tableau Cloud: set tableau.server to its https address. The REST API must be reachable from the server running Platform Manager.", "Field names such as the workbook size unit are from Tableau's documentation and unverified against this server.",
               "Without a connection, the Tableau team's data source export (DS Name, DS Owner, Parent Type, Parent Name, Effective Project Name, View Name) can be imported on the Tableau estate page (Power BI & Fabric, Optimize). It is assessed for the move to Fabric and feeds the planner; it holds no sizes, use or viewers."],
     "global": ["In Tableau: your account settings, Personal Access Tokens, create a token (a site administrator's token sees every user and workbook).", "Run scripts\\Save-TableauCredential.ps1 as the account that runs Platform Manager: it asks for the token name and secret and keeps them encrypted for that account. Set tableau.server (and tableau.site if not the Default site) and modules.tableau.enabled in the config, then restart."],
     "limited": {"can": ["Create a personal access token for your own Tableau account (it sees what you can open)."], "ask": ["A Tableau site administrator to create the token, or to make your account a site administrator, so every user and workbook is counted."]},
     "verify": "The Fabric planner shows a Tableau section with users, workbooks and storage."},
    {"id": "servicenow", "name": "ServiceNow tickets and contracts (optional)", "module": "servicenow", "required": False, "api": "ServiceNow Table API (read only)",
     "reads": "Incidents, requested items, changes and problems assigned to the groups your account belongs to (counts, states, priorities, categories, timings; ticket text is used only to count topics and is not kept), and the vendor and contract records the account may read.",
     "perms": [{"resource": "ServiceNow", "type": "Role", "name": "Read access to the tables you want (itil gives most ticket tables; Contract Management and vendor tables need their own roles)", "note": "decided by ServiceNow's own access rules"}],
     "extra": ["Your own ServiceNow account is enough to start: the Tables page shows exactly what it can read. A table it cannot read is reported, never worked around.", "Your instance must allow REST with a user name and password for the account. If it only allows single sign-on, ask the ServiceNow administrators for a read-only integration user or an OAuth client, or upload report exports on the Renewal documents tab instead."],
     "global": ["Set servicenow.instance in the config (https://<name>.service-now.com) and modules.servicenow.enabled true.", "Run scripts\\Save-ServiceNowCredential.ps1 as the account that runs Platform Manager: it asks for the user name and password and keeps them encrypted for that account. Restart the service."],
     "limited": {"can": ["Use your own ServiceNow account, with the access your assignment groups already give you.", "Export any list or report to CSV or Excel and upload it on the Renewal documents tab: no credentials are needed."], "ask": ["If REST access is refused: a ServiceNow administrator to allow it for your account, or to create a read-only integration user.", "For Contract Management and vendor data: the ServiceNow contract owner to grant read access to the contract and company tables."]},
     "verify": "The ServiceNow page lists the tables this account can read and your groups' ticket figures."},
    {"id": "datalake", "name": "Data Lake history (optional)", "module": "datalake", "required": False, "api": "Azure Data Lake Storage Gen2",
     "reads": "Writes daily snapshots to a storage account so history outlives the 30-day and 7-day source limits.",
     "perms": [{"resource": "Azure RBAC", "type": "Role", "name": "Storage Blob Data Contributor", "note": "on the storage account or container (hierarchical namespace on)"}],
     "extra": [], "global": ["Azure portal, the storage account, Access control (IAM), Add role assignment, Storage Blob Data Contributor, select the app."],
     "limited": {"can": ["Nothing alone, unless you own the storage account."], "ask": ["The storage account Owner or User Access Administrator to assign Storage Blob Data Contributor."]},
     "verify": "Files appear under the snapshots path after a sync."},
    {"id": "ai", "name": "AI agents (optional)", "module": None, "required": False, "api": "Local model or Azure OpenAI / Foundry",
     "reads": "Nothing from Microsoft 365. This is where the AI Builder and Ask agents run their model.",
     "perms": [{"resource": "Azure RBAC", "type": "Role", "name": "Cognitive Services OpenAI User", "note": "only for Azure OpenAI with Entra sign-in; not needed for a local model or an API key"}],
     "extra": ["Free and private: install Ollama on the server and set ai.provider to local. Nothing leaves the machine.", "Azure: create an Azure OpenAI or Foundry deployment in your own tenant and set foundry.azure in the config."],
     "global": ["Local: ollama pull qwen2.5:7b-instruct, then set ai in the config (see the Models page).", "Azure: create the resource and deployment, assign Cognitive Services OpenAI User to the app."],
     "limited": {"can": ["Run a local model with no permission from anyone."], "ask": ["The resource Owner to assign Cognitive Services OpenAI User, or to give you an API key for the deployment."]},
     "verify": "The Models page lists the model as Ready."},
]
SOURCE_BY_ID = {s["id"]: s for s in SOURCES}

SSO = {
    "entra": {
        "title": "Sign in with Microsoft Entra (recommended for cloud and Linux hosts)",
        "global": ["Run: python tools/configure_sso.py --public-url https://<your-address> --apply  (adds the redirect address, creates the Admin, Contracts and User app roles, and prints the sso section for the config).",
                   "Add --admin-group \"<group name>\" to give a group the Admin role (needs Entra ID P1), and --require-assignment so only people with a role can sign in."],
        "limited": {"can": ["Create the app registration (see the first card) if you hold " + ROLE_CREATE_APP + ".", "Add the redirect address and create the client secret on your own app."],
                    "ask": ["Nothing needs consent: signing in uses the delegated openid and profile permissions, which need no administrator.", "Optional: group assignment to the app roles needs Entra ID P1 and an administrator who can assign groups to enterprise applications."]},
        "needs": ["An https address people open (Microsoft only accepts http for localhost), for example https://platform.yourcompany.com", "A client secret, kept in the environment variable named in tenant.secretEnv (never in the file)"],
    },
    "windows": {
        "title": "Sign in with Windows (domain-joined Windows host only)",
        "global": ["No Entra change and no certificate. Set sso.enabled true and sso.mode \"windows\" and list who holds each role."],
        "limited": {"can": ["Everything: it needs no Entra permission."], "ask": ["Only that the host is joined to the domain and the people's Windows accounts may sign in over the network."]},
        "needs": ["The server runs on Windows, joined to the domain"],
    },
}


def _spec(text, mapping):
    for k, v in mapping.items():
        text = text.replace("<" + k + ">", v)
    return text


def _perm_lines(src):
    out = []
    for p in src["perms"]:
        tag = " (optional)" if p.get("optional") else ""
        note = f" ({p['note']})" if p.get("note") else ""
        out.append(f"- {p['resource']}: {p['name']}{tag}{note}" + (f", {p['type'].lower()} permission" if p["type"] == "Application" else ""))
    return out


def request_pack(params):
    """A text an administrator can paste into an email or a service ticket asking for what the chosen data sources need. `params` keys: sources (ids), appName, clientId, tenantId, contact, host."""
    ids = [i for i in (params.get("sources") or [s["id"] for s in SOURCES]) if i in SOURCE_BY_ID]
    app = (params.get("appName") or APP_NAME).strip()[:80] or APP_NAME
    cid, tid = (params.get("clientId") or "").strip(), (params.get("tenantId") or "").strip()
    for what, v in (("client ID", cid), ("tenant ID", tid)):
        if v and not GUID_RE.match(v):
            raise ApiError(400, f"The {what} must be a GUID.")
    contact = (params.get("contact") or "").strip()[:120]
    sub = {"client-id": cid or "<client-id>", "tenant-id": tid or "<tenant-id>"}
    lines = [f"Subject: Request: read-only access for {app} (admin dashboard for Microsoft 365, Power Platform and Copilot)", "",
             f"Hello,", "",
             f"We are connecting {app}, an internal administration dashboard, to our tenant. It only reads: it never changes a user, a licence, a flow, a site or a document. "
             f"It runs as a single-tenant app registration{(' (client ID ' + cid + ')') if cid else ''}{(' in tenant ' + tid) if tid else ''}, signs in with a client secret kept outside the code, "
             "and every permission can be removed at any time by deleting the app registration.", "",
             "Why: one view of licences, usage, governance and AI spend, so seats and risks are found by data instead of by guesswork.", ""]
    for n, i in enumerate(ids, 1):
        s = SOURCE_BY_ID[i]
        lines += [f"{n}. {s['name']}", f"   What it reads: {s['reads']}"]
        pl = _perm_lines(s)
        if pl:
            lines += ["   Permissions:"] + ["   " + x for x in pl]
        for e in s["extra"]:
            lines.append(f"   Also: {_spec(e, sub)}")
        lines.append(f"   Who can grant it: {'; '.join(s['limited']['ask']) or 'you can do it yourself.'}")
        for g in s["global"]:
            lines.append(f"   How: {_spec(g, sub)}")
        lines.append("")
    lines += ["Please reply with: confirmation of what was granted. Do not send the client secret by email: the person who created it keeps it, or shares it through the company password vault.",
              f"Contact: {contact}" if contact else "Contact: <your name and team>", "", "Thank you."]
    return "\n".join(lines)


def ticket_fields(params):
    """The fields a service ticket usually asks for, filled in for this request."""
    app = (params.get("appName") or APP_NAME).strip()[:80] or APP_NAME
    return {"Short description": f"Grant read-only application permissions to {app}", "Category": "Identity and access / Application registration",
            "Business justification": "Administrators need one read-only view of Microsoft 365, Power Platform, Power BI and Copilot licences, usage and governance to remove unused licences and find risks.",
            "Risk statement": "Read-only permissions only. Single-tenant app registration. Client secret stored outside the code (environment variable or encrypted store), 6 month lifetime, renewable. Revocable by deleting the app registration. No end-user data is written back.",
            "Data accessed": "Licence and directory metadata, sign-in and audit activity records (who, what, when), no message, file or chat content.",
            "Requested by": (params.get("contact") or "<your name>").strip()[:120]}


def sso_request(params):
    app = (params.get("appName") or APP_NAME).strip()[:80] or APP_NAME
    url = (params.get("publicUrl") or "").strip().rstrip("/")
    tid = (params.get("tenantId") or "").strip()
    if tid and not GUID_RE.match(tid):
        raise ApiError(400, "The tenant ID must be a GUID.")
    cb = f"{url}/auth/callback" if url else "https://<address people open>/auth/callback"
    return "\n".join([
        f"Subject: Request: Microsoft Entra sign-in for {app}", "",
        f"Please create (or confirm) a single-tenant app registration named \"{app}\" so people can sign in to {app} with their work account{(' in tenant ' + tid) if tid else ''}:", "",
        f"1. Authentication: add a Web platform redirect URI: {cb}",
        "2. API permissions: delegated Microsoft Graph openid and profile only (no administrator consent is needed).",
        "3. Certificates and secrets: create a client secret (6 months) and give it to the application owner through the password vault, not by email.",
        "4. Optional roles: define app roles Admin, Contracts and User (value = the same words), and assign them to the groups that should hold them (assigning groups needs Entra ID P1).",
        "5. Optional: turn on \"Assignment required\" so only assigned people can sign in at all.", "",
        "Please send back: the Application (client) ID and the Directory (tenant) ID.", "", "Thank you."])


def _example():
    with open(os.path.join(ROOT, "config", "powerplatform.example.json"), encoding="utf-8-sig") as f:
        return json.load(f)


def _list(v):
    return [x.strip() for x in re.split(r"[,\s;]+", v) if x.strip()] if isinstance(v, str) else [str(x).strip() for x in (v or []) if str(x).strip()]


def build_config(body):
    """A starting config/powerplatform.json from the answers on the Setup page. Returns {config, json, warnings, secretEnv}. It contains no secret and is not written anywhere."""
    cfg = _example()
    warnings = []
    tid, cid = str(body.get("tenantId") or "").strip(), str(body.get("clientId") or "").strip()
    for what, v in (("Tenant ID", tid), ("Client ID", cid)):
        if v and not GUID_RE.match(v):
            raise ApiError(400, f"{what} must be a GUID (for example 11111111-2222-3333-4444-555555555555).")
    if not tid or not cid:
        warnings.append("The tenant ID and client ID are empty: fill them in before you start the server, or it will run on demo data.")
    cfg["tenant"].update({"tenantId": tid or cfg["tenant"]["tenantId"], "clientId": cid or cfg["tenant"]["clientId"], "auth": "delegated" if body.get("auth") == "delegated" else "secret",
                          "secretEnv": re.sub(r"[^A-Za-z0-9_]", "", str(body.get("secretEnv") or "PPM_CLIENT_SECRET")) or "PPM_CLIENT_SECRET"})
    mods = set(_list(body.get("modules")))
    known = set(cfg.get("modules", {}))
    for m in cfg.get("modules", {}):
        if mods:
            cfg["modules"][m]["enabled"] = m in mods
    for m in mods - known:
        warnings.append(f"Unknown data source ignored: {m}")
    mode = str(body.get("sso") or "none")
    admins, contracts, users = (_list(body.get(k)) for k in ("admins", "contractsUsers", "users"))
    domains = _list(body.get("rosterDomains"))
    url = str(body.get("publicUrl") or "").strip().rstrip("/")
    sso = cfg.get("sso", {})
    if mode in ("entra", "windows"):
        if not admins:
            warnings.append("No administrator is listed, so nobody could open the administration pages. Add at least one address.")
        sso.update({"enabled": True, "defaultRole": "user" if body.get("everyoneUser") else None, "publicUrl": url or sso.get("publicUrl", "")})
        if mode == "windows":
            sso["mode"] = "windows"
        else:
            sso.pop("mode", None)
            if not url.startswith("https://") and not re.match(r"^http://(localhost|127\.0\.0\.1)(:\d+)?$", url):
                warnings.append("Microsoft Entra needs an https address (http only works for localhost). Put the site behind HTTPS and use that address as the public URL.")
        roles = sso.setdefault("roles", {})
        for role, who in (("admin", admins), ("contracts", contracts), ("user", users)):
            r = roles.setdefault(role, {"appRole": role.capitalize(), "groups": [], "domains": [], "excludeUsers": []})
            r["users"] = who
        if domains:
            sso["rosterDomains"] = domains
    else:
        sso["enabled"] = False
        warnings.append("Sign-in is off: anyone who can reach the server sees everything. Keep the server on localhost until sign-in is on.")
    cfg["sso"] = sso
    host = str(body.get("host") or "").strip()
    if host:
        cfg["host"] = host
    if body.get("hosted"):  # behind a cloud proxy: every request arrives from the proxy, so sign-in has to be on
        cfg["allowedCidrs"] = ["0.0.0.0/0", "::/0"]
        if mode != "entra":
            warnings.append("A hosted site must use Microsoft Entra sign-in: the server refuses to start with open addresses and no sign-in.")
    out = json.dumps(cfg, indent=2)
    return {"config": cfg, "json": out, "warnings": warnings, "secretEnv": cfg["tenant"]["secretEnv"]}


def guide(hub):
    """The guide with the live state of each data source and the connection."""
    status = {m["id"]: m for m in hub.describe().get("modules", [])} if hub is not None else {}
    cfg = (hub.cfg if hub is not None else {}) or {}
    tenant = cfg.get("tenant") or {}
    placeholder = re.compile(r"^0{8}-0{4}-0{4}-0{4}-0{12}$")
    connected = bool(tenant.get("tenantId")) and not placeholder.match(str(tenant.get("tenantId")))
    srcs = []
    for s in SOURCES:
        st = status.get(s["module"]) if s["module"] else None
        srcs.append({**s, "status": None if not st else {k: st.get(k) for k in ("state", "enabled", "detail", "lastSync")}})
    sso = (cfg.get("sso") or {})
    return {"sources": srcs, "sso": SSO, "tickets": ticket_fields({}), "demo": bool(getattr(hub, "demo", False)),
            "connected": connected, "ssoOn": bool(sso.get("enabled")), "ssoMode": "windows" if sso.get("mode") == "windows" else "entra",
            "ready": sum(1 for s in srcs if s["status"] and s["status"]["state"] == "ok"), "enabled": sum(1 for s in srcs if s["status"] and s["status"]["enabled"])}
