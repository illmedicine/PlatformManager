# Power Automate (cloud flows)

## Where to start
Go to make.powerautomate.com. Choose the environment from the picker at the top right first: flows belong to one environment. Create opens options: Automated cloud flow (runs on an event), Instant cloud flow (a button or from an app), Scheduled cloud flow (recurrence), or describe the flow to Copilot. Name the flow, pick the trigger, and Create.

## The designer layout
The designer shows the trigger card at the top and actions below it. Click a card to open its settings in a side pane or inline. Use the plus (+) between cards, or New step / Add an action, to insert an action there. Save is at the top right; Test is next to it; the flow checker reports errors and warnings.

## Adding an action
Click the plus where the action should go, choose Add an action, type the connector or action name in the search box (for example Teams, Send an email, Create item), pick the connector, then pick the specific action. A new action appears with empty required fields.

## Triggers people ask for most
SharePoint: When an item is created, When an item is created or modified, When a file is created in a folder. Outlook: When a new email arrives (V3). Teams: When a new channel message is added. Forms: When a new response is submitted. Schedule: Recurrence (interval, frequency, start time and time zone). Manual: Manually trigger a flow (button). Premium: When an HTTP request is received.

## Actions people ask for most
Send an email (V2), Post message in a chat or channel (Teams), Create item, Update item, Get items (SharePoint), Get file content, Create file, Start and wait for an approval, Create an approval, Compose, Initialize variable, Set variable, Append to array variable, Delay, Terminate, Send an HTTP request to SharePoint, Condition, Switch, Apply to each, Do until, Scope.

## SharePoint site and list fields
Site Address is a dropdown of recently used sites: choose one, or choose Enter custom value and paste the full site URL. List Name loads only after the site is set: wait for it, then pick the list. Hidden columns appear after choosing Show advanced options. Person and choice columns take a value or a record; use the dynamic content for the item rather than typing names.

## Dynamic content and expressions
Click into a field and a panel offers Dynamic content (outputs of earlier steps) and Expression. Search the dynamic content, then click the token to insert it. For an expression, choose the Expression tab, type it in the fx box, and click Add or OK. Common expressions: utcNow(), formatDateTime(utcNow(), 'yyyy-MM-dd'), concat('a', variables('x')), coalesce(triggerBody()?['x'], 'none'), if(equals(a, b), 'yes', 'no'), items('Apply_to_each')?['Title'], outputs('Compose').

## Conditions and loops
Add a Condition action (under Control): set the left value from dynamic content, choose an operator (is equal to, contains, is greater than), then the right value. Actions go in the If yes and If no branches. Choosing an array output as an input to an action wraps it in an Apply to each automatically; put the actions inside it. Use Do until for repeat-until-true with a limit.

## Run after and error handling
For a step that must run even after a failure, open its three-dot menu, choose Configure run after, and tick has failed or has timed out as well as is successful. Group related steps in a Scope, then add a second Scope that runs only on failure to notify someone.

## Connections
A new connector asks you to Sign in or Add new connection. Sign in as the person using the flow. Flows run with the connection of whoever created it, so avoid personal accounts for shared flows. A red connection warning means the account needs to be fixed, not the flow logic.

## Saving, testing, run history
Click Save and wait for the Your flow is ready banner or a clear error. Open the flow checker if Save reports problems. To test, choose Test, then Manually or Automatically, and trigger the event. The Run history page shows each run and which step failed; open the failed step to read the error text and its inputs and outputs. Turn on or off the flow from its details page.

## Common mistakes
Putting an action outside an Apply to each when it needs the loop item. Forgetting the time zone on Recurrence. Using the display name of a column where an internal name is required. Leaving a required field empty because it sits under Show advanced options. Hard-coding an environment-specific ID instead of picking from the list.
