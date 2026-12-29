"""Azure resources and the links between them, for the resource visualizer.

Pure functions over what the Azure Resource Graph query returned; nothing here calls Microsoft.
A link means one resource's own settings name another resource in the same subscription (a network interface names its virtual network, an Event Grid topic
names the storage account it watches); it is read from the resources' properties, so it only shows what Azure itself records.
Tag values, keys, connection strings and other settings are read to find links and never kept.
"""
import re

ROWS_KEEP = 3000
EDGES_KEEP = 4000
CANDIDATES_PER_RESOURCE = 60
MAX_DEPTH = 6

TYPE_LABEL = {
    "microsoft.compute/virtualmachines": "Virtual machine", "microsoft.compute/disks": "Disk", "microsoft.compute/virtualmachinescalesets": "VM scale set",
    "microsoft.storage/storageaccounts": "Storage account", "microsoft.keyvault/vaults": "Key vault", "microsoft.operationalinsights/workspaces": "Log Analytics workspace",
    "microsoft.fabric/capacities": "Fabric capacity", "microsoft.powerbidedicated/capacities": "Power BI Embedded capacity",
    "microsoft.eventgrid/systemtopics": "Event Grid system topic", "microsoft.eventgrid/topics": "Event Grid topic", "microsoft.eventhub/namespaces": "Event Hubs namespace",
    "microsoft.servicebus/namespaces": "Service Bus namespace", "microsoft.network/virtualnetworks": "Virtual network", "microsoft.network/networkinterfaces": "Network interface",
    "microsoft.network/networksecuritygroups": "Network security group", "microsoft.network/publicipaddresses": "Public IP address", "microsoft.network/loadbalancers": "Load balancer",
    "microsoft.network/networkwatchers": "Network Watcher", "microsoft.network/networkwatchers/flowlogs": "Flow log", "microsoft.network/privateendpoints": "Private endpoint",
    "microsoft.network/applicationgateways": "Application gateway", "microsoft.network/azurefirewalls": "Firewall", "microsoft.network/routetables": "Route table",
    "microsoft.insights/metricalerts": "Metric alert rule", "microsoft.insights/activitylogalerts": "Activity log alert rule", "microsoft.insights/components": "Application Insights",
    "microsoft.insights/actiongroups": "Action group", "microsoft.insights/datacollectionrules": "Data collection rule", "microsoft.sql/servers": "SQL server",
    "microsoft.sql/servers/databases": "SQL database", "microsoft.web/sites": "App Service", "microsoft.web/serverfarms": "App Service plan", "microsoft.documentdb/databaseaccounts": "Cosmos DB account",
    "microsoft.datafactory/factories": "Data Factory", "microsoft.synapse/workspaces": "Synapse workspace", "microsoft.kusto/clusters": "Data Explorer cluster",
    "microsoft.databricks/workspaces": "Databricks workspace", "microsoft.automation/automationaccounts": "Automation account", "microsoft.logic/workflows": "Logic app",
    "microsoft.managedidentity/userassignedidentities": "Managed identity", "microsoft.recoveryservices/vaults": "Recovery Services vault", "microsoft.cognitiveservices/accounts": "Azure AI service",
    "microsoft.containerregistry/registries": "Container registry", "microsoft.purview/accounts": "Purview account", "microsoft.securityinsights/workspaces": "Sentinel",
}
CATEGORY = [("microsoft.compute", "Compute"), ("microsoft.web", "Web"), ("microsoft.containerregistry", "Compute"), ("microsoft.storage", "Storage"), ("microsoft.recoveryservices", "Storage"),
            ("microsoft.network", "Network"), ("microsoft.sql", "Data"), ("microsoft.documentdb", "Data"), ("microsoft.dbfor", "Data"),
            ("microsoft.fabric", "Analytics"), ("microsoft.powerbi", "Analytics"), ("microsoft.synapse", "Analytics"), ("microsoft.databricks", "Analytics"), ("microsoft.kusto", "Analytics"),
            ("microsoft.datafactory", "Analytics"), ("microsoft.purview", "Analytics"), ("microsoft.keyvault", "Security"), ("microsoft.managedidentity", "Security"), ("microsoft.security", "Security"),
            ("microsoft.insights", "Monitoring"), ("microsoft.operationalinsights", "Monitoring"), ("microsoft.securityinsights", "Monitoring"), ("microsoft.alertsmanagement", "Monitoring"),
            ("microsoft.eventgrid", "Integration"), ("microsoft.eventhub", "Integration"), ("microsoft.servicebus", "Integration"), ("microsoft.logic", "Integration"),
            ("microsoft.automation", "Management"), ("microsoft.authorization", "Management"), ("microsoft.cognitiveservices", "AI")]


