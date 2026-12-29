# What to ask for, and who can grant it

Platform Manager only reads. Each data source below lists the permissions it needs, what a **Global Administrator** does, and what a **limited administrator** (someone who administers only some areas) can do alone and must ask others for. The same text, with the buttons to copy it, is on the **Reference & setup > Connect your tenant** page.

## At a glance

| Data source | Needs | Global Administrator | Limited administrator |
| --- | --- | --- | --- |
| The app registration (start here) | See the details below | Do it yourself | Ask: Ask for the application permissions to be granted admin consent (see each data source below): that needs Privileged Role Administrator or Global Administrator for Microsoft Graph, and Application Administrator, Cloud Application Administrator, Privileged Role Administrator or Global Administrator for the rest. |
| Licences, people and groups (start here) | User.Read.All (Microsoft Graph); Organization.Read.All (Microsoft Graph); AuditLog.Read.All (Microsoft Graph); Directory.Read.All (Microsoft Graph); Reports.Read.All (Microsoft Graph); Group.Read.All (Microsoft Graph); RoleManagement.Read.Directory (Microsoft Graph); Policy.Read.All (Microsoft Graph) | Do it yourself | Ask: Admin consent for the Microsoft Graph application permissions: Privileged Role Administrator or Global Administrator. |
| Power Platform sign-ins | AuditLog.Read.All (Microsoft Graph); Directory.Read.All (Microsoft Graph) | Do it yourself | Ask: The same Graph consent as Licensing: nothing extra. |
| Dynamics 365 sign-ins | AuditLog.Read.All (Microsoft Graph) | Do it yourself | Ask: A sign-in log download for the last 30 days from someone with the Reports Reader role or above. |
| Guest sign-in frequency errors | AuditLog.Read.All (Microsoft Graph); Policy.Read.All (Microsoft Graph) | Do it yourself | Ask: Admin consent for Policy.Read.All, if the policy itself should be shown. |
| Power Platform inventory (start here) | Directory.Read.All (Microsoft Graph) | Do it yourself | Ask: A Power Platform Administrator (or Global Administrator) to run the management app registration above. |
| Dataverse flow runs (optional) | Application user in each Dataverse environment | Do it yourself | Ask: The Environment Admin of each other environment to add the application user. |
| Power BI and Fabric | Tenant.Read.All (Power BI Service) | Do it yourself | Ask: Admin consent for Tenant.Read.All: Application Administrator, Cloud Application Administrator, Privileged Role Administrator or Global Administrator.; A Fabric Administrator to enable the read-only admin API setting for your security group. |
| Power BI data sources (for the Fabric move) | Tenant.Read.All (Power BI Service) | Do it yourself | Ask: The same Fabric Administrator step as the Power BI module. |
| Power BI gateways and connections | See the details below | Do it yourself | Ask: A Fabric Administrator to add the group to the Fabric public APIs setting.; An Admin of each gateway to add the group as Admin. |
| Audit log (Purview) and Data Map | ActivityFeed.Read (Office 365 Management APIs) | Do it yourself | Ask: Admin consent for ActivityFeed.Read: Application Administrator, Cloud Application Administrator, Privileged Role Administrator or Global Administrator.; A Compliance or Global Administrator to turn audit log search on if it is off.; Optional: a Purview Collection Admin to give the app Data Reader on the root collection. |
| Azure cost (Copilot Studio and AI) | Cost Management Reader (Azure RBAC); Reader (Azure RBAC) | Do it yourself | Ask: The subscription Owner or User Access Administrator to assign Cost Management Reader to the app. |
| Purview sensitivity labels | InformationProtectionPolicy.Read.All (Microsoft Graph); Group.Read.All (Microsoft Graph) | Do it yourself | Ask: Admin consent for InformationProtectionPolicy.Read.All: Privileged Role Administrator or Global Administrator. |
| Azure resource tags | Reader (Azure RBAC) | Do it yourself | Ask: The subscription Owner or User Access Administrator to assign Reader to the app. |
| Azure overview | Reader (Azure RBAC); Cost Management Reader (Azure RBAC) | Do it yourself | Ask: The subscription Owner or User Access Administrator to assign Reader and Cost Management Reader to the app. |
| Tableau (optional) | A personal access token owned by a site administrator (Tableau) | Do it yourself | Ask: A Tableau site administrator to create the token, or to make your account a site administrator, so every user and workbook is counted. |
| ServiceNow tickets and contracts (optional) | Read access to the tables you want (itil gives most ticket tables; Contract Management and vendor tables need their own roles) (ServiceNow) | Do it yourself | Ask: If REST access is refused: a ServiceNow administrator to allow it for your account, or to create a read-only integration user.; For Contract Management and vendor data: the ServiceNow contract owner to grant read access to the contract and company tables. |
| Data Lake history (optional) | Storage Blob Data Contributor (Azure RBAC) | Do it yourself | Ask: The storage account Owner or User Access Administrator to assign Storage Blob Data Contributor. |
| AI agents (optional) | Cognitive Services OpenAI User (Azure RBAC) | Do it yourself | Ask: The resource Owner to assign Cognitive Services OpenAI User, or to give you an API key for the deployment. |

## Every data source in detail

### The app registration

Reads: Nothing. This is the identity Platform Manager signs in with: one single-tenant app registration, its client secret and the permissions below.

As a Global Administrator:

- Run: python tools/provision_entra_app.py --tenant <tenant-id>  (signs you in with a device code, creates the app, grants the Graph, Power BI and Office 365 Management permissions, and saves the secret on this machine).
- Or on Windows PowerShell: .\scripts\Initialize-EntraApp.ps1 -TenantId <tenant-id> -SaveSecret

As a limited administrator:

