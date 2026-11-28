"""Windows tray icon for dbsync (pystray + Pillow), same role and signature as linux_tray.py.

the Windows desktop version of dbsync. Talks to the daemon only through the
status file and the control channel, like the Linux tray. The icons are drawn here with
Pillow (it cannot read the SVGs in assets/): a coloured disc per state, with a mark.
"""
import logging
import os
import threading
import time

import pystray
from PIL import Image, ImageDraw

from ..status import PROBLEM_STATES, effective_state, read_status
from . import notify, open_path, pid_alive, send_command, service_hint

log = logging.getLogger("dbsync.tray")

LABEL = {"synced": "Synced", "syncing": "Syncing...", "paused": "Paused", "conflict": "Conflict",
         "error": "Error", "offline": "Offline", "stopped": "Daemon not running"}
COLOUR = {"synced": (46, 160, 67), "syncing": (33, 118, 210), "paused": (128, 128, 128),
          "conflict": (230, 145, 20), "error": (205, 40, 40), "offline": (110, 110, 110),
          "stopped": (205, 40, 40)}


def _icon(state, size=64):
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((2, 2, size - 3, size - 3), fill=COLOUR.get(state, COLOUR["error"]) + (255,))
    w, c = max(4, size // 10), size // 2
    white = (255, 255, 255, 255)
    if state == "synced":                       # tick
        d.line((size * .28, c, size * .44, size * .68, size * .74, size * .32), fill=white, width=w)
    elif state == "syncing":                    # two arrows, up and down
        d.line((size * .38, size * .25, size * .38, size * .75), fill=white, width=w)
        d.polygon(((size * .25, size * .38), (size * .38, size * .2), (size * .51, size * .38)), fill=white)
        d.line((size * .62, size * .25, size * .62, size * .75), fill=white, width=w)
        d.polygon(((size * .49, size * .62), (size * .62, size * .8), (size * .75, size * .62)), fill=white)
    elif state == "paused":                     # two bars
        d.rectangle((size * .33, size * .27, size * .44, size * .73), fill=white)
        d.rectangle((size * .56, size * .27, size * .67, size * .73), fill=white)
    elif state in ("conflict", "error", "stopped"):   # exclamation mark
        d.rectangle((c - w // 2, size * .22, c + w // 2, size * .6), fill=white)
        d.ellipse((c - w // 2 - 1, size * .68, c + w // 2 + 1, size * .68 + w + 2), fill=white)
    else:                                       # offline: a dash
        d.rectangle((size * .27, c - w // 2, size * .73, c + w // 2), fill=white)
    return img


class Tray:
    def __init__(self, status_path, control_addr, local_folder, log_path, poll=1):
        self.status_path, self.control_addr = status_path, control_addr
        self.local_folder, self.log_path = local_folder, log_path
        self.poll = poll
        self.notified = None            # (state, message) last notified
        self.state = None
        self.line, self.detail = "dbsync: ...", ""
        self._stop = threading.Event()
        menu = pystray.Menu(
            pystray.MenuItem(lambda _i: self.line, None, enabled=False),
            pystray.MenuItem(lambda _i: self.detail, None, enabled=False,
                             visible=lambda _i: bool(self.detail)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Sync now", lambda *_: self._cmd("sync-now"),
                             enabled=lambda _i: self.state not in ("syncing", "stopped")),
            pystray.MenuItem(lambda _i: "Resume" if self.state == "paused" else "Pause",
                             self._toggle_pause, enabled=lambda _i: self.state != "stopped"),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Open folder", lambda *_: open_path(self.local_folder), default=True),
            pystray.MenuItem("Open log", lambda *_: open_path(self.log_path)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit tray", self._quit),
        )
        self.icon = pystray.Icon("dbsync", _icon("syncing"), "dbsync", menu)

    def _cmd(self, cmd):
        def run():
            try:
                r = send_command(self.control_addr, cmd)
                if not r.get("ok"):
                    log.warning("command %s failed: %s", cmd, r.get("error"))
            except OSError as e:
                log.warning("command %s: daemon unreachable (%s)", cmd, type(e).__name__)
                notify("dbsync", f"Daemon is not running ({service_hint('start')})", True)
            time.sleep(0.3)
            self.refresh()
        threading.Thread(target=run, daemon=True).start()

    def _toggle_pause(self, *_):
        self._cmd("resume" if self.state == "paused" else "pause")

    def _quit(self, *_):
        self._stop.set()
        self.icon.stop()

    def refresh(self):
        st = read_status(self.status_path)
        state = effective_state(st, pid_alive)
        msg = (st or {}).get("message", "") if state != "stopped" else service_hint("start")
        if state != self.state:
            self.icon.icon = _icon(state)
            self.state = state
        last = (st or {}).get("last_sync")
        line = f"dbsync: {LABEL.get(state, state)}"
        if last and state in ("synced", "paused"):
            line += f" - {last[11:16]}"
        self.line, self.detail = line, (msg or "")[:70]
        # Tooltip: folder, state, last sync, then the message.
        name = os.path.basename(os.path.normpath(self.local_folder)) or self.local_folder
        tip = f"dbsync - {name}\n{LABEL.get(state, state)}"
        if last:
            tip += f", last sync {last[11:16]}"
        if self.detail and state != "synced":
            tip += f"\n{self.detail}"
        self.icon.title = tip[:127]               # Windows cuts tooltips at 127 characters
        self.icon.update_menu()
        if state in PROBLEM_STATES:
            key = (state, msg)
            if key != self.notified:
                self.notified = key
                files = ", ".join((st or {}).get("conflicts", [])[:5])
                notify(f"dbsync: {LABEL[state]}", (msg or "") + (f"\n{files}" if files else ""),
                       urgent=state == "error")
        elif state == "synced":
            self.notified = None

    def _loop(self, icon):
        icon.visible = True
        while not self._stop.is_set():
            try:
                self.refresh()
            except Exception:           # the tray must not die on one bad read
                log.exception("tray refresh failed")
            self._stop.wait(self.poll)

    def run(self):
        self.icon.run(setup=self._loop)


def run_tray(status_path, control_addr, local_folder, log_path):
    Tray(status_path, control_addr, local_folder, log_path).run()
    return 0
