# Tests for dbsync/plat/windows.py and windows_tray.py (Windows only).
# the Windows desktop version of dbsync.
import os
import sys

import pytest

pytestmark = pytest.mark.skipif(not sys.platform.startswith("win"), reason="Windows only")


def test_paths():
    from dbsync.plat import windows as w
    assert w.CONFIG_DIR == os.path.join(os.environ["APPDATA"], "dbsync")
    assert w.DATA_DIR == os.path.join(os.environ["LOCALAPPDATA"], "dbsync")


def test_control_channel_roundtrip_and_token(tmp_path):
    import json
    import socket
    from dbsync.plat import windows as w
    addr = w.control_address(str(tmp_path))
    srv = w.ControlServer(addr, lambda cmd: {"ok": True, "cmd": cmd})
    srv.start()
    try:
        assert w.send_command(addr, "status") == {"ok": True, "cmd": "status"}
        port = json.load(open(addr))["port"]
        s = socket.create_connection(("127.0.0.1", port), timeout=5)       # no token
        s.sendall(b'{"cmd": "pause"}\n')
        assert json.loads(s.recv(4096).decode())["error"] == "bad token"
        s.close()
        with pytest.raises(RuntimeError):                                   # second daemon
            w.ControlServer(addr, lambda c: {}).start()
    finally:
        srv.close()
    assert not os.path.exists(addr)
    with pytest.raises(ConnectionError):
        w.send_command(addr, "status", timeout=1)


def test_stale_address_file_is_replaced(tmp_path):
    from dbsync.plat import windows as w
    addr = w.control_address(str(tmp_path))
    with open(addr, "w") as f:
        f.write('{"port": 1, "token": "x"}')        # a dead daemon's leftover
    srv = w.ControlServer(addr, lambda cmd: {"ok": True})
    srv.start()
    try:
        assert w.send_command(addr, "status")["ok"]
    finally:
        srv.close()


def test_locks(tmp_path):
    from dbsync.plat import windows as w
    p = str(tmp_path / "x.lock")
    h = w.single_instance(p)
    assert h is not None
    assert w.single_instance(p) is None
    h.close()
    assert w.single_instance(p) is not None
    with w.file_lock(str(tmp_path / "f.lock")):
        pass


def test_pid_alive():
    from dbsync.plat import windows as w
    assert w.pid_alive(os.getpid())
    assert not w.pid_alive(0)
    assert not w.pid_alive("nope")


def test_service_hint():
    from dbsync.plat import windows as w
    assert "schtasks" in w.service_hint() and "schtasks" in w.service_hint("start")


def test_tray_state_without_running_the_icon(tmp_path):
    import json
    pytest.importorskip("pystray")
    from dbsync.plat import windows_tray as wt
    for state in wt.LABEL:
        assert wt._icon(state).size == (64, 64)
    sp = tmp_path / "status.json"
    t = wt.Tray(str(sp), str(tmp_path / "control.json"), str(tmp_path), str(tmp_path / "log"))
    t.refresh()
    assert t.state == "stopped"
    sp.write_text(json.dumps({"state": "synced", "pid": os.getpid(), "last_sync": "2026-11-27T21:40:00"}))
    t.refresh()
    assert t.state == "synced" and t.line.endswith("21:40")
