"""The workstations known for one person, read from Entra when their profile is opened (nothing is collected for everyone).

  - Entra: the devices the person owns or has registered (`/users/{id}/ownedDevices`, `/registeredDevices`). The device name is the computer name.
    Needs a Graph application permission that can read devices (Directory.Read.All, or Device.Read.All).
  - Intune: the devices assigned to the person (`/users/{id}/managedDevices`), when the app has DeviceManagementManagedDevices.Read.All. Without it the page
    says so and carries on with Entra alone.
  - Platform Manager's own sign-in log adds the PCs the person has used to open Platform Manager (see ppm_auth.workstations_for).

A device is a workstation when it runs Windows, macOS or Linux; phones and tablets are listed after them. The "primary" one is the Intune-assigned
workstation, else the desktop the person's account was seen on most recently. It is a best guess and the page calls it that.
"""
from ppm_http import ApiError, HOSTS, paged

FIELDS = "id,deviceId,displayName,operatingSystem,operatingSystemVersion,trustType,approximateLastSignInDateTime,isManaged,isCompliant"
INTUNE = "id,deviceName,operatingSystem,osVersion,model,manufacturer,lastSyncDateTime,complianceState,azureADDeviceId"
TRUST = {"ServerAd": "Hybrid joined (Active Directory and Entra)", "AzureAd": "Entra joined", "Workplace": "Entra registered"}
DESKTOP = ("windows", "macos", "linux", "mac os")
INTUNE_NEEDS = "Intune's own list of assigned devices needs the Graph permission DeviceManagementManagedDevices.Read.All; until then this list comes from Entra alone."


def _desktop(os_name):
    return str(os_name or "").lower().startswith(DESKTOP)


def _device(d):
    return {"id": str(d.get("id") or ""), "deviceId": str(d.get("deviceId") or "").lower(), "name": d.get("displayName") or "(no name)", "os": d.get("operatingSystem") or "",
            "osVersion": d.get("operatingSystemVersion") or "", "trust": TRUST.get(d.get("trustType") or "", d.get("trustType") or ""), "last": d.get("approximateLastSignInDateTime"),
            "managed": d.get("isManaged"), "compliant": d.get("isCompliant"), "via": [], "model": "", "assigned": False}


def collect(ctx, uid):
    """The person's devices as {available, primary, items, notes}. Raises ApiError only when Entra itself cannot be read."""
    tok, g = ctx.tok("graph"), HOSTS["graph"]
    found, notes, entra_ok = {}, [], False
    for rel, via in (("ownedDevices", "owner"), ("registeredDevices", "registered user")):
        try:
            for d in paged(f"{g}/v1.0/users/{uid}/{rel}?$select={FIELDS}&$top=100", tok):
                if d.get("@odata.type", "#microsoft.graph.device") != "#microsoft.graph.device":
                    continue
                e = found.setdefault(d.get("id"), _device(d))
                if via not in e["via"]:
                    e["via"].append(via)
            entra_ok = True
        except ApiError as e:
            notes.append(f"Entra {rel} could not be read ({str(e)[:120]}). It needs Directory.Read.All or Device.Read.All.")
    if not entra_ok:
        raise ApiError(403, notes[0] if notes else "Entra devices could not be read.")
    try:
        for d in paged(f"{g}/v1.0/users/{uid}/managedDevices?$select={INTUNE}&$top=100", tok):
            match = next((e for e in found.values() if e["deviceId"] and e["deviceId"] == str(d.get("azureADDeviceId") or "").lower()), None)
            if match is None:
                match = found.setdefault("intune:" + str(d.get("id")), _device({"displayName": d.get("deviceName"), "operatingSystem": d.get("operatingSystem"), "operatingSystemVersion": d.get("osVersion"),
                                                                                  "approximateLastSignInDateTime": d.get("lastSyncDateTime")}))
            match["assigned"] = True
            match["model"] = " ".join(x for x in (d.get("manufacturer"), d.get("model")) if x)
            if "assigned in Intune" not in match["via"]:
                match["via"].append("assigned in Intune")
    except ApiError:
        notes.append(INTUNE_NEEDS)
    return view(list(found.values()), notes)


def view(devices, notes=()):
    items = sorted(devices, key=lambda d: (not _desktop(d["os"]), not d["assigned"], _neg(d["last"])))
    primary = next((d["name"] for d in items if _desktop(d["os"])), None)
    for d in items:
        d["workstation"] = _desktop(d["os"])
    return {"available": True, "primary": primary, "items": items, "notes": list(notes),
            "source": "Entra devices the person owns or has registered" + (", and Intune assignments" if any(d["assigned"] for d in items) else "")}


def _neg(iso):
    """Sort key putting the newest timestamp first (ISO text sorts like time) and devices with none last."""
    return tuple(-ord(c) for c in str(iso)) if iso else (1,)


def demo(uid):
    tag = str(uid or "0000")[-4:].upper()
    return view([{**_device({"displayName": f"DEMO-PC-{tag}", "operatingSystem": "Windows", "operatingSystemVersion": "10.0.22631", "trustType": "ServerAd",
                             "approximateLastSignInDateTime": "2026-11-22T14:05:00Z", "isManaged": True, "isCompliant": True}), "via": ["owner", "assigned in Intune"], "assigned": True, "model": "Dell Latitude 7440"},
                 {**_device({"displayName": "Demo phone", "operatingSystem": "Android", "trustType": "Workplace", "approximateLastSignInDateTime": "2026-11-20T09:00:00Z"}), "via": ["registered user"]}],
                [INTUNE_NEEDS])
