"""Daemon loop with the fake API and a real control socket (in tmp)."""
import os
import threading
import time

import pytest

from dbsync import plat
from dbsync.config import Config, Folder
from dbsync.daemon import Daemon
from dbsync.status import effective_state, read_status
from dbsync.sync import FolderSync
from fake_api import FakeAPI

ROOT = "/Python/my-notes"


class SlowLongpollAPI(FakeAPI):
    def longpoll(self, cursor, timeout):
        for _ in range(20):
            if len(self.events) > int(cursor):
                return True, None
            time.sleep(0.02)
        return False, None


def wait_for(fn, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.03)
    raise AssertionError("timeout waiting for condition")


@pytest.fixture
def daemon(tmp_path):
    f = Folder(id="t", remote=ROOT, local=str(tmp_path / "local"))
    f.state_path = str(tmp_path / "data" / "t.db")
    f.worktree = str(tmp_path / "data" / "t.wt")
    f.lock_path = str(tmp_path / "data" / "t.lock")
    cfg = Config(folders=[f], longpoll_timeout=30, fallback_poll=1, local_scan=0.2,
                 ntfy_alerts=False)
    api = SlowLongpollAPI([ROOT])
    status = str(tmp_path / "data" / "status.json")
    sock = str(tmp_path / "ctl.sock")
    box = {}

    def run():
        s = FolderSync(f, api, [ROOT], out=lambda *a: None)    # SQLite lives in this thread
        d = Daemon(cfg, s, api, status, (plat.ControlServer, sock))
        box["d"] = d
        d.run()
        box["clean_exit"] = True        # run() returned normally (no exception)
    api.remote_write(ROOT + "/first.txt", b"1\n")
    t = threading.Thread(target=run, daemon=True)
    t.start()
    box["t"] = t
    st = lambda: read_status(status) or {}
    wait_for(lambda: st().get("state") == "synced")
    yield api, st, sock, tmp_path / "local", box
    try:
        plat.send_command(sock, "stop")
    except OSError:
        pass
    t.join(5)


def test_daemon_pulls_remote_changes_and_reports_states(daemon):
    api, st, sock, local, _ = daemon
    assert (local / "first.txt").read_text() == "1\n"
    s = st()
    assert s["pid"] == os.getpid() and s["folder"]["remote"] == ROOT
    api.remote_write(ROOT + "/second.txt", b"2\n")
    wait_for(lambda: (local / "second.txt").exists())
    wait_for(lambda: st().get("state") == "synced")
    states = [h[1] for h in st()["history"]]
    assert "syncing" in states and states[-1] == "synced"


def test_pause_resume_and_status_command(daemon):
    api, st, sock, local, _ = daemon
    assert plat.send_command(sock, "pause")["ok"]
    wait_for(lambda: st().get("state") == "paused")
    api.remote_write(ROOT + "/while_paused.txt", b"p\n")
    time.sleep(0.8)
    assert not (local / "while_paused.txt").exists()
    r = plat.send_command(sock, "status")
    assert r["ok"] and r["status"]["paused"] is True
    assert plat.send_command(sock, "resume")["ok"]
    wait_for(lambda: (local / "while_paused.txt").exists())
    wait_for(lambda: st().get("state") == "synced")
    assert not plat.send_command(sock, "rm -rf")["ok"]


def test_auto_push_local_change_and_delete(daemon):
    api, st, sock, local, _ = daemon
    (local / "mine.txt").write_text("local\n", newline="\n")
    wait_for(lambda: (ROOT + "/mine.txt").lower() in api.files)
    (local / "first.txt").unlink()
    wait_for(lambda: (ROOT + "/first.txt").lower() not in api.files)
    assert any(c[0] == "delete" for c in api.calls)
    wait_for(lambda: st().get("state") == "synced")


def test_sync_now_and_stop(daemon):
    api, st, sock, local, box = daemon
    assert plat.send_command(sock, "sync-now")["ok"]
    wait_for(lambda: st().get("state") == "synced")
    assert plat.send_command(sock, "stop")["ok"]
    wait_for(lambda: st().get("state") == "stopped")
    assert effective_state(st(), plat.pid_alive) == "stopped"
    assert not os.path.exists(sock)


def test_cli_ctl_stop_exits_cleanly(daemon, monkeypatch, tmp_path, capsys):
    """`dbsync ctl stop`: the daemon
    writes 'stopped' and run() returns normally, so the process exits 0 (systemd's
    Restart=on-failure does not restart it; on Windows it replaces ending the task)."""
    from dbsync import cli
    from dbsync import config as cfgmod
    api, st, sock, local, box = daemon
    monkeypatch.setattr(cfgmod, "DATA_DIR", str(tmp_path / "clidata"))
    monkeypatch.setattr(cfgmod, "LOG_PATH", str(tmp_path / "clidata" / "dbsync.log"))
    monkeypatch.setattr(plat, "control_address", lambda _d: sock)
    assert cli.main(["ctl", "stop"]) == cli.EXIT_OK
    assert capsys.readouterr().out.strip() == "ok"
    wait_for(lambda: st().get("state") == "stopped")
    box["t"].join(5)
    assert not box["t"].is_alive() and box.get("clean_exit")
    assert st()["message"] == "daemon stopped"
    assert cli.main(["ctl", "stop"]) == cli.EXIT_ERR       # nothing listening any more


def test_conflict_state(daemon):
    api, st, sock, local, _ = daemon
    assert plat.send_command(sock, "pause")["ok"]
    wait_for(lambda: st().get("state") == "paused")
    (local / "first.txt").write_text("local edit\n", newline="\n")
    api.remote_write(ROOT + "/first.txt", b"remote edit\n")
    assert plat.send_command(sock, "resume")["ok"]
    wait_for(lambda: st().get("state") == "conflict")
    assert st()["conflicts"] == ["first.txt"]


def test_effective_state_dead_pid():
    assert effective_state(None, lambda p: True) == "stopped"
    assert effective_state({"state": "synced", "pid": 1}, lambda p: False) == "stopped"
    assert effective_state({"state": "synced", "pid": 1}, lambda p: True) == "synced"


def test_advance_if_quiet(tmp_path):
    f = Folder(id="q", remote=ROOT, local=str(tmp_path / "local"))
    f.state_path = str(tmp_path / "d" / "q.db"); f.worktree = str(tmp_path / "d" / "q.wt")
    f.lock_path = str(tmp_path / "d" / "q.lock")
    api = FakeAPI([ROOT])
    s = FolderSync(f, api, [ROOT], out=lambda *a: None)
    api.remote_write(ROOT + "/a.txt", b"a")
    s.setup(); s.pull()
    assert s.advance_if_quiet() is True          # empty batch: cursor advanced, nothing synced
    api.remote_write(ROOT + "/b.txt", b"b")
    cur = s.state.cursor
    assert s.advance_if_quiet() is False and s.state.cursor == cur   # real change: untouched
    assert s.pull().downloaded == ["b.txt"]
