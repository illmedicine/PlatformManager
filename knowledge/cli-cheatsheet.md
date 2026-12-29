# CLI cheat sheet

Tools present on this machine: `pac` (VS Code Power Platform Tools extension), PowerShell 5.1, Python 3, Microsoft.Graph PowerShell 2.41.2. Not installed: node, npm, git, pwsh, az, m365.

## pac
```powershell
pac auth create --name PROD --environment <env-url-or-id>   # sign in
pac auth list ; pac auth select --index 1
pac admin list                                              # environments you can administer
pac solution init --publisher-name MyOrg --publisher-prefix myorg --outputDirectory .\solutions\MySolution
pac solution export --name <Name> --path .\out\<Name>.zip --managed false
pac solution unpack --zipfile .\out\<Name>.zip --folder .\solutions\<Name>
pac solution pack   --zipfile .\out\<Name>.zip --folder .\solutions\<Name>
pac solution import --path .\out\<Name>.zip --environment <env-id>
pac connector list ; pac connection list
```
Solution flows and canvas apps are source-controlled by unpacking the solution; edit the unpacked JSON/YAML, pack, import.

## Admin module
```powershell
Install-Module Microsoft.PowerApps.Administration.PowerShell -Scope CurrentUser
Add-PowerAppsAccount -Endpoint prod
Get-AdminPowerAppEnvironment ; Get-AdminFlow -EnvironmentName <env> ; Get-AdminPowerApp -EnvironmentName <env>
Get-DlpPolicy
Set-AdminFlowOwnerRole -EnvironmentName <env> -FlowName <id> -RoleName CanEdit -PrincipalType User -PrincipalObjectId <oid>
Set-AdminPowerAppOwner -AppName <id> -EnvironmentName <env> -AppOwner <oid>
```

## Graph PowerShell
```powershell
Connect-MgGraph -Scopes Organization.Read.All,User.Read.All,AuditLog.Read.All -NoWelcome
Get-MgSubscribedSku | Where-Object { $_.ServicePlans.ServicePlanName -match 'FLOW|POWERAPPS' }
```

## Gotchas
- Windows PowerShell 5.1: `ConvertTo-Json`/`Set-Content -Encoding UTF8` write a BOM; the Python server reads configs as `utf-8-sig`.
- Scripts run from a UNC path may be blocked by execution policy: `Unblock-File` or copy to a local folder.
- `pac` commands that change an environment should be run against Test first.