- You can do yourself: Create the app registration yourself if you are one of: Application Administrator, Cloud Application Administrator or Application Developer (or any user, when the tenant lets users register applications).
- You can do yourself: Create the client secret on your own app (App registrations, Certificates and secrets, New client secret; 6 months is a sensible lifetime).
- Ask for: Ask for the application permissions to be granted admin consent (see each data source below): that needs Privileged Role Administrator or Global Administrator for Microsoft Graph, and Application Administrator, Cloud Application Administrator, Privileged Role Administrator or Global Administrator for the rest.

How you know it worked: The Data sources page shows the tenant ID and client ID.

### Licences, people and groups

Reads: Licence plans and who holds them, the directory (name, department, title, enabled), last sign-in, and on demand a person's groups.

Permissions:

- - Microsoft Graph: User.Read.All, application permission
- - Microsoft Graph: Organization.Read.All, application permission
- - Microsoft Graph: AuditLog.Read.All, application permission
- - Microsoft Graph: Directory.Read.All, application permission
- - Microsoft Graph: Reports.Read.All (optional), application permission
- - Microsoft Graph: Group.Read.All (optional), application permission
- - Microsoft Graph: RoleManagement.Read.Directory (optional), application permission
- - Microsoft Graph: Policy.Read.All (optional) (Issue triage: lets it read conditional access and cross-tenant access settings), application permission

Also needed:

- Microsoft Entra ID P1 or P2: last sign-in (signInActivity) is only returned with it; without it the module still reads everything else.

As a Global Administrator:

- Granted by the app provisioning step above, or: Entra admin center, App registrations, your app, API permissions, Add a permission, Microsoft Graph, Application permissions, tick the ones listed, then Grant admin consent.

As a limited administrator:

- You can do yourself: Add the permissions to your own app registration's list (this does not grant them).
- Ask for: Admin consent for the Microsoft Graph application permissions: Privileged Role Administrator or Global Administrator.

How you know it worked: Sync, then the Licences page lists people and tiers.

### Power Platform sign-ins

Reads: Entra sign-in logs for the Power Apps and Power Automate maker portals (30 days are kept by Entra).

Permissions:

- - Microsoft Graph: AuditLog.Read.All, application permission
- - Microsoft Graph: Directory.Read.All, application permission

Also needed:

- Microsoft Entra ID P1 or P2 for sign-in logs.

As a Global Administrator:

- Covered by the Licensing permissions.

As a limited administrator:

- Ask for: The same Graph consent as Licensing: nothing extra.

How you know it worked: The Usage page shows sign-ins per day.

### Dynamics 365 sign-ins

Reads: Who signed in to Dataverse (interactive and non-interactive) from the Entra sign-in logs.

Permissions:

- - Microsoft Graph: AuditLog.Read.All, application permission

Also needed:

- Entra ID P1 or P2.
- No permission at all is needed if an administrator downloads the Entra sign-in log (CSV or JSON) and you upload it on the Renewal documents tab of Validate renewal decisions.

As a Global Administrator:

- Covered by the Licensing permissions; switch the module on in the config (modules.productusage.enabled).

As a limited administrator:

- You can do yourself: Upload an Entra sign-in log export instead of connecting.
- Ask for: A sign-in log download for the last 30 days from someone with the Reports Reader role or above.

How you know it worked: The Dynamics 365 Usage page lists people.

### Guest sign-in frequency errors

Reads: Guests refused with errors 70043 and 70044 (a conditional access sign-in frequency check) from the Entra sign-in logs: who, how often, in which app and from which organisation. Triage an issue uses it as evidence.

Permissions:

- - Microsoft Graph: AuditLog.Read.All, application permission
- - Microsoft Graph: Policy.Read.All (optional: lets Triage show the conditional access policies themselves), application permission

Also needed:

- Entra ID P1 or P2.
- Without Policy.Read.All the sign-in log does not name the policy or its interval; Triage then shows the observed gap between forced sign-ins as an estimate.

As a Global Administrator:

- AuditLog.Read.All is covered by the Licensing permissions; switch the module on in the config (modules.guestauth.enabled).
- Policy.Read.All: add it to the app registration and grant admin consent.

As a limited administrator:

- You can do yourself: Switch the module on if AuditLog.Read.All is already consented.
- Ask for: Admin consent for Policy.Read.All, if the policy itself should be shown.

How you know it worked: Triage an issue answers 'show me guests made to sign in again' with counts, trend and the people affected.

### Power Platform inventory

Reads: Environments, cloud flows, canvas apps, connections, custom connectors and DLP policies. Also feeds capacity and flow failure history.

Permissions:

- - Microsoft Graph: Directory.Read.All (owner names), application permission

Also needed:

- The app must be registered as a Power Platform management app: New-PowerAppManagementApp -ApplicationId <client-id>. Microsoft requires a Power Platform Administrator (or Global Administrator) to run it. This is not an Entra permission.

As a Global Administrator:

- Run: .\scripts\Register-ManagementApp.ps1 -ApplicationId <client-id>   (Windows PowerShell; signs you in as the Power Platform administrator).
- Or in any PowerShell: Install-Module Microsoft.PowerApps.Administration.PowerShell; Add-PowerAppsAccount; New-PowerAppManagementApp -ApplicationId <client-id>

As a limited administrator:

- You can do yourself: Read only the environments you administer, by connecting with delegated sign-in instead of the app (tenant.auth set to delegated, then Sign in on the Data sources page).
- Ask for: A Power Platform Administrator (or Global Administrator) to run the management app registration above.

How you know it worked: The Cloud flows, Apps and Environments pages fill in.

### Dataverse flow runs (optional)

Reads: Flow run history for solution-aware flows, per environment, about 28 days.

Also needed:

- An application user for the app in each Dataverse environment you want read, with a security role that can read flow runs (start with System Customizer; move to System Administrator only if the module still reports 403).

As a Global Administrator:

