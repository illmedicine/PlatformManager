# Copilot Studio (agents)

## Where to start
Go to copilotstudio.microsoft.com and choose the environment. Create, New agent opens a conversation where you describe what the agent should do, or choose Skip to configure to set Name, Description and Instructions yourself. Instructions tell the agent its role, tone and boundaries; keep them short and specific.

## Knowledge sources
Open the agent, Knowledge, Add knowledge. Options include public websites, SharePoint sites and folders, uploaded files, and Dataverse tables. Add the minimum the agent needs, give each source a clear name and description, and wait for the status to show Ready before testing. Generative answers use these sources only when they are turned on for the agent.

## Topics
Topics, Add a topic, From blank. A topic starts with a trigger: phrases the person might say, or a description that lets the agent decide. Then add nodes with the plus: Send a message, Ask a question (choose the identify type such as Multiple choice, Text, Number), Condition, Set a variable value, Call an action, Redirect to another topic, End conversation. Save the topic after each change.

## Tools and actions
Add a tool: Tools, Add a tool, choose a connector action, a Power Automate flow, a REST API, or an MCP server. Fill required inputs from topic variables. Connection prompts appear for the person using it. Use flows for multi-step logic and connector actions for single calls.

## Test and publish
Use the Test your agent pane on the right: type a question, read the answer and the activity map to see which topic or source answered. Choose Publish, then Publish again to confirm. Changes are not visible to users until published. Channels, Teams and Microsoft 365 Copilot, then Add or Make available to publish to people.

## Settings worth checking
Settings, Generative AI controls whether the agent answers from knowledge when no topic matches. Security controls authentication: No authentication, Authenticate with Microsoft, or Manual. Authentication is needed for per-user data. Content moderation level affects blocked answers.

## Common mistakes
Forgetting to publish. Adding too many overlapping knowledge sources so answers conflict. Writing very long instructions. Testing only the first phrase of a topic. Using no authentication for an agent that reads internal data.