def label_of(rtype):
    t = str(rtype or "").lower()
    if t in TYPE_LABEL:
        return TYPE_LABEL[t]
    tail = str(rtype or "").rsplit("/", 1)[-1]
    return (re.sub(r"(?<=[a-z])(?=[A-Z])", " ", tail)[:1].upper() + re.sub(r"(?<=[a-z])(?=[A-Z])", " ", tail)[1:])[:40] or "Resource"


def category_of(rtype):
    t = str(rtype or "").lower()
    return next((c for prefix, c in CATEGORY if t.startswith(prefix)), "Other")


def _walk(v, out, depth=0):
    """Every string in a nested value that looks like an Azure resource id."""
    if len(out) >= CANDIDATES_PER_RESOURCE or depth > MAX_DEPTH:
        return
    if isinstance(v, str):
        if v[:15].lower() == "/subscriptions/":
            out.add(v.lower())
    elif isinstance(v, dict):
        for x in v.values():
            _walk(x, out, depth + 1)
    elif isinstance(v, list):
        for x in v[:200]:
            _walk(x, out, depth + 1)


class Inventory:
    """Adds Resource Graph rows page by page, so the properties of thousands of resources never all sit in memory."""

    def __init__(self, cap=ROWS_KEEP):
        self.cap = cap
        self.rows = {}  # subscription id -> [row]
        self.links = {}  # resource id (lower) -> set of candidate ids
        self.dropped = {}

    def add(self, raw):
        sub = str(raw.get("subscriptionId") or "").lower()
        rid = str(raw.get("id") or "")
        if not sub or not rid:
            return
        rows = self.rows.setdefault(sub, [])
        if len(rows) >= self.cap:
            self.dropped[sub] = self.dropped.get(sub, 0) + 1
            return
        props = raw.get("properties") if isinstance(raw.get("properties"), dict) else {}
        found = set()
        _walk(props, found)
        if raw.get("managedBy"):
            found.add(str(raw["managedBy"]).lower())
        self.links[rid.lower()] = found
        sku = raw.get("sku")
        rows.append({"id": rid, "name": str(raw.get("name") or "")[:90], "type": str(raw.get("type") or "").lower(), "label": label_of(raw.get("type")), "category": category_of(raw.get("type")),
                     "rg": str(raw.get("resourceGroup") or "").lower(), "location": str(raw.get("location") or ""), "kind": str(raw.get("kind") or "")[:40],
                     "sku": str((sku.get("name") if isinstance(sku, dict) else sku) or "")[:40], "state": str(props.get("state") or props.get("provisioningState") or "")[:30],
                     "tagCount": len(raw.get("tags") or {})})

    def result(self):
        out = {}
        for sub, rows in self.rows.items():
            index = {r["id"].lower(): i for i, r in enumerate(rows)}
            edges, seen = [], set()
            for i, r in enumerate(rows):
                me = r["id"].lower()
                for cand in self.links.get(me, ()):
                    j = _target(cand, index, me)
                    if j is not None and j != i and (i, j) not in seen and len(edges) < EDGES_KEEP:
                        seen.add((i, j))
                        edges.append([i, j])
            by_cat = {}
            for r in rows:
                by_cat[r["category"]] = by_cat.get(r["category"], 0) + 1
            out[sub] = {"resources": rows, "edges": edges, "capped": self.dropped.get(sub, 0), "byCategory": [{"category": k, "count": v} for k, v in sorted(by_cat.items(), key=lambda x: -x[1])]}
        return out


def _target(cand, index, me):
    """The index of the resource a string names (it may name a child such as a subnet, so shorter and shorter prefixes are tried); None for itself or nothing known."""
    if cand == me or cand.startswith(me + "/"):
        return None
    segs = cand.strip("/").split("/")
    for n in range(len(segs), 7, -1):
        j = index.get("/" + "/".join(segs[:n]))
        if j is not None:
            return j
    return None
