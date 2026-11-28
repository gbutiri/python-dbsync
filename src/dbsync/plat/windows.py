"""Windows implementation of the dbsync platform interface (see plat/__init__.py).

The Windows desktop version of dbsync.
Same names as posix.py:

    CONFIG_DIR, DATA_DIR         %APPDATA%\\dbsync and %LOCALAPPDATA%\\dbsync
    file_lock(path, on_wait)     msvcrt.locking on byte 0 of the lock file
    single_instance(path)        non-blocking msvcrt lock held for the process lifetime
    control_address(data_dir)    path of control.json (port + token of the channel)
    ControlServer(addr, handler) 127.0.0.1 TCP, one JSON line in, one out, token-checked
    send_command(addr, cmd)      client side
    open_path(path)              os.startfile
    notify(title, body, urgent)  Windows toast through PowerShell (no extra package)
    pid_alive(pid)               OpenProcess + GetExitCodeProcess
    service_hint()               how to start the daemon here

The channel: AF_UNIX with mode 0600 is the posix guard. Here the daemon listens on
127.0.0.1 only, on a random port, and writes {"port", "token", "pid"} to control.json in
the user's own %LOCALAPPDATA%; a command must carry that token, so only someone who can
read the user's profile can drive the daemon.
"""
import ctypes
import hmac
import json
import logging
import msvcrt
import os
import secrets
import socket
import subprocess
import threading
import time
from contextlib import contextmanager

log = logging.getLogger("dbsync")

CONFIG_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~\\AppData\\Roaming"), "dbsync")
DATA_DIR_DEFAULT = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~\\AppData\\Local"), "dbsync")
# DBSYNC_DATA_DIR gives one running copy its own data folder (see posix.py). Unset: exactly as before.
DATA_DIR = os.path.expanduser(os.environ.get("DBSYNC_DATA_DIR") or DATA_DIR_DEFAULT)


# --- locks -----------------------------------------------------------------------------

def _try_lock(fh):
    fh.seek(0)
    try:
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        return False


def _unlock(fh):
    fh.seek(0)
    try:
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass


@contextmanager
def file_lock(path, on_wait=None):
    """Exclusive inter-process lock; waits (calling on_wait once) until it is free."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a+") as fh:
        if not _try_lock(fh):
            if on_wait:
                on_wait()
            while not _try_lock(fh):
                time.sleep(0.2)
        try:
            yield
        finally:
            _unlock(fh)


def single_instance(path):
    """Non-blocking exclusive lock held for the process lifetime. Returns handle or None."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fh = open(path, "a+")
    if not _try_lock(fh):
        fh.close()
        return None
    return fh


# --- control channel -------------------------------------------------------------------

def control_address(data_dir):
    return os.path.join(data_dir, "control.json")


def _read_address(addr):
    try:
        with open(addr, encoding="utf-8") as f:
            d = json.load(f)
        return int(d["port"]), str(d["token"])
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise ConnectionRefusedError(f"no dbsync control channel at {addr}") from e


def _recv_line(conn, limit):
    data = b""
    while not data.endswith(b"\n") and len(data) < limit:
        chunk = conn.recv(65536)
        if not chunk:
            break
        data += chunk
    return data


class ControlServer:
    """One JSON line in ({"cmd": ..., "token": ...}), one JSON line out."""

    def __init__(self, path, handler):
        self.path = path
        self.handler = handler
        self._sock = None
        self._token = secrets.token_hex(16)

    def start(self):
        if os.path.exists(self.path):
            try:                       # another daemon alive?
                send_command(self.path, "status", timeout=1)
                raise RuntimeError(f"another dbsync daemon is listening ({self.path})")
            except (ConnectionError, OSError):
                try:
                    os.unlink(self.path)
                except OSError:
                    pass
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        s.listen(4)
        self._sock = s
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"port": s.getsockname()[1], "token": self._token, "pid": os.getpid()}, f)
        for attempt in range(20):      # a client reading it blocks the replace on Windows
            try:
                os.replace(tmp, self.path)
                break
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.05)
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
                    msg = json.loads(_recv_line(conn, 4096).decode() or "{}")
                    if not hmac.compare_digest(str(msg.get("token", "")), self._token):
                        reply = {"ok": False, "error": "bad token"}
                    else:
                        reply = self.handler(msg.get("cmd", ""))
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
            with open(self.path, encoding="utf-8") as f:
                mine = json.load(f).get("token") == self._token
        except (OSError, ValueError):
            mine = False
        if mine:                       # never remove another daemon's address file
            try:
                os.unlink(self.path)
            except OSError:
                pass


def send_command(path, cmd, timeout=5):
    port, token = _read_address(path)
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    try:
        s.sendall((json.dumps({"cmd": cmd, "token": token}) + "\n").encode())
        return json.loads(_recv_line(s, 1 << 20).decode() or "{}")
    finally:
        s.close()


# --- desktop ---------------------------------------------------------------------------

def open_path(path):
    os.startfile(path)


# Toast through the WinRT API that Windows PowerShell 5.1 can reach without any module.
# Title and body travel in environment variables, never inside the script text.
_TOAST_PS = r"""
$null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$null = [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
$x = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$t = $x.GetElementsByTagName('text')
$null = $t.Item(0).AppendChild($x.CreateTextNode($env:DBSYNC_TOAST_TITLE))
$null = $t.Item(1).AppendChild($x.CreateTextNode($env:DBSYNC_TOAST_BODY))
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show([Windows.UI.Notifications.ToastNotification]::new($x))
"""


def notify(title, body, urgent=False):
    env = dict(os.environ, DBSYNC_TOAST_TITLE=str(title)[:200], DBSYNC_TOAST_BODY=str(body)[:600])
    try:
        subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                          "-Command", _TOAST_PS], env=env, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    except OSError:
        log.info("notify (no toast): %s: %s", title, body)


_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


def pid_alive(pid):
    try:
        pid = int(pid)
    except (ValueError, TypeError):
        return False
    if pid <= 0:
        return False
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return False                   # no such process (or no right to see it)
    try:
        code = ctypes.c_ulong()
        if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
            return False
        return code.value == _STILL_ACTIVE
    finally:
        k32.CloseHandle(h)


def service_hint(action="status"):
    """The "is it running?" text (posix: systemctl --user <action> dbsync)."""
    if action == "start":
        return "schtasks /Run /TN dbsync   (or: dbsync daemon)"
    return f"schtasks /Query /TN dbsync   (action {action}: Task Scheduler, task 'dbsync')"
