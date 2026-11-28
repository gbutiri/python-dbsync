"""Daemon status file (JSON), shared by the daemon, the tray and `dbsync ctl status`."""
import json
import os
import time

STATES = ("synced", "syncing", "paused", "conflict", "error", "offline")
STOPPED = "stopped"          # written by the daemon on exit; also inferred if its pid is gone
PROBLEM_STATES = ("conflict", "error")


def write_status(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    # Windows refuses to replace a file another process has open (the tray reads this one
    # every second): retry briefly instead of failing the sync.
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)


def read_status(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def effective_state(st, pid_alive):
    """State the UI should show: 'stopped' when there is no live daemon behind the file."""
    if not st:
        return STOPPED
    if st.get("state") != STOPPED and not pid_alive(st.get("pid")):
        return STOPPED
    return st.get("state", STOPPED)
