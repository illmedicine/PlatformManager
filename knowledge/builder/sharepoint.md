# SharePoint Online

## Orientation
A site holds lists, libraries and pages. Site contents (left navigation or the gear menu) lists everything on the site. The gear at the top right opens Settings with Site information, Site permissions, Site contents, and, in the same menu, links to classic settings pages. A list or library has its own gear for List settings or Library settings.

## Create a list
Open Site contents, choose New, then List. Choose Blank list, From Excel, From existing list, or a template. Name it (no special characters, keep it short because the name becomes part of the web address), optionally add a description, and Create.

## Add a column
In a list, choose Add column at the right end of the header, pick the type, then fill the pane that opens: Name, Description, type-specific options, Required, Default value, and Save. Types: Single line of text, Multiple lines of text, Choice, Number, Currency, Date and time, Person, Yes/No, Lookup, Hyperlink, Image, Managed metadata, Calculated. For Choice, type each choice on its own line.

## Internal names
The internal name of a column is fixed when it is created, from the name you typed at that moment. Create it with a short name without spaces (for example ProjectOwner), then rename the display name afterwards. Flows, formulas and APIs use the internal name, so renaming the display name later does not change it.

## Views
The view menu (All items or All Documents) lists views. Choose Save view as to create one, or Edit current view to pick columns, sort, filter, group and set the item limit. Filtering on a column with many items needs that column indexed (List settings, Indexed columns) to avoid the list view threshold of 5000.

## Column and view formatting
Choose the column header, Column settings, Format this column, then Advanced mode to paste JSON. Use Preview then Save. For row formatting use the view menu, Format current view, Advanced mode. JSON formatting only changes how data looks, not the data.

## Library basics
In a document library choose New for a folder or a file, or Upload for files. A library supports metadata columns, versioning, check-out, and required fields. Prefer columns and views over deep folders. Choose Library settings, Versioning settings to set major or minor versions and required checkout.

## Permissions
SharePoint permissions usually come from the site's groups: Owners, Members, Visitors. Gear, Site permissions shows them and allows Advanced permissions settings. Share on an item gives that item's link or people direct access. Breaking inheritance on a list or item (Stop inheriting permissions) creates unique permissions that are harder to manage. Prefer groups over individual people.

## Create a page
Choose New, then Page (or Site page). Pick a template, name the page, then use the plus icon to add web parts such as Text, Image, Quick links, List, Document library, Events, News. Choose Publish when done; Save as draft keeps it private. Pages are stored in the Site Pages library.

## Create a site
Site creation is from the SharePoint start page (Create site: Team site or Communication site) or the SharePoint admin center, Sites, Active sites, Create. A team site is connected to a Microsoft 365 group; a communication site is not. Choose a name, an owner, a language and a privacy setting.

## Admin center tasks
In the SharePoint admin center (admin.microsoft.com, Show all, SharePoint), Active sites lists sites; selecting one opens a panel with Membership, Settings, Sharing and Storage. External sharing is controlled both tenant-wide (Policies, Sharing) and per site: a site cannot be more open than the tenant setting.

## Common mistakes
Spaces in a column name at creation. Choosing a column type that cannot be changed later without data loss. Breaking permission inheritance per item. Building a lookup to a list on another site (lookups only work inside the same site). Forgetting to Publish a page.
