import hashlib
import os
import sys

import pytest

from dbsync.api import OutsideRootError, assert_within_configured_roots, validate_root
from dbsync.hashing import BLOCK, content_hash_bytes, content_hash_file
from dbsync.ignore import IgnoreRules

R = IgnoreRules()


@pytest.mark.parametrize("p", [".git/config", "a/.git/HEAD", ".git", "env_demo/x.txt", "x/env_py3/lib/a.py",
                               ".venv/bin/python", "venv/a", "node_modules/x/y.js", "a/__pycache__/m.pyc",
                               "m.pyc", ".dbsync/state", "_dbsync_test/env_demo/x.txt"])
def test_ignored(p):
    assert R.is_ignored(p)


@pytest.mark.parametrize("p", [".env", "a/b/.env", "_dbsync_test/.env", "hello.txt", "environment.py",
                               "env.txt", "my_env_x/a.txt", "src/venvtools.py", ".envrc", "gitnotes.md"])
def test_not_ignored(p):
    assert not R.is_ignored(p)


def test_env_never_ignored_even_by_extra_patterns():
    r = IgnoreRules([".env", ".*"])
    assert not r.is_ignored(".env") and not r.is_ignored("sub/.env")
    assert r.is_ignored(".bashrc")


def test_hash_empty():
    assert content_hash_bytes(b"") == hashlib.sha256(b"").hexdigest()


def test_hash_small():
    d = b"hello"
    assert content_hash_bytes(d) == hashlib.sha256(hashlib.sha256(d).digest()).hexdigest()


def test_hash_multiblock_file(tmp_path):
    data = os.urandom(BLOCK) + b"x" * 1000
    exp = hashlib.sha256(hashlib.sha256(data[:BLOCK]).digest()
                         + hashlib.sha256(data[BLOCK:]).digest()).hexdigest()
    p = tmp_path / "f"
    p.write_bytes(data)
    assert content_hash_bytes(data) == exp == content_hash_file(p)


ROOTS = ["/Python/my-notes"]


@pytest.mark.parametrize("p", ["/Python/my-notes", "/Python/my-notes/a.txt", "/python/MY-NOTES/x/y",
                               "/Python/my-notes/_dbsync_test/.env"])
def test_within(p):
    assert assert_within_configured_roots(p, ROOTS) == p


@pytest.mark.parametrize("p", ["/", "/Python", "/Python/my-notes-evil/x", "/Python/my-notes/../other",
                               "/Python/my-notes/./x", "Python/my-notes/x", "", "/Other/my-notes"])
def test_outside(p):
    with pytest.raises(OutsideRootError):
        assert_within_configured_roots(p, ROOTS)


@pytest.mark.parametrize("r", ["/", "/Python", "", "/Python/.."])
def test_bad_roots(r):
    with pytest.raises(OutsideRootError):
        validate_root(r)


def test_api_module_delete_calls_are_rev_checked_only():
    import re
    import dbsync.api
    src = open(dbsync.api.__file__).read()   # the installed or the checked-out package
    assert "com.dropbox.ignored" not in src and "permanently_delete" not in src
    assert "delete_batch" not in src and "move_batch" not in src
    deletes = re.findall(r"files_delete\w*[^\n]*", src)
    assert deletes and all("parent_rev=parent_rev" in d for d in deletes), deletes
    assert len(re.findall(r"files_move\w*", src)) == 1
    pkg = os.path.dirname(dbsync.api.__file__)
    for root, _, files in os.walk(pkg):
        for fn in files:
            if fn.endswith(".py") and fn != "api.py":
                body = open(os.path.join(root, fn)).read()
                assert "files_delete" not in body and "files_move" not in body, fn
                assert "com.dropbox.ignored" not in body, fn


def test_api_delete_requires_parent_rev():
    from dbsync.api import DropboxAPI
    api = object.__new__(DropboxAPI)
    api.roots = ["/python/my-notes"]
    with pytest.raises(ValueError):
        api.delete("/Python/my-notes/a.txt", None)
    with pytest.raises(OutsideRootError):
        api.delete("/Python/x/a.txt", "r1")


# roots come from the
# config's [[folder]] entries (no hardcoded ALLOWED_ROOTS); "/" and empty roots are refused.
def _cfg(tmp_path, remote_line):
    p = tmp_path / "config.toml"
    # as_posix(): a Windows path's backslashes are escapes inside a TOML basic string.
    p.write_text(f'[[folder]]\nid = "t"\n{remote_line}\nlocal = "{tmp_path.as_posix()}/local"\n')
    return str(p)


def test_config_roots_come_from_folders(tmp_path):
    from dbsync import config as cfgmod
    cfg = cfgmod.load(_cfg(tmp_path, 'remote = "/Python/some-other-agent"'))
    assert cfg.roots == ["/Python/some-other-agent"]
    assert assert_within_configured_roots("/Python/some-other-agent/a.txt", cfg.roots)
    with pytest.raises(OutsideRootError):
        assert_within_configured_roots("/Python/my-notes/a.txt", cfg.roots)


@pytest.mark.parametrize("line", ['remote = "/"', 'remote = ""', 'remote = "//"', "",
                                  'remote = "Python/x"', 'remote = "/Python"', 'remote = "/Python/.."'])
def test_config_refuses_bad_roots(tmp_path, line):
    from dbsync import config as cfgmod
    with pytest.raises(ValueError):
        cfgmod.load(_cfg(tmp_path, line))


def test_config_refuses_slash_root(tmp_path):
    from dbsync import config as cfgmod
    with pytest.raises(ValueError, match="not '/'"):
        cfgmod.load(_cfg(tmp_path, 'remote = "/"'))


def test_plat_interface():
    from dbsync import plat
    for name in ("CONFIG_DIR", "DATA_DIR", "service_hint", "run_tray", "file_lock", "ControlServer",
                 "send_command", "control_address", "open_path", "notify", "pid_alive",
                 "single_instance"):
        assert hasattr(plat, name), name
    if sys.platform.startswith("win"):      # Windows values
        assert "schtasks" in plat.service_hint()
        assert plat.CONFIG_DIR == os.path.join(os.environ["APPDATA"], "dbsync")
        assert plat.DATA_DIR == os.path.join(os.environ["LOCALAPPDATA"], "dbsync")
        return
    assert plat.service_hint() == "systemctl --user status dbsync"
    assert plat.CONFIG_DIR == os.path.expanduser("~/.config/dbsync")
    assert plat.DATA_DIR == os.path.expanduser("~/.local/share/dbsync")


def test_anchored_path_pattern_ignored():
    # "tools/cache/" in extra_ignore was not honored (matched per segment).
    from dbsync.ignore import IgnoreRules
    r = IgnoreRules(["build/", ".agent/", "tools/cache/"])
    assert r.is_ignored("tools/cache/pending/a.json")
    assert r.is_ignored_dir("tools/cache")
    assert r.is_ignored_dir("tools/cache/pending")
    assert not r.is_ignored("tools/scripts/run.py")
    assert not r.is_ignored("other/tools/cache/x")      # anchored at the root only
    assert r.is_ignored("build/x") and r.is_ignored("a/build/x")
    assert not r.is_ignored("tools/cache/.env")          # .env is never ignored
