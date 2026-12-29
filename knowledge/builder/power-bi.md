# Power BI and Fabric (browser)

## Where to start
Go to app.powerbi.com. The left navigation has Home, Create, Browse, OneLake, Apps, Workspaces. A workspace holds semantic models (datasets), reports, dashboards and other items. Choose the workspace from Workspaces before creating items so they are saved in the right place. Creating or editing needs a licence that permits it (Pro, Premium Per User, or a Fabric or Premium capacity).

## Create a workspace
Choose Workspaces, then New workspace. Give it a name and description, optionally choose a licence mode or capacity, and Apply or Save. Add people under Manage access: Admin, Member, Contributor, Viewer. Give people the lowest role that does the job; Viewer for read only.

## Bring in data
Choose Create (or New, then Report), then Pick a published semantic model, Paste or manually enter data, or Upload a file (Excel, CSV). For a database or cloud source use Get data, then Dataflow or the connectors available in the browser, or build the model in Power BI Desktop and publish it. Power BI Desktop is a Windows app, not available in the browser.

## Build a report in the browser
Open a report and choose Edit. The right side shows Filters, Visualizations and Data (fields). Click a visual type in Visualizations to add it, then tick fields in the Data pane or drag them into the wells (Axis, Values, Legend, Small multiples). Choose a different visual type with the icons. Use Format visual (the paint roller) for titles, colours, data labels and axes. Use the page tabs at the bottom to add pages.

## Measures and model changes
In the browser, choose the semantic model, Open data model (or Edit data model) to add relationships and New measure. Type DAX in the formula bar, for example Total Sales = SUM(Sales[Amount]). Tables and column names with spaces need single quotes in DAX: 'Sales Table'[Amount]. A measure is created in a table but returns a calculation, not a column.

## Filters, slicers and interactions
Add a Slicer visual and choose a field to give report readers a filter. The Filters pane applies a filter to a visual, a page, or all pages. Choose Edit interactions from the Format menu to control whether one visual filters another.

## Save, publish and share
Save from the File menu. In the service the report is saved to the workspace as you work. Share uses Share, then enter people or groups and choose whether they can reshare or build on the content. Publishing an app (Apps, Create app in the workspace) bundles reports for a wider audience.

## Refresh
Open the workspace, find the semantic model, choose its three-dot menu, then Settings. Under Data source credentials sign in to each source; under Scheduled refresh turn refresh on and choose times and time zone. A gateway is required for on-premises sources; select the gateway under Gateway and cloud connections. Choose Refresh now to test.

## Row-level security
In the semantic model choose the three-dot menu, Security, then add a role with a DAX filter for the table, for example [Region] = "West". Then add members to the role. Test as a role from the same screen. Workspace Admin, Member and Contributor bypass row-level security because they can edit.

## Dashboards
A dashboard is a one-page canvas of tiles pinned from reports. Open a report visual, choose the pin icon, then choose an existing or a new dashboard. Dashboards do not edit data; they link back to the report.

## Common mistakes
Creating a report in My workspace by accident. Missing credentials after publishing so refresh fails. Putting a measure on an axis as if it were a column. Forgetting quotes around table names with spaces in DAX. Expecting Desktop-only features (some transformations, composite models) to work in the browser.
