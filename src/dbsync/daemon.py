"""`dbsync daemon`: longpoll watch loop + local change scan + status file + control channel.

Platform-neutral; OS specifics (control channel, locks) come from dbsync.plat.

Threads: main (does ALL syncing and SQLite access), longpoll (only calls api.longpoll on
its own HTTP client), control server (only enqueues commands / returns a status snapshot).
"""
import collections
import logging
import os
import queue
import signal
import threading
import time

from . import gitops
from .alerts import PhoneAlerter
from .api import is_network_error
from .status import STOPPED, write_status

log = logging.getLogger("dbsync")

COMMANDS = ("sync-now", "pause", "resume", "status", "stop")


def summarize(rep):
    d = {k: len(getattr(rep, k)) for k in
         ("downloaded", "uploaded", "remote_deleted", "moved_local", "deleted_remote",
          "moved_remote", "local_deleted", "kept_remote")}
    return {k: v for k, v in d.items() if v}


class Daemon:
    def __init__(self, cfg, sync, longpoll_api, status_path, control, alerter=None):
        """control: (ControlServer class, address)"""
        self.alerter = alerter or PhoneAlerter(cfg.ntfy_script, cfg.ntfy_alerts)
        self.cfg = cfg
        self.sync = sync
        self.lp_api = longpoll_api
        self.status_path = status_path
        self.server_cls, self.control_addr = control
        self.q = queue.Queue()
        self.paused = False
        self.state = "syncing"
        self.message = "starting"
        self.conflicts = []
        self.last_result = {}
        self.last_attempt = 0.0
        self.last_ok = None
        self.history = collections.deque(maxlen=20)
        self.started = time.strftime("%Y-%m-%d %H:%M:%S")
        self._cursor = None
        self._cursor_changed = threading.Event()
        self._stopping = threading.Event()
        self._lock = threading.Lock()
        self.kept_remote = []
        self._noise = 0             # consecutive longpoll wake-ups with nothing for us

    # ---------- status ----------
    def snapshot(self):
        with self._lock:
            return {
                "state": self.state, "message": self.message, "paused": self.paused,
                "pid": os.getpid(), "started": self.started,
                "updated": time.strftime("%Y-%m-%d %H:%M:%S"),
                "last_sync": self.last_ok, "last_result": self.last_result,
                "conflicts": self.conflicts,
                "kept_remote": self.kept_remote,
                "folder": {"id": self.sync.f.id, "remote": self.sync.f.remote,
                           "local": self.sync.f.local},
                "auto_push": self.cfg.auto_push,
                "propagate_local_deletes": self.cfg.propagate_local_deletes,
                "history": list(self.history),
            }

    def _set(self, state, message=""):
        with self._lock:
            if state != self.state:
                log.info("state %s -> %s %s", self.state, state, message)
                self.history.append([time.strftime("%H:%M:%S"), state])
            self.state, self.message = state, message
        write_status(self.status_path, self.snapshot())
        if state != "syncing":
            try:
                self.alerter.observe(state, message, self.sync.f.remote)
            except Exception as e:
                log.warning("alert failed: %s", type(e).__name__)

    # ---------- control ----------
    def handle_command(self, cmd):          # runs on the control thread
        if cmd == "status":
            return {"ok": True, "status": self.snapshot()}
        if cmd in COMMANDS:
            self.q.put(("cmd", cmd))
            return {"ok": True, "queued": cmd}
        return {"ok": False, "error": f"unknown command {cmd!r}; use one of {', '.join(COMMANDS)}"}

    # ---------- longpoll thread ----------
    def _publish_cursor(self):
        cur = self.sync.state.cursor
        if cur != self._cursor:
            self._cursor = cur
            self._cursor_changed.set()

    def _longpoll_loop(self):
        while not self._stopping.is_set():
            cur = self._cursor
            if self.paused or not cur:
                self._cursor_changed.wait(5)
                self._cursor_changed.clear()
                continue
            try:
                changes, backoff = self.lp_api.longpoll(cur, self.cfg.longpoll_timeout)
            except Exception as e:
                log.warning("longpoll failed (%s); retry in %ss", type(e).__name__, self.cfg.fallback_poll)
                self.q.put(("lp_error", None))
                self._stopping.wait(self.cfg.fallback_poll)
                continue
            if changes:
                self._cursor_changed.clear()
                self.q.put(("remote", None))
                self._cursor_changed.wait(120)      # until the main thread has pulled
                if self._noise:                     # noisy account: back off (max fallback_poll)
                    self._stopping.wait(min(self.cfg.fallback_poll, 2 ** min(self._noise, 8)))
            if backoff:
                self._stopping.wait(backoff)

    # ---------- syncing (main thread) ----------
    def _do_sync(self, why, push=None):
        push = self.cfg.auto_push if push is None else push
        self.last_attempt = time.time()
        self._set("syncing", why)
        try:
            rep = self.sync.push() if push else self.sync.pull()
        except Exception as e:
            if is_network_error(e):
                log.warning("offline: %s", type(e).__name__)
                self._set("offline", f"no connection ({type(e).__name__}); retrying every "
                                     f"{self.cfg.fallback_poll}s")
            else:
                log.exception("sync failed")
                self._set("error", f"{type(e).__name__}: {str(e)[:200]}")
            return
        finally:
            try:
                self._publish_cursor()
            except Exception:
                pass
        with self._lock:
            self.last_result = summarize(rep)
            self.conflicts = sorted(set(rep.conflicts + rep.rev_conflicts + rep.delete_conflicts))
            if rep.kept_remote:     # protected files, last ones kept
                self.kept_remote = [{"file": a, "copy": b, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
                                    for a, b in rep.kept_remote]
        if rep.has_conflict:
            self._set("conflict", f"{len(self.conflicts)} conflicted file(s); resolve in "
                                  f"{self.sync.f.local} (git add + git commit)")
        elif rep.error:
            self._set("error", rep.error)
        else:
            self.last_ok = time.strftime("%Y-%m-%d %H:%M:%S")
            msg = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in self.last_result.items())
            self._set("paused" if self.paused else "synced", msg or "up to date")

    def _quiet(self):
        try:
            return self.sync.advance_if_quiet()
        except Exception as e:      # let the real sync path classify the error
            log.info("quiet check failed (%s)", type(e).__name__)
            return False

    def _local_signature(self):
        """Stable token for pending local work. Deferred hot files are left out; due hot files
        count by name only (their hash changes every scan)."""
        changed, deleted = self.sync.local_changes()
        now = time.time()
        items = []
        for rel, ap, h, _ in changed:
            if self.sync.is_deferred(rel, ap, now):
                continue
            items.append((rel, "hot" if self.sync.is_hot(ap, now) else h))
        return tuple(sorted(items)) + tuple(("-", d) for d in deleted)

    def _tick(self, last_sig):
        """Periodic work. Returns the new local-change signature."""
        if self.paused:
            return None
        now = time.time()
        if self.state in ("error", "offline"):
            if now - self.last_attempt >= self.cfg.fallback_poll:
                self._do_sync("retry")
            return None
        if self.state == "conflict":
            if not gitops.merge_in_progress(self.sync.f.local) and \
                    now - self.last_attempt >= self.cfg.fallback_poll:
                self._do_sync("re-check after conflict")
            return None
        if not self.cfg.auto_push:
            return None
        sig = self._local_signature()
        if sig and sig == last_sig:          # unchanged for one scan interval -> settled
            self._do_sync(f"local changes ({len(sig)})", push=True)
            return None
        return sig or None

    def _stop_from_signal(self, *_):
        self._stopping.set()
        threading.Thread(target=self.q.put, args=(("cmd", "stop"),), daemon=True).start()

    def run(self):
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, self._stop_from_signal)
            signal.signal(signal.SIGINT, self._stop_from_signal)
        server = self.server_cls(self.control_addr, self.handle_command)
        server.start()
        log.info("daemon started pid=%s control=%s", os.getpid(), self.control_addr)
        try:
            self.sync.setup()
            threading.Thread(target=self._longpoll_loop, name="longpoll", daemon=True).start()
            self._do_sync("startup")
            last_sig = None
            while True:
                try:
                    kind, arg = self.q.get(timeout=self.cfg.local_scan)
                except queue.Empty:
                    kind, arg = "tick", None
                if kind == "cmd":
                    if arg == "stop":
                        break
                    if arg == "pause":
                        self.paused = True
                        self._set("paused", "paused by user")
                    elif arg == "resume":
                        self.paused = False
                        self._cursor_changed.set()
                        self._do_sync("resumed")
                    elif arg == "sync-now":
                        self._do_sync("sync now", push=True)
                    last_sig = None
                elif kind in ("remote", "lp_error"):
                    if self.paused:
                        self._cursor_changed.set()
                    elif kind == "remote" and self.state in ("synced", "paused") and self._quiet():
                        self._noise += 1
                        self._publish_cursor()
                    else:
                        self._noise = 0
                        self._do_sync("remote changes" if kind == "remote" else "longpoll retry")
                else:
                    try:
                        last_sig = self._tick(last_sig)
                    except Exception as e:
                        log.exception("tick failed")
                        self._set("error", f"{type(e).__name__}: {str(e)[:200]}")
        finally:
            self._stopping.set()
            self._cursor_changed.set()
            server.close()
            self._set(STOPPED, "daemon stopped")
            log.info("daemon stopped")
