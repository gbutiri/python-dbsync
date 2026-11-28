"""Phone push alerts (ntfy via the owner's notify.sh) when the daemon enters conflict/error.

Rate limits: one push per state change into conflict/error; error pushes at most once per
15 minutes (retries that flap error -> syncing -> error do not re-alert). The message holds
only the state, the daemon's message (paths / error type) and the folder, never secrets.
"""
import logging
import os
import subprocess
import time

log = logging.getLogger("dbsync")

ERROR_MIN_INTERVAL = 15 * 60


class PhoneAlerter:
    def __init__(self, script, enabled=True, min_interval=ERROR_MIN_INTERVAL, runner=None,
                 clock=time.time):
        self.script = os.path.expanduser(script) if script else ""
        self.enabled = enabled and bool(self.script)
        self.min_interval = min_interval
        self.runner = runner or self._run
        self.clock = clock
        self.last_state = None          # last settled problem state we alerted for
        self.last_error_push = -1e18

    def observe(self, state, message, folder=""):
        """Call for every settled state (not 'syncing'). Returns True if a push was sent."""
        if state not in ("conflict", "error"):
            if state in ("synced", "paused"):
                self.last_state = None
            return False
        if not self.enabled or state == self.last_state:
            return False
        now = self.clock()
        if state == "error" and now - self.last_error_push < self.min_interval:
            self.last_state = state
            return False
        self.last_state = state
        if state == "error":
            self.last_error_push = now
        body = f"{message}" + (f" [{folder}]" if folder else "")
        self.runner([self.script, body[:300], f"dbsync: {state}", "4", "warning"])
        log.info("phone alert sent: %s", state)
        return True

    @staticmethod
    def _run(argv):
        if not os.path.isfile(argv[0]):
            log.warning("ntfy alert skipped: %s not found", argv[0])
            return
        try:
            subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except OSError as e:
            log.warning("ntfy alert failed: %s", type(e).__name__)
