# Microsoft 365 admin center, Entra and Exchange

## Where things live
admin.microsoft.com is the Microsoft 365 admin center: Users, Teams and groups, Billing, Settings, Roles. entra.microsoft.com is Microsoft Entra: identity, groups, apps, Conditional Access. admin.exchange.microsoft.com is the Exchange admin center: mailboxes, mail flow, recipients. admin.teams.microsoft.com is the Teams admin center. Many pages are reachable from Show all in the admin center navigation.

## Add a user
Admin center: Users, Active users, Add a user. Enter first name, last name, display name and username (the domain is chosen from a dropdown), then Next. Choose a location and assign licences (Licenses and apps), then Next. Roles default to No admin access. Review and Finish adding. Entra: Users, All users, New user, Create new user, with the same basics plus a password. Always check the username spelling and domain.

## Assign or remove a licence
Active users, select the person, Licenses and apps. Tick or untick products and the apps under each, then Save changes. A person needs a Usage location before a licence can be assigned. Removing a licence removes the service data after a retention period for some services, so confirm with the owner first.

## Create a group
Admin center: Teams and groups, Active teams and groups, Add a group. Types: Microsoft 365 (shared mailbox, calendar, files, Teams), Distribution list, Mail-enabled security, Security. Choose the type, name and description, an owner, and members, then Create. Security groups in Entra: Groups, New group, choose Security, name, owners, members. Dynamic membership needs a rule and Entra ID P1.

## Shared mailbox
Exchange admin center: Recipients, Mailboxes, Add a shared mailbox, name, email address, Create. Then open it, Members, Edit, and add people for Read and manage (Full Access) and Send as. Permissions can take up to an hour to show in Outlook.

## Roles and admin access
Admin center: Roles, Role assignments or Users, select the person, Manage roles. Give the least privileged role that fits (for example User Administrator, Helpdesk Administrator). Global Administrator is for very few people. In Entra, privileged roles may be eligible through Privileged Identity Management instead of permanent.

## App registration and enterprise apps
Entra, App registrations, New registration: name, supported account types, redirect URI, Register. Under Certificates and secrets create a client secret and copy the value immediately. API permissions, Add a permission, choose Microsoft Graph, then Delegated or Application permissions, then Grant admin consent. Enterprise applications lists the service principals and who is assigned.

## Conditional Access
Entra, Protection, Conditional Access, Policies, New policy. Name it, select users and groups, target resources, conditions and Grant controls (for example Require multifactor authentication). Always set the policy to Report-only first, exclude a break-glass account, and check the sign-in logs before turning it On.

## Teams admin tasks
Teams admin center: Teams, Manage teams to find and manage teams; Users, Manage users for per-person settings; Teams apps, Manage apps and Setup policies for which apps appear. Policy changes take time to apply, sometimes hours.

## Reading logs and reports
Entra: Monitoring, Sign-in logs and Audit logs; filter by user, date, status. Admin center: Reports, Usage for activity reports. Purview portal for audit search. Allow time for recent events to appear.

## Common mistakes
Choosing a user with a similar name. Forgetting the usage location before licensing. Turning a Conditional Access policy straight to On without testing. Creating a Microsoft 365 group when a security group was meant, or the reverse. Assuming changes are instant: permissions and policies can take time to propagate.
