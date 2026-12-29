# Dataverse and Dynamics 365 (maker portal)

## Where to start
In make.powerapps.com choose the environment, then Tables on the left. Dataverse holds tables, columns, relationships, business rules, forms, views and security. Custom work belongs in a solution so it can be moved between environments: choose Solutions, New solution, enter name, display name, publisher, and version, Create.

## Create a table
Tables, New table, choose New table (or Get data from Excel or a file). Enter display name and plural name; the schema name is created from it with the publisher prefix. Advanced options set the primary column, ownership (User or team owned versus Organization owned), and whether to track changes or enable attachments. Save.

## Add a column
Open the table, Columns, New column. Enter display name, choose Data type (Text, Choice, Number, Date and time, Lookup, Currency, File, Image, Yes/No, Autonumber), set Required, then Save. Choice columns can use a new or existing choice set. Calculated and rollup columns use formulas defined in the column settings.

## Relationships
Open the table, Relationships, New relationship, choose One-to-many, Many-to-one or Many-to-many. Pick the related table. A lookup column is created on the many side. Many-to-many creates an intersect table.

## Forms and views
Open the table, then Forms or Views. A main form is what people edit in model-driven apps: drag columns onto the form canvas, set the label and required level, then Save and Publish. A view chooses columns, sort and filters shown in lists. Quick find views control search.

## Business rules
Table, Business rules, Add business rule. Add a condition and actions such as Set field value, Set business required, Show or hide a field, Show error message. Choose a scope (Entity or a specific form). Save, then Activate.

## Security roles
Settings, Users and permissions, Security roles in the Power Platform admin center (admin.powerplatform.microsoft.com), Environments, the environment, Settings. A role sets privileges per table at levels: None, User, Business Unit, Parent-Child Business Unit, Organization. Give the minimum level. Assign roles to a user in the environment Users list, Manage security roles.

## Import and export data
Table, Import, Import data from Excel or Import data from CSV, then map columns and Import. Check the mapping of lookup and choice columns. Export is Export data from the table's toolbar.

## Solutions
Add existing items to a solution with Add existing, choose the table, flow or app. Publish all customizations after changes to tables and forms. Export as Managed to deploy to production and Unmanaged to share development work. Do not edit managed solution components in production.

## Dynamics 365 apps
Sales, Customer Service and other model-driven apps open from make.powerapps.com, Apps, or from the environment's apps list. Customise their tables and forms in a solution rather than directly in the default solution.

## Common mistakes
Building in the default solution. Forgetting to publish customizations. Choosing a wrong data type and needing to recreate the column. Over-granting Organization level privileges. Changing a column's schema name after flows and apps use it.
