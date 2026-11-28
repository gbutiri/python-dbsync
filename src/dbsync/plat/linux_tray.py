"""Linux tray icon (AyatanaAppIndicator3 via PyGObject). Needs system python3-gi and
gir1.2-ayatanaappindicator3-0.1; `dbsync tray` re-runs itself with /usr/bin/python3 if the
venv has no gi. Talks to the daemon only through the status file and the control channel.
texts via plat.service_hint()."""
import logging
import os
import threading

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3 as AI  # noqa: E402
from gi.repository import GLib, Gtk  # noqa: E402

from ..status import PROBLEM_STATES, effective_state, read_status  # noqa: E402
from . import notify, open_path, pid_alive, send_command, service_hint  # noqa: E402

log = logging.getLogger("dbsync.tray")

# an installed package keeps its icons in dbsync/assets; a source
# checkout keeps them in assets/ at the top.
_PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS = next((d for d in (os.path.join(_PKG, "assets"), os.path.join(os.path.dirname(_PKG), "assets"))
               if os.path.isdir(d)), os.path.join(os.path.dirname(_PKG), "assets"))
ICON = {"synced": "dbsync-synced", "syncing": "dbsync-syncing", "paused": "dbsync-paused",
        "conflict": "dbsync-conflict", "error": "dbsync-error", "offline": "dbsync-offline",
        "stopped": "dbsync-error"}
LABEL = {"synced": "Synced", "syncing": "Syncing…", "paused": "Paused", "conflict": "Conflict",
         "error": "Error", "offline": "Offline", "stopped": "Daemon not running"}


class Tray:
    def __init__(self, status_path, control_addr, local_folder, log_path, poll=1):
        self.status_path, self.control_addr = status_path, control_addr
        self.local_folder, self.log_path = local_folder, log_path
        self.notified = None            # (state, message) last notified
        self.state = None
        self.ind = AI.Indicator.new("dbsync", ICON["syncing"],
                                    AI.IndicatorCategory.APPLICATION_STATUS)
        self.ind.set_icon_theme_path(ASSETS)
        self.ind.set_status(AI.IndicatorStatus.ACTIVE)
        self.ind.set_title("dbsync")
        menu = Gtk.Menu()
        self.status_item = Gtk.MenuItem(label="dbsync: …")
        self.status_item.set_sensitive(False)
        self.detail_item = Gtk.MenuItem(label="")
        self.detail_item.set_sensitive(False)
        menu.append(self.status_item)
        menu.append(self.detail_item)
        menu.append(Gtk.SeparatorMenuItem())
        self.sync_item = self._item(menu, "Sync now", lambda *_: self._cmd("sync-now"))
        self.pause_item = self._item(menu, "Pause", self._toggle_pause)
        menu.append(Gtk.SeparatorMenuItem())
        self._item(menu, "Open folder", lambda *_: open_path(self.local_folder))
        self._item(menu, "Open log", lambda *_: open_path(self.log_path))
        menu.append(Gtk.SeparatorMenuItem())
        self._item(menu, "Quit tray", lambda *_: Gtk.main_quit())
        menu.show_all()
        self.ind.set_menu(menu)
        self.refresh()
        GLib.timeout_add_seconds(poll, self.refresh)

    @staticmethod
    def _item(menu, label, cb):
        it = Gtk.MenuItem(label=label)
        it.connect("activate", cb)
        menu.append(it)
        return it

    def _cmd(self, cmd):
        def run():
            try:
                r = send_command(self.control_addr, cmd)
                if not r.get("ok"):
                    log.warning("command %s failed: %s", cmd, r.get("error"))
            except OSError as e:
                log.warning("command %s: daemon unreachable (%s)", cmd, type(e).__name__)
                GLib.idle_add(notify, "dbsync", f"Daemon is not running ({service_hint('start')})", True)
            GLib.timeout_add(300, self.refresh_once)
        threading.Thread(target=run, daemon=True).start()

    def _toggle_pause(self, *_):
        self._cmd("resume" if self.state == "paused" else "pause")

    def refresh_once(self):
        self.refresh()
        return False

    def refresh(self):
        st = read_status(self.status_path)
        state = effective_state(st, pid_alive)
        msg = (st or {}).get("message", "") if state != "stopped" else service_hint("start")
        if state != self.state:
            self.ind.set_icon_full(ICON.get(state, ICON["error"]), f"dbsync: {LABEL.get(state, state)}")
            self.state = state
        last = (st or {}).get("last_sync")
        line = f"dbsync: {LABEL.get(state, state)}"
        if last and state in ("synced", "paused"):
            line += f" · {last[11:16]}"
        self.status_item.set_label(line)
        self.detail_item.set_label((msg or "")[:70])
        self.detail_item.set_visible(bool(msg))
        self.pause_item.set_label("Resume" if state == "paused" else "Pause")
        busy = state in ("syncing", "stopped")
        self.sync_item.set_sensitive(not busy)
        self.pause_item.set_sensitive(state != "stopped")
        if state in PROBLEM_STATES:
            key = (state, msg)
            if key != self.notified:
                self.notified = key
                files = ", ".join((st or {}).get("conflicts", [])[:5])
                notify(f"dbsync: {LABEL[state]}", (msg or "") + (f"\n{files}" if files else ""),
                       urgent=state == "error")
        elif state == "synced":
            self.notified = None
        return True


def run_tray(status_path, control_addr, local_folder, log_path):
    Tray(status_path, control_addr, local_folder, log_path)
    Gtk.main()
    return 0
