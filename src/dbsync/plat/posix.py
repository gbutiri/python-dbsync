"""POSIX implementation: fcntl lock, unix-socket control channel, xdg-open, notify-send."""
import fcntl
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
from contextlib import contextmanager

log = logging.getLogger("dbsync")

# paths + service hint
# moved behind the plat interface.
CONFIG_DIR = os.path.expanduser("~/.config/dbsync")
# DBSYNC_DATA_DIR gives one running copy its own data folder (state, log, status, control socket), so
# more than one folder can be synced by one user, one service per folder. Unset: exactly as before.
DATA_DIR_DEFAULT = os.path.expanduser("~/.local/share/dbsync")
DATA_DIR = os.path.expanduser(os.environ.get("DBSYNC_DATA_DIR") or DATA_DIR_DEFAULT)


def service_hint(action="status"):
    """Text telling the user how to check/start the background service."""
    return f"systemctl --user {action} dbsync"


@contextmanager
def file_lock(path, on_wait=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if on_wait:
                on_wait()
            fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def single_instance(path):
    """Non-blocking exclusive lock held for the process lifetime. Returns handle or None."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fh = open(path, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    return fh


def control_address(data_dir):
    # a copy with its own data folder (DBSYNC_DATA_DIR) keeps its socket there, so two copies never share one.
    if os.path.abspath(data_dir) != os.path.abspath(DATA_DIR_DEFAULT):
        return os.path.join(data_dir, "dbsync.sock")
    run = os.environ.get("XDG_RUNTIME_DIR")
    base = run if run and os.path.isdir(run) else data_dir
    return os.path.join(base, "dbsync.sock")


class ControlServer:
    """One JSON line in ({"cmd": ...}), one JSON line out. Socket mode 0600 (owner only)."""

    def __init__(self, path, handler):
        self.path = path
        self.handler = handler
        self._sock = None

    def start(self):
        if os.path.exists(self.path):
            try:                       # another daemon alive?
                send_command(self.path, "status", timeout=1)
                raise RuntimeError(f"another dbsync daemon is listening on {self.path}")
            except (ConnectionError, OSError):
                os.unlink(self.path)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            s.bind(self.path)
        finally:
            os.umask(old)
        s.listen(4)
        self._sock = s
        threading.Thread(target=self._serve, name="control", daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self._sock.accept()
            except OSError:
                return
            with conn:
                try:
                    conn.settimeout(5)
                    data = b""
                    while not data.endswith(b"\n") and len(data) < 4096:
                        chunk = conn.recv(1024)
                        if not chunk:
                            break
                        data += chunk
                    cmd = json.loads(data.decode() or "{}").get("cmd", "")
                    reply = self.handler(cmd)
                except Exception as e:  # never kill the server thread
                    reply = {"ok": False, "error": type(e).__name__}
                try:
                    conn.sendall((json.dumps(reply) + "\n").encode())
                except OSError:
                    pass

    def close(self):
        if self._sock:
            self._sock.close()
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass


def send_command(path, cmd, timeout=5):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        s.sendall((json.dumps({"cmd": cmd}) + "\n").encode())
        data = b""
        while not data.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
        return json.loads(data.decode() or "{}")
    finally:
        s.close()


def open_path(path):
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.Popen([opener, path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def notify(title, body, urgent=False):
    if not shutil.which("notify-send"):
        log.info("notify (no notify-send): %s: %s", title, body)
        return
    subprocess.Popen(["notify-send", "-a", "dbsync", "-u", "critical" if urgent else "normal",
                      title, body], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False