- Run: .\scripts\Add-DataverseAppUser.ps1 -ApplicationId <client-id> -EnvironmentId <env-id> -WhatIf   (review, then run without -WhatIf).

As a limited administrator:

- You can do yourself: Add the application user yourself in every environment where you are an Environment Admin (Power Platform admin center, Environments, Settings, Users, App users).
- Ask for: The Environment Admin of each other environment to add the application user.

How you know it worked: The Cloud flows page shows run counts for those environments.

### Power BI and Fabric

Reads: Capacities, workspaces and their contents, and tenant activity events.

Permissions:

- - Power BI Service: Tenant.Read.All, application permission

Also needed:

- In the Fabric admin portal, Tenant settings: turn on "Service principals can use read-only admin APIs" and apply it to a security group that contains the app. Changing tenant settings needs the Fabric Administrator role.
- Optional, to look up gateway and connection names when diagnosing a model: also add that group to "Service principals can call Fabric public APIs", then give the group a role on each gateway to be read. Without a role it reads nothing, and a gateway Admin role can also change connections, so grant it only where that is acceptable.

As a Global Administrator:

- Granted by the app provisioning step above; then in the Fabric admin portal enable the setting and add the app's security group.

As a limited administrator:

- You can do yourself: Nothing alone, unless you hold the Fabric Administrator role.
- Ask for: Admin consent for Tenant.Read.All: Application Administrator, Cloud Application Administrator, Privileged Role Administrator or Global Administrator.
- Ask for: A Fabric Administrator to enable the read-only admin API setting for your security group.

How you know it worked: The Power BI Activity & capacities page lists capacities.

### Power BI data sources (for the Fabric move)

Reads: For each model in a shared workspace, the data sources it connects to (type, server or path, database, gateway or not). Power BI does not report how large a source is, so sizes are entered or imported by an administrator.

Permissions:

- - Power BI Service: Tenant.Read.All (the same as the Power BI module), application permission

Also needed:

- Power BI limits this call to a few hundred an hour, so the first full read takes several syncs; it carries on where it stopped.
- The tenant scanner would be faster but returns no data source detail until the Fabric setting 'Enhance admin APIs responses with detailed metadata' is on.

As a Global Administrator:

- Nothing beyond the Power BI module. Enable it in the config (modules.pbisources.enabled: true; modules.pbisources.internalDomains lists your internal DNS suffixes).

As a limited administrator:

- You can do yourself: Nothing alone.
- Ask for: The same Fabric Administrator step as the Power BI module.

How you know it worked: Power BI & Fabric, Optimize, Data sources to migrate lists the sources.

### Power BI gateways and connections

Reads: Each gateway cluster, who holds a role on it (people, groups and apps against the limit of 100 per cluster), and each connection on it with its owners, who else holds access, when it was last used and whether it duplicates another. Names come from Microsoft Graph.

Also needed:

- No Microsoft Entra API permission is needed. In the Fabric admin portal, Tenant settings, Developer settings: add the app's security group to "Service principals can call Fabric public APIs" (the same group as for the read-only admin APIs).
- Then, in Manage connections and gateways, open each gateway to be read, Manage users, and give that security group the Admin role. Admin is the only role that lists every connection on a gateway and who holds each one; it can also change or delete connections, so the app reads only and the group should hold nothing else. A gateway the group holds no role on is not listed. The Fabric API allows 50 calls a minute, so a full read of a few hundred connections takes several minutes.

As a Global Administrator:

- Fabric admin portal, Tenant settings, Service principals can call Fabric public APIs, Specific security groups: add the app's group, Apply. Then Manage connections and gateways, each gateway, Manage users, add the group as Admin. Enable the module in the config (modules.pbigateways.enabled: true).

As a limited administrator:

- You can do yourself: Add the group to a gateway's users if you are an Admin of that gateway.
- Ask for: A Fabric Administrator to add the group to the Fabric public APIs setting.
- Ask for: An Admin of each gateway to add the group as Admin.

How you know it worked: Power BI & Fabric, Govern, Gateways lists each gateway with how many of its places are used.

### Audit log (Purview) and Data Map

Reads: The unified audit feed: Copilot, SharePoint, OneDrive, Teams, Dynamics and Power Platform activity. Optionally the Purview Data Map asset counts.

Permissions:

- - Office 365 Management APIs: ActivityFeed.Read, application permission

Also needed:

- Audit log search must be turned on for the tenant (Microsoft Purview portal, Audit). Content can take up to 12 hours to appear after the first subscription; the feed keeps 7 days.
- Data Map (optional): the app needs the Data Reader role on the root collection, given by a Collection Admin in the Purview governance portal.

As a Global Administrator:

- Granted by the app provisioning step above. Enable the module in the config (modules.purview.enabled: true).

As a limited administrator:

- You can do yourself: Check whether audit search is on (Purview portal, Audit).
- Ask for: Admin consent for ActivityFeed.Read: Application Administrator, Cloud Application Administrator, Privileged Role Administrator or Global Administrator.
- Ask for: A Compliance or Global Administrator to turn audit log search on if it is off.
- Ask for: Optional: a Purview Collection Admin to give the app Data Reader on the root collection.

How you know it worked: The Microsoft 365 and Copilot Activity pages show events after the first full day.

### Azure cost (Copilot Studio and AI)

Reads: Pay-as-you-go cost lines for Power Platform, Copilot Studio and Azure AI, by month.

Permissions:

- - Azure RBAC: Cost Management Reader (on each subscription or billing scope)
- - Azure RBAC: Reader (only to list subscriptions)

Also needed:

- Only what is billed to an Azure subscription appears; prepaid licences do not.

As a Global Administrator:

- Azure portal, the subscription, Access control (IAM), Add role assignment, Cost Management Reader, select the app. Or: az role assignment create --assignee <client-id> --role "Cost Management Reader" --scope /subscriptions/<subscription-id>

As a limited administrator:

