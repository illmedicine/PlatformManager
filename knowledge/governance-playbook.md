# Governance playbook

What each dashboard finding means and the usual fix. Write actions are PowerShell, run by the admin, with `-WhatIf` first where supported.

| Finding | Why it matters | Fix |
|---|---|---|
| Suspended flows | Platform turned them off (broken connection, licence, throttling). `suspensionReason` says why. | Contact owner; re-authorise connection; or take ownership with `Set-AdminFlowOwnerRole` then repair. |
| Flows or apps with a disabled/deleted owner | Orphaned; connections run as the departed user. | `Set-AdminFlowOwnerRole` / `Set-AdminPowerAppOwner` to a team owner; replace connections with a service account. |
| Connections in error | Runs fail silently until someone looks. | Owner re-signs in; or delete the connection if unused. |
| Flows stopped 90+ days | Clutter and licence exposure. | Notify owner, then remove. |
| Assets in default environment | Everyone can create here; hardest to govern. | Move to managed environments; restrict creation of environments and use DLP on Default. |
| No tenant-wide DLP policy | Any connector combination is allowed. | Create a tenant policy (Business/Non-business/Blocked) in the admin center, then environment exceptions. |
| Inactive licence holders | Paid seats unused. | See `licensing.md`. |

## Environment strategy to aim for
Default (restricted) -> Dev per team/maker (Developer type) -> Test -> Prod (managed). Solutions move between them with `pac solution export/import`.

## Questions to answer with the dashboard each week
1. What is new since last week (flows, apps, connections)?
2. Who owns the suspended and orphaned items, and by when are they fixed?
3. Which connectors are used that DLP does not cover?
4. How many Premium seats are idle?
