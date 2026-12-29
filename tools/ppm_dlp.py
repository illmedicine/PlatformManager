"""DLP coverage and violation analysis from collected policies, flows and apps. Pure functions, no network access.

Each policy applies on its own: an environment is subject to every policy whose scope includes it, and a flow or app must
satisfy all of them (no blocked connector, and not mixing Business with Non-business connectors within one policy).
"""

LABEL = {"Confidential": "Business", "General": "Non-business", "Blocked": "Blocked"}
MAX_VIOLATIONS = 3000


def applies(policy, env_id):
    ids = {str(e).lower() for e in policy.get("environmentIds", [])}
    scope = policy.get("scope")
    if scope == "OnlyEnvironments":
        return str(env_id).lower() in ids
    if scope == "ExceptEnvironments":
        return str(env_id).lower() not in ids
    return True


def classify(policy, connector):
    """Class a policy gives a connector, or None when the policy does not list it (system connectors such as logicflows)."""
    return policy["lookup"].get(connector)


def analyze(platform):
    if not platform or not platform.get("dlp"):
        return None
    pols = []
    for d in platform["dlp"]:
        if not d.get("groups"):
            continue
        lookup = {c: cls for cls, ids in d["groups"].items() for c in ids}
        pols.append({**d, "lookup": lookup})
    if not pols:
        return None
    envs = platform["environments"]
    applicable = {e["id"]: [p for p in pols if applies(p, e["id"])] for e in envs}
    uncovered = [{"id": e["id"], "name": e["name"], "type": e["type"]} for e in envs if not applicable[e["id"]]]

    violations, per_policy = [], {}
    for kind, items in (("flow", platform["flows"]), ("app", platform["apps"])):
        for x in items:
            if not x["connectors"]:
                continue
            for pl in applicable.get(x["env"], []):
                cls = {c: classify(pl, c) for c in x["connectors"]}
                cls = {c: v for c, v in cls.items() if v}  # unlisted connectors are not judged
                blocked = [c for c, v in cls.items() if v == "Blocked"]
                if blocked:
                    reason, offending = "Uses a blocked connector", blocked
                elif "Confidential" in cls.values() and "General" in cls.values():
                    reason, offending = "Mixes Business and Non-business connectors", sorted(cls)
                else:
                    continue
                per_policy[pl["name"]] = per_policy.get(pl["name"], 0) + 1
                violations.append({"kind": kind, "id": x["id"], "name": x["name"], "env": x["env"], "envName": x["envName"],
                                   "owner": x.get("owner") or x.get("ownerUpn") or "", "state": x.get("state", ""),
                                   "policy": pl["name"], "reason": reason, "connectors": offending,
                                   "classes": {c: LABEL.get(v, v) for c, v in cls.items()}})

    used = {}
    for kind, items in (("flows", platform["flows"]), ("apps", platform["apps"])):
        for x in items:
            for c in x["connectors"]:
                u = used.setdefault(c, {"connector": c, "flows": 0, "apps": 0})
                u[kind] += 1
    matrix = []
    for u in sorted(used.values(), key=lambda z: -(z["flows"] + z["apps"]))[:60]:
        matrix.append({**u, "classes": {p["name"]: LABEL.get(classify(p, u["connector"]), "Unlisted") for p in pols}})
    listed_anywhere = {c for p in pols for c in p["lookup"]}
    unlisted = [u for u in sorted(used.values(), key=lambda z: -(z["flows"] + z["apps"])) if u["connector"] not in listed_anywhere][:30]

    env_policies = [{"env": e["id"], "name": e["name"], "type": e["type"], "policies": [p["name"] for p in applicable[e["id"]]]} for e in envs]
    return {
        "policies": [{"id": p["id"], "name": p["name"], "scope": p["scope"], "default": LABEL.get(p["default"], p["default"]),
                      "appliesTo": sum(1 for e in envs if applies(p, e["id"])), "listedEnvironments": p["environments"],
                      "counts": {LABEL.get(k, k): v for k, v in p["connectorsByClass"].items()}, "modified": p["modified"], "createdBy": p["createdBy"]} for p in pols],
        "coverage": {"environments": len(envs), "covered": len(envs) - len(uncovered), "uncovered": uncovered},
        "envPolicies": env_policies,
        "violationCount": len(violations), "violationsTruncated": len(violations) > MAX_VIOLATIONS,
        "violationsByPolicy": per_policy,
        "violatingItems": len({(v["kind"], v["id"]) for v in violations}),
        "violations": violations[:MAX_VIOLATIONS],
        "matrix": matrix, "policyNames": [p["name"] for p in pols], "unlistedConnectors": unlisted,
    }
