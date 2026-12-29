"""Asks the SYSTEM task "Platform Manager Access Sync" to put newly added people into this PC's Remote Desktop Users group.

The service runs as a normal user and cannot change that group, so the change is made by a task that scripts\Register-RdpSyncTask.ps1 sets up once
(the account that runs the service may start it, nothing more). The task also runs every 5 minutes on its own. Nothing here changes a group.
"""
import logging
import os
import subprocess

log = logging.getLogger("ppm.rdpsync")
TASK = "Platform Manager Access Sync"


def request_sync(run=subprocess.run, windows=None):
    """Start the sync task now. Returns 'started', 'not-set-up' (task missing or not startable by this account) or 'unavailable' (not Windows)."""
    if not (os.name == "nt" if windows is None else windows):
        return "unavailable"
    try:
        r = run(["schtasks.exe", "/run", "/tn", TASK], capture_output=True, text=True, timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("access sync could not be started: %s", e)
        return "not-set-up"
    if r.returncode != 0:
        log.warning("access sync task not started (%s): %s", r.returncode, (r.stderr or r.stdout or "").strip()[:200])
        return "not-set-up"
    return "started"
