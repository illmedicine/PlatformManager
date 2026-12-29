# Power Apps (canvas and model-driven apps)

## Where to start
Go to make.powerapps.com and choose the environment at the top right. Create offers Start with a page design, Start with data, Start with an app description (Copilot), or a blank canvas app. Canvas apps are laid out screen by screen; model-driven apps are built from tables and pages in the app designer.

## Canvas studio layout
The left rail has Tree view (screens and controls), Insert, Data, and Variables. The center is the screen. The property dropdown at the left of the formula bar picks which property you are editing (OnSelect, Text, Items, Visible), and the long fx box is the formula. The right pane has the selected control's properties. Save, Preview (play), and Publish are at the top right.

## Adding controls
Choose Insert, search the control name (Button, Text input, Label, Gallery, Form, Dropdown, Data table), and click it to add it to the screen. Rename controls in Tree view (three-dot menu, Rename) to meaningful names such as btnSubmit or galOrders. Set text with the Text property and visibility with Visible.

## Connecting data
Choose Data, then Add data, search for the source (SharePoint, Dataverse, Excel, SQL), choose or create a connection, pick the site and list or table, and Connect. A gallery uses the table in its Items property. A form needs DataSource and, to edit, an Item. Add fields to a form with Edit fields.

## Formulas you will use
Navigate(Screen2), Set(varName, value), UpdateContext({x: 1}), If(cond, a, b), Filter(Table, Column = value), Search(Table, TextInput.Text, "Title"), LookUp(Table, ID = n), Patch(Table, Defaults(Table), {Title: Input.Text}), SubmitForm(Form1), ResetForm(Form1), Collect and ClearCollect for collections, Notify("Saved", NotificationType.Success), Concurrent for parallel loads.

## Typing in the formula bar
Select the control, choose the property in the dropdown, then click into the formula box and type. The editor auto-closes brackets and quotes, so after typing an opening bracket do not type the closing one again. Press Enter only for a new line in long formulas; click outside or press Tab to commit. Red underline means an error: hover to read it.

## Forms and saving data
An edit form needs DataSource and Item; a button's OnSelect calls SubmitForm(FormName). Set the form's OnSuccess to navigate or notify, and OnFailure to notify. Use Patch when you build the record yourself. Always test with Play, then close and Save.

## Publishing and sharing
Choose Save, then Publish, then Publish this version. Share is on the app's details page: add people or a group and give them User or Co-owner. Users need access to the data source too, not only the app.

## Delegation and performance
A blue wavy underline or a warning triangle on a formula means it will only look at the first 500 to 2000 rows. Use delegable functions and operators for the data source, filter on indexed columns, and avoid loading a whole large list into a collection.

## Model-driven apps
In the maker portal, choose Apps, New app, Model-driven app. In the app designer add pages (table-based, dashboard, custom), choose the table, and select the views and forms to show. Use Save, then Publish. Business logic lives in the table: columns, relationships, business rules, and security roles.

## Common mistakes
Editing the wrong property because the dropdown was not changed. Typing a closing bracket twice. Forgetting to publish after saving. Giving someone app access but not data access. Using a display name where the formula needs the logical or internal column name.