- You can do yourself: Nothing alone, unless you are an Owner or User Access Administrator on the subscription.
- Ask for: The subscription Owner or User Access Administrator to assign Cost Management Reader to the app.

How you know it worked: The Spend & capacity page shows Azure lines.

### Purview sensitivity labels

Reads: The organisation's sensitivity label names and settings, and which Microsoft 365 groups and Teams carry a label. Label events (who applied, changed or removed a label) come from the Purview audit and Power BI modules, so switch those on too.

Permissions:

- - Microsoft Graph: InformationProtectionPolicy.Read.All (label definitions), application permission
- - Microsoft Graph: Group.Read.All (labels on groups and Teams; Directory.Read.All also works), application permission

Also needed:

- The label definitions endpoint is documented for application permissions in Microsoft Graph beta: unverified against this tenant. If it is refused, the page still shows labels seen on groups, in the audit log and in Power BI.

As a Global Administrator:

- Entra admin center, App registrations, your app, API permissions, Add a permission, Microsoft Graph, Application permissions, InformationProtectionPolicy.Read.All, then Grant admin consent. Enable the module in the config (modules.labels.enabled: true).

As a limited administrator:

- You can do yourself: Add the permission to your own app registration's list (this does not grant it).
- Ask for: Admin consent for InformationProtectionPolicy.Read.All: Privileged Role Administrator or Global Administrator.

How you know it worked: Power BI & Fabric, Govern, Sensitivity labels lists the labels.

### Azure resource tags

Reads: Subscription, resource group and resource names, types, locations and tags, to show which Azure SQL, storage and data lake resources carry the classification tag. A tag value that looks like a secret is counted and never kept.

Permissions:

- - Azure RBAC: Reader (on each subscription whose resources should be read)

Also needed:

- Reading tags needs Reader, not Cost Management Reader: the cost module's role does not cover it.

As a Global Administrator:

- Azure portal, the subscription, Access control (IAM), Add role assignment, Reader, select the app. Or: az role assignment create --assignee <client-id> --role Reader --scope /subscriptions/<subscription-id>. Enable the module in the config (modules.azuretags.enabled: true).

As a limited administrator:

- You can do yourself: Nothing alone, unless you are an Owner or User Access Administrator on the subscription.
- Ask for: The subscription Owner or User Access Administrator to assign Reader to the app.

How you know it worked: Power BI & Fabric, Govern, Azure resource tags lists the tags.

### Azure overview

Reads: Per subscription: the resource groups and their tags, Azure Advisor recommendations, and daily cost by resource group and service. Each part is read on its own, so a missing role costs only that part.

Permissions:

- - Azure RBAC: Reader (resource groups, tags and Advisor, on each subscription)
- - Azure RBAC: Cost Management Reader (cost by resource group)

Also needed:

- Reader is what lists resources (the resource visualizer), resource groups, tags and Advisor; Cost Management Reader reads cost. Showing whether an Azure Fabric capacity is running needs nothing more.
- To pause and resume a capacity from Platform Manager: give the app a custom role with Microsoft.Fabric/capacities/read, suspend/action and resume/action on that capacity's resource group, then set fabricControl.enabled, name the capacity in fabricControl.capacities and its subscription in fabricControl.subscriptions (pausing is refused anywhere else). Monitoring Reader and Security Reader are for later views (activity log, Defender).

As a Global Administrator:

- Azure portal, the subscription, Access control (IAM), Add role assignment, Reader and Cost Management Reader, select the app. Or: az role assignment create --assignee <client-id> --role Reader --scope /subscriptions/<subscription-id>. Enable the module in the config (modules.azure.enabled: true).

As a limited administrator:

- You can do yourself: Nothing alone, unless you are an Owner or User Access Administrator on the subscription.
- Ask for: The subscription Owner or User Access Administrator to assign Reader and Cost Management Reader to the app.

How you know it worked: Azure, Summary lists the subscriptions, resource groups and Advisor findings.

### Tableau (optional)

Reads: Users by site role and last sign-in age, workbook and data source counts and sizes, and how much each workbook is viewed. The Fabric planner uses it to add the Tableau people, storage and migration effort to the plan.

Permissions:

- - Tableau: A personal access token owned by a site administrator (any other token sees only the content it may open)

Also needed:

- Tableau Server or Tableau Cloud: set tableau.server to its https address. The REST API must be reachable from the server running Platform Manager.
- Field names such as the workbook size unit are from Tableau's documentation and unverified against this server.
- Without a connection, the Tableau team's data source export (DS Name, DS Owner, Parent Type, Parent Name, Effective Project Name, View Name) can be imported on the Tableau estate page (Power BI & Fabric, Optimize). It is assessed for the move to Fabric and feeds the planner; it holds no sizes, use or viewers.

As a Global Administrator:

- In Tableau: your account settings, Personal Access Tokens, create a token (a site administrator's token sees every user and workbook).
- Run scripts\Save-TableauCredential.ps1 as the account that runs Platform Manager: it asks for the token name and secret and keeps them encrypted for that account. Set tableau.server (and tableau.site if not the Default site) and modules.tableau.enabled in the config, then restart.

As a limited administrator:

- You can do yourself: Create a personal access token for your own Tableau account (it sees what you can open).
- Ask for: A Tableau site administrator to create the token, or to make your account a site administrator, so every user and workbook is counted.

How you know it worked: The Fabric planner shows a Tableau section with users, workbooks and storage.

### ServiceNow tickets and contracts (optional)

Reads: Incidents, requested items, changes and problems assigned to the groups your account belongs to (counts, states, priorities, categories, timings; ticket text is used only to count topics and is not kept), and the vendor and contract records the account may read.

Permissions:

- - ServiceNow: Read access to the tables you want (itil gives most ticket tables; Contract Management and vendor tables need their own roles) (decided by ServiceNow's own access rules)

Also needed:

- Your own ServiceNow account is enough to start: the Tables page shows exactly what it can read. A table it cannot read is reported, never worked around.
- Your instance must allow REST with a user name and password for the account. If it only allows single sign-on, ask the ServiceNow administrators for a read-only integration user or an OAuth client, or upload report exports on the Renewal documents tab instead.

As a Global Administrator:

- Set servicenow.instance in the config (https://<name>.service-now.com) and modules.servicenow.enabled true.
- Run scripts\Save-ServiceNowCredential.ps1 as the account that runs Platform Manager: it asks for the user name and password and keeps them encrypted for that account. Restart the service.

As a limited administrator:

- You can do yourself: Use your own ServiceNow account, with the access your assignment groups already give you.
- You can do yourself: Export any list or report to CSV or Excel and upload it on the Renewal documents tab: no credentials are needed.
- Ask for: If REST access is refused: a ServiceNow administrator to allow it for your account, or to create a read-only integration user.
- Ask for: For Contract Management and vendor data: the ServiceNow contract owner to grant read access to the contract and company tables.

How you know it worked: The ServiceNow page lists the tables this account can read and your groups' ticket figures.

### Data Lake history (optional)

Reads: Writes daily snapshots to a storage account so history outlives the 30-day and 7-day source limits.

Permissions:

- - Azure RBAC: Storage Blob Data Contributor (on the storage account or container (hierarchical namespace on))

As a Global Administrator:

- Azure portal, the storage account, Access control (IAM), Add role assignment, Storage Blob Data Contributor, select the app.

As a limited administrator:

- You can do yourself: Nothing alone, unless you own the storage account.
- Ask for: The storage account Owner or User Access Administrator to assign Storage Blob Data Contributor.

How you know it worked: Files appear under the snapshots path after a sync.

### AI agents (optional)

Reads: Nothing from Microsoft 365. This is where the AI Builder and Ask agents run their model.

Permissions:

- - Azure RBAC: Cognitive Services OpenAI User (only for Azure OpenAI with Entra sign-in; not needed for a local model or an API key)

Also needed:

- Free and private: install Ollama on the server and set ai.provider to local. Nothing leaves the machine.
- Azure: create an Azure OpenAI or Foundry deployment in your own tenant and set foundry.azure in the config.

As a Global Administrator:

- Local: ollama pull qwen2.5:7b-instruct, then set ai in the config (see the Models page).
- Azure: create the resource and deployment, assign Cognitive Services OpenAI User to the app.

As a limited administrator:

- You can do yourself: Run a local model with no permission from anyone.
- Ask for: The resource Owner to assign Cognitive Services OpenAI User, or to give you an API key for the deployment.

How you know it worked: The Models page lists the model as Ready.

## Sign-in for your people

### Sign in with Microsoft Entra (recommended for cloud and Linux hosts)

You need:

- An https address people open (Microsoft only accepts http for localhost), for example https://platform.yourcompany.com
- A client secret, kept in the environment variable named in tenant.secretEnv (never in the file)

As a Global Administrator:

- Run: python tools/configure_sso.py --public-url https://<your-address> --apply  (adds the redirect address, creates the Admin, Contracts and User app roles, and prints the sso section for the config).
- Add --admin-group "<group name>" to give a group the Admin role (needs Entra ID P1), and --require-assignment so only people with a role can sign in.

As a limited administrator:

- You can do yourself: Create the app registration (see the first card) if you hold Application Administrator, Cloud Application Administrator or Application Developer (or any user, when the tenant lets users register applications).
- You can do yourself: Add the redirect address and create the client secret on your own app.
- Ask for: Nothing needs consent: signing in uses the delegated openid and profile permissions, which need no administrator.
- Ask for: Optional: group assignment to the app roles needs Entra ID P1 and an administrator who can assign groups to enterprise applications.

### Sign in with Windows (domain-joined Windows host only)

You need:

- The server runs on Windows, joined to the domain

As a Global Administrator:

- No Entra change and no certificate. Set sso.enabled true and sso.mode "windows" and list who holds each role.

As a limited administrator:

- You can do yourself: Everything: it needs no Entra permission.
- Ask for: Only that the host is joined to the domain and the people's Windows accounts may sign in over the network.

## Ready-to-send request (all data sources)

```text
Subject: Request: read-only access for Platform Manager (admin dashboard for Microsoft 365, Power Platform and Copilot)

Hello,

We are connecting Platform Manager, an internal administration dashboard, to our tenant. It only reads: it never changes a user, a licence, a flow, a site or a document. It runs as a single-tenant app registration, signs in with a client secret kept outside the code, and every permission can be removed at any time by deleting the app registration.

Why: one view of licences, usage, governance and AI spend, so seats and risks are found by data instead of by guesswork.

1. The app registration
   What it reads: Nothing. This is the identity Platform Manager signs in with: one single-tenant app registration, its client secret and the permissions below.
   Who can grant it: Ask for the application permissions to be granted admin consent (see each data source below): that needs Privileged Role Administrator or Global Administrator for Microsoft Graph, and Application Administrator, Cloud Application Administrator, Privileged Role Administrator or Global Administrator for the rest.
   How: Run: python tools/provision_entra_app.py --tenant <tenant-id>  (signs you in with a device code, creates the app, grants the Graph, Power BI and Office 365 Management permissions, and saves the secret on this machine).
   How: Or on Windows PowerShell: .\scripts\Initialize-EntraApp.ps1 -TenantId <tenant-id> -SaveSecret

2. Licences, people and groups
   What it reads: Licence plans and who holds them, the directory (name, department, title, enabled), last sign-in, and on demand a person's groups.
   Permissions:
   - Microsoft Graph: User.Read.All, application permission
   - Microsoft Graph: Organization.Read.All, application permission
   - Microsoft Graph: AuditLog.Read.All, application permission
   - Microsoft Graph: Directory.Read.All, application permission
   - Microsoft Graph: Reports.Read.All (optional), application permission
   - Microsoft Graph: Group.Read.All (optional), application permission
   - Microsoft Graph: RoleManagement.Read.Directory (optional), application permission
   - Microsoft Graph: Policy.Read.All (optional) (Issue triage: lets it read conditional access and cross-tenant access settings), application permission
   Also: Microsoft Entra ID P1 or P2: last sign-in (signInActivity) is only returned with it; without it the module still reads everything else.
   Who can grant it: Admin consent for the Microsoft Graph application permissions: Privileged Role Administrator or Global Administrator.
   How: Granted by the app provisioning step above, or: Entra admin center, App registrations, your app, API permissions, Add a permission, Microsoft Graph, Application permissions, tick the ones listed, then Grant admin consent.

3. Power Platform sign-ins
   What it reads: Entra sign-in logs for the Power Apps and Power Automate maker portals (30 days are kept by Entra).
   Permissions:
   - Microsoft Graph: AuditLog.Read.All, application permission
   - Microsoft Graph: Directory.Read.All, application permission
   Also: Microsoft Entra ID P1 or P2 for sign-in logs.
   Who can grant it: The same Graph consent as Licensing: nothing extra.
   How: Covered by the Licensing permissions.

4. Dynamics 365 sign-ins
   What it reads: Who signed in to Dataverse (interactive and non-interactive) from the Entra sign-in logs.
   Permissions:
   - Microsoft Graph: AuditLog.Read.All, application permission
   Also: Entra ID P1 or P2.
   Also: No permission at all is needed if an administrator downloads the Entra sign-in log (CSV or JSON) and you upload it on the Renewal documents tab of Validate renewal decisions.
   Who can grant it: A sign-in log download for the last 30 days from someone with the Reports Reader role or above.
   How: Covered by the Licensing permissions; switch the module on in the config (modules.productusage.enabled).

5. Guest sign-in frequency errors
   What it reads: Guests refused with errors 70043 and 70044 (a conditional access sign-in frequency check) from the Entra sign-in logs: who, how often, in which app and from which organisation. Triage an issue uses it as evidence.
   Permissions:
   - Microsoft Graph: AuditLog.Read.All, application permission
   - Microsoft Graph: Policy.Read.All (optional: lets Triage show the conditional access policies themselves), application permission
   Also: Entra ID P1 or P2.
   Also: Without Policy.Read.All the sign-in log does not name the policy or its interval; Triage then shows the observed gap between forced sign-ins as an estimate.
   Who can grant it: Admin consent for Policy.Read.All, if the policy itself should be shown.
   How: AuditLog.Read.All is covered by the Licensing permissions; switch the module on in the config (modules.guestauth.enabled).
   How: Policy.Read.All: add it to the app registration and grant admin consent.

6. Power Platform inventory
   What it reads: Environments, cloud flows, canvas apps, connections, custom connectors and DLP policies. Also feeds capacity and flow failure history.
   Permissions:
   - Microsoft Graph: Directory.Read.All (owner names), application permission
   Also: The app must be registered as a Power Platform management app: New-PowerAppManagementApp -ApplicationId <client-id>. Microsoft requires a Power Platform Administrator (or Global Administrator) to run it. This is not an Entra permission.
   Who can grant it: A Power Platform Administrator (or Global Administrator) to run the management app registration above.
   How: Run: .\scripts\Register-ManagementApp.ps1 -ApplicationId <client-id>   (Windows PowerShell; signs you in as the Power Platform administrator).
   How: Or in any PowerShell: Install-Module Microsoft.PowerApps.Administration.PowerShell; Add-PowerAppsAccount; New-PowerAppManagementApp -ApplicationId <client-id>

7. Dataverse flow runs (optional)
   What it reads: Flow run history for solution-aware flows, per environment, about 28 days.
   Also: An application user for the app in each Dataverse environment you want read, with a security role that can read flow runs (start with System Customizer; move to System Administrator only if the module still reports 403).
   Who can grant it: The Environment Admin of each other environment to add the application user.
   How: Run: .\scripts\Add-DataverseAppUser.ps1 -ApplicationId <client-id> -EnvironmentId <env-id> -WhatIf   (review, then run without -WhatIf).

8. Power BI and Fabric
   What it reads: Capacities, workspaces and their contents, and tenant activity events.
   Permissions:
   - Power BI Service: Tenant.Read.All, application permission
   Also: In the Fabric admin portal, Tenant settings: turn on "Service principals can use read-only admin APIs" and apply it to a security group that contains the app. Changing tenant settings needs the Fabric Administrator role.
   Also: Optional, to look up gateway and connection names when diagnosing a model: also add that group to "Service principals can call Fabric public APIs", then give the group a role on each gateway to be read. Without a role it reads nothing, and a gateway Admin role can also change connections, so grant it only where that is acceptable.
   Who can grant it: Admin consent for Tenant.Read.All: Application Administrator, Cloud Application Administrator, Privileged Role Administrator or Global Administrator.; A Fabric Administrator to enable the read-only admin API setting for your security group.
   How: Granted by the app provisioning step above; then in the Fabric admin portal enable the setting and add the app's security group.

9. Power BI data sources (for the Fabric move)
   What it reads: For each model in a shared workspace, the data sources it connects to (type, server or path, database, gateway or not). Power BI does not report how large a source is, so sizes are entered or imported by an administrator.
   Permissions:
   - Power BI Service: Tenant.Read.All (the same as the Power BI module), application permission
   Also: Power BI limits this call to a few hundred an hour, so the first full read takes several syncs; it carries on where it stopped.
   Also: The tenant scanner would be faster but returns no data source detail until the Fabric setting 'Enhance admin APIs responses with detailed metadata' is on.
   Who can grant it: The same Fabric Administrator step as the Power BI module.
   How: Nothing beyond the Power BI module. Enable it in the config (modules.pbisources.enabled: true; modules.pbisources.internalDomains lists your internal DNS suffixes).

10. Power BI gateways and connections
   What it reads: Each gateway cluster, who holds a role on it (people, groups and apps against the limit of 100 per cluster), and each connection on it with its owners, who else holds access, when it was last used and whether it duplicates another. Names come from Microsoft Graph.
   Also: No Microsoft Entra API permission is needed. In the Fabric admin portal, Tenant settings, Developer settings: add the app's security group to "Service principals can call Fabric public APIs" (the same group as for the read-only admin APIs).
   Also: Then, in Manage connections and gateways, open each gateway to be read, Manage users, and give that security group the Admin role. Admin is the only role that lists every connection on a gateway and who holds each one; it can also change or delete connections, so the app reads only and the group should hold nothing else. A gateway the group holds no role on is not listed. The Fabric API allows 50 calls a minute, so a full read of a few hundred connections takes several minutes.
   Who can grant it: A Fabric Administrator to add the group to the Fabric public APIs setting.; An Admin of each gateway to add the group as Admin.
   How: Fabric admin portal, Tenant settings, Service principals can call Fabric public APIs, Specific security groups: add the app's group, Apply. Then Manage connections and gateways, each gateway, Manage users, add the group as Admin. Enable the module in the config (modules.pbigateways.enabled: true).

11. Audit log (Purview) and Data Map
   What it reads: The unified audit feed: Copilot, SharePoint, OneDrive, Teams, Dynamics and Power Platform activity. Optionally the Purview Data Map asset counts.
   Permissions:
   - Office 365 Management APIs: ActivityFeed.Read, application permission
   Also: Audit log search must be turned on for the tenant (Microsoft Purview portal, Audit). Content can take up to 12 hours to appear after the first subscription; the feed keeps 7 days.
   Also: Data Map (optional): the app needs the Data Reader role on the root collection, given by a Collection Admin in the Purview governance portal.
   Who can grant it: Admin consent for ActivityFeed.Read: Application Administrator, Cloud Application Administrator, Privileged Role Administrator or Global Administrator.; A Compliance or Global Administrator to turn audit log search on if it is off.; Optional: a Purview Collection Admin to give the app Data Reader on the root collection.
   How: Granted by the app provisioning step above. Enable the module in the config (modules.purview.enabled: true).

12. Azure cost (Copilot Studio and AI)
   What it reads: Pay-as-you-go cost lines for Power Platform, Copilot Studio and Azure AI, by month.
   Permissions:
   - Azure RBAC: Cost Management Reader (on each subscription or billing scope)
   - Azure RBAC: Reader (only to list subscriptions)
   Also: Only what is billed to an Azure subscription appears; prepaid licences do not.
   Who can grant it: The subscription Owner or User Access Administrator to assign Cost Management Reader to the app.
   How: Azure portal, the subscription, Access control (IAM), Add role assignment, Cost Management Reader, select the app. Or: az role assignment create --assignee <client-id> --role "Cost Management Reader" --scope /subscriptions/<subscription-id>

13. Purview sensitivity labels
   What it reads: The organisation's sensitivity label names and settings, and which Microsoft 365 groups and Teams carry a label. Label events (who applied, changed or removed a label) come from the Purview audit and Power BI modules, so switch those on too.
   Permissions:
   - Microsoft Graph: InformationProtectionPolicy.Read.All (label definitions), application permission
   - Microsoft Graph: Group.Read.All (labels on groups and Teams; Directory.Read.All also works), application permission
   Also: The label definitions endpoint is documented for application permissions in Microsoft Graph beta: unverified against this tenant. If it is refused, the page still shows labels seen on groups, in the audit log and in Power BI.
   Who can grant it: Admin consent for InformationProtectionPolicy.Read.All: Privileged Role Administrator or Global Administrator.
   How: Entra admin center, App registrations, your app, API permissions, Add a permission, Microsoft Graph, Application permissions, InformationProtectionPolicy.Read.All, then Grant admin consent. Enable the module in the config (modules.labels.enabled: true).

14. Azure resource tags
   What it reads: Subscription, resource group and resource names, types, locations and tags, to show which Azure SQL, storage and data lake resources carry the classification tag. A tag value that looks like a secret is counted and never kept.
   Permissions:
   - Azure RBAC: Reader (on each subscription whose resources should be read)
   Also: Reading tags needs Reader, not Cost Management Reader: the cost module's role does not cover it.
   Who can grant it: The subscription Owner or User Access Administrator to assign Reader to the app.
   How: Azure portal, the subscription, Access control (IAM), Add role assignment, Reader, select the app. Or: az role assignment create --assignee <client-id> --role Reader --scope /subscriptions/<subscription-id>. Enable the module in the config (modules.azuretags.enabled: true).

15. Azure overview
   What it reads: Per subscription: the resource groups and their tags, Azure Advisor recommendations, and daily cost by resource group and service. Each part is read on its own, so a missing role costs only that part.
   Permissions:
   - Azure RBAC: Reader (resource groups, tags and Advisor, on each subscription)
   - Azure RBAC: Cost Management Reader (cost by resource group)
   Also: Reader is what lists resources (the resource visualizer), resource groups, tags and Advisor; Cost Management Reader reads cost. Showing whether an Azure Fabric capacity is running needs nothing more.
   Also: To pause and resume a capacity from Platform Manager: give the app a custom role with Microsoft.Fabric/capacities/read, suspend/action and resume/action on that capacity's resource group, then set fabricControl.enabled, name the capacity in fabricControl.capacities and its subscription in fabricControl.subscriptions (pausing is refused anywhere else). Monitoring Reader and Security Reader are for later views (activity log, Defender).
   Who can grant it: The subscription Owner or User Access Administrator to assign Reader and Cost Management Reader to the app.
   How: Azure portal, the subscription, Access control (IAM), Add role assignment, Reader and Cost Management Reader, select the app. Or: az role assignment create --assignee <client-id> --role Reader --scope /subscriptions/<subscription-id>. Enable the module in the config (modules.azure.enabled: true).

16. Tableau (optional)
   What it reads: Users by site role and last sign-in age, workbook and data source counts and sizes, and how much each workbook is viewed. The Fabric planner uses it to add the Tableau people, storage and migration effort to the plan.
   Permissions:
   - Tableau: A personal access token owned by a site administrator (any other token sees only the content it may open)
   Also: Tableau Server or Tableau Cloud: set tableau.server to its https address. The REST API must be reachable from the server running Platform Manager.
   Also: Field names such as the workbook size unit are from Tableau's documentation and unverified against this server.
   Also: Without a connection, the Tableau team's data source export (DS Name, DS Owner, Parent Type, Parent Name, Effective Project Name, View Name) can be imported on the Tableau estate page (Power BI & Fabric, Optimize). It is assessed for the move to Fabric and feeds the planner; it holds no sizes, use or viewers.
   Who can grant it: A Tableau site administrator to create the token, or to make your account a site administrator, so every user and workbook is counted.
   How: In Tableau: your account settings, Personal Access Tokens, create a token (a site administrator's token sees every user and workbook).
   How: Run scripts\Save-TableauCredential.ps1 as the account that runs Platform Manager: it asks for the token name and secret and keeps them encrypted for that account. Set tableau.server (and tableau.site if not the Default site) and modules.tableau.enabled in the config, then restart.

17. ServiceNow tickets and contracts (optional)
   What it reads: Incidents, requested items, changes and problems assigned to the groups your account belongs to (counts, states, priorities, categories, timings; ticket text is used only to count topics and is not kept), and the vendor and contract records the account may read.
   Permissions:
   - ServiceNow: Read access to the tables you want (itil gives most ticket tables; Contract Management and vendor tables need their own roles) (decided by ServiceNow's own access rules)
   Also: Your own ServiceNow account is enough to start: the Tables page shows exactly what it can read. A table it cannot read is reported, never worked around.
   Also: Your instance must allow REST with a user name and password for the account. If it only allows single sign-on, ask the ServiceNow administrators for a read-only integration user or an OAuth client, or upload report exports on the Renewal documents tab instead.
   Who can grant it: If REST access is refused: a ServiceNow administrator to allow it for your account, or to create a read-only integration user.; For Contract Management and vendor data: the ServiceNow contract owner to grant read access to the contract and company tables.
   How: Set servicenow.instance in the config (https://<name>.service-now.com) and modules.servicenow.enabled true.
   How: Run scripts\Save-ServiceNowCredential.ps1 as the account that runs Platform Manager: it asks for the user name and password and keeps them encrypted for that account. Restart the service.

18. Data Lake history (optional)
   What it reads: Writes daily snapshots to a storage account so history outlives the 30-day and 7-day source limits.
   Permissions:
   - Azure RBAC: Storage Blob Data Contributor (on the storage account or container (hierarchical namespace on))
   Who can grant it: The storage account Owner or User Access Administrator to assign Storage Blob Data Contributor.
   How: Azure portal, the storage account, Access control (IAM), Add role assignment, Storage Blob Data Contributor, select the app.

19. AI agents (optional)
   What it reads: Nothing from Microsoft 365. This is where the AI Builder and Ask agents run their model.
   Permissions:
   - Azure RBAC: Cognitive Services OpenAI User (only for Azure OpenAI with Entra sign-in; not needed for a local model or an API key)
   Also: Free and private: install Ollama on the server and set ai.provider to local. Nothing leaves the machine.
   Also: Azure: create an Azure OpenAI or Foundry deployment in your own tenant and set foundry.azure in the config.
   Who can grant it: The resource Owner to assign Cognitive Services OpenAI User, or to give you an API key for the deployment.
   How: Local: ollama pull qwen2.5:7b-instruct, then set ai in the config (see the Models page).
   How: Azure: create the resource and deployment, assign Cognitive Services OpenAI User to the app.

Please reply with: confirmation of what was granted. Do not send the client secret by email: the person who created it keeps it, or shares it through the company password vault.
Contact: <your name and team>

Thank you.
```

## Ready-to-send request (Microsoft Entra sign-in)

```text
Subject: Request: Microsoft Entra sign-in for Platform Manager

Please create (or confirm) a single-tenant app registration named "Platform Manager" so people can sign in to Platform Manager with their work account:

1. Authentication: add a Web platform redirect URI: https://<address people open>/auth/callback
2. API permissions: delegated Microsoft Graph openid and profile only (no administrator consent is needed).
3. Certificates and secrets: create a client secret (6 months) and give it to the application owner through the password vault, not by email.
4. Optional roles: define app roles Admin, Contracts and User (value = the same words), and assign them to the groups that should hold them (assigning groups needs Entra ID P1).
5. Optional: turn on "Assignment required" so only assigned people can sign in at all.

Please send back: the Application (client) ID and the Directory (tenant) ID.

Thank you.
```

## Service-ticket fields

| Field | Suggested text |
| --- | --- |
| Short description | Grant read-only application permissions to Platform Manager |
| Category | Identity and access / Application registration |
| Business justification | Administrators need one read-only view of Microsoft 365, Power Platform, Power BI and Copilot licences, usage and governance to remove unused licences and find risks. |
| Risk statement | Read-only permissions only. Single-tenant app registration. Client secret stored outside the code (environment variable or encrypted store), 6 month lifetime, renewable. Revocable by deleting the app registration. No end-user data is written back. |
| Data accessed | Licence and directory metadata, sign-in and audit activity records (who, what, when), no message, file or chat content. |
| Requested by | <your name> |
