import os

import pytest

from dbsync import gitops
from dbsync.api import OutsideRootError
from dbsync.config import Folder
from dbsync.sync import FolderSync
from fake_api import FakeAPI

ROOT = "/Python/my-notes"


@pytest.fixture
def env(tmp_path):
    f = Folder(id="t", remote=ROOT, local=str(tmp_path / "local"))
    f.state_path = str(tmp_path / "data" / "t.db")
    f.worktree = str(tmp_path / "data" / "t.wt")
    f.lock_path = str(tmp_path / "data" / "t.lock")
    api = FakeAPI([ROOT])
    s = FolderSync(f, api, [ROOT], out=lambda *a: None)
    return s, api, tmp_path / "local"


def show(repo, branch, rel):
    return gitops.git(repo, "show", f"{branch}:{rel}").stdout


def test_init_pull_merge(env):
    s, api, local = env
    api.remote_write(ROOT + "/a.txt", b"one\n")
    api.remote_write(ROOT + "/sub/.env", b"K=1\n")
    api.remote_write(ROOT + "/env_x/ignored.txt", b"no\n")
    s.setup()
    rep = s.pull()
    assert sorted(rep.downloaded) == ["a.txt", "sub/.env"]
    assert (local / "a.txt").read_text() == "one\n"
    assert (local / "sub/.env").read_text() == "K=1\n"     # .env tracked despite global gitignore
    assert not (local / "env_x").exists()
    assert show(local, "main", "sub/.env") == "K=1\n" == show(local, "dropbox", "sub/.env")

    api.remote_write(ROOT + "/a.txt", b"two\n")
    rep = s.pull()
    assert rep.downloaded == ["a.txt"] and not rep.conflicts
    assert (local / "a.txt").read_text() == "two\n"
    assert s.pull().downloaded == []      # idempotent


def test_push_uploads_with_rev_and_ignores(env):
    s, api, local = env
    api.remote_write(ROOT + "/a.txt", b"one\n")
    s.setup(); s.pull()
    rev0 = api.files[(ROOT + "/a.txt").lower()]["rev"]
    (local / "a.txt").write_text("one changed\n", newline="\n")
    (local / "new.txt").write_text("new\n", newline="\n")
    (local / ".env").write_text("TEST=1\n", newline="\n")
    (local / "env_demo").mkdir(); (local / "env_demo/x.txt").write_text("x", newline="\n")
    (local / "node_modules").mkdir(); (local / "node_modules/y.js").write_text("y", newline="\n")
    rep = s.push()
    assert sorted(rep.uploaded) == [".env", "a.txt", "new.txt"], rep
    ups = {c[1]: c[2] for c in api.calls if c[0] == "upload"}
    assert ups[ROOT + "/a.txt"] == rev0 and ups[ROOT + "/new.txt"] is None
    assert not any("env_demo" in k or "node_modules" in k for k in api.files)
    assert show(local, "dropbox", "a.txt") == "one changed\n"
    assert gitops.is_ancestor(local, "dropbox", "main")
    assert s.push().uploaded == []         # nothing new
    # remote echo of our own upload is not re-downloaded
    assert s.pull().downloaded == []


def test_conflict_same_file_not_overwritten(env):
    s, api, local = env
    api.remote_write(ROOT + "/a.txt", b"base\n")
    s.setup(); s.pull()
    (local / "a.txt").write_text("local\n", newline="\n")
    api.remote_write(ROOT + "/a.txt", b"remote\n")
    rep = s.push()
    assert rep.conflicts == ["a.txt"] and rep.uploaded == []
    assert api.files[(ROOT + "/a.txt").lower()]["data"] == b"remote\n"
    assert gitops.merge_in_progress(local)
    rep2 = s.push()                         # refuses while merge unresolved
    assert rep2.error and rep2.uploaded == []
    # resolve and push
    (local / "a.txt").write_text("resolved\n", newline="\n")
    gitops.git(local, "add", "a.txt"); gitops.git(local, "commit", "-q", "--no-edit")
    rep3 = s.push()
    assert rep3.uploaded == ["a.txt"]
    assert api.files[(ROOT + "/a.txt").lower()]["data"] == b"resolved\n"


def test_rev_conflict_race(env):
    s, api, local = env
    api.remote_write(ROOT + "/a.txt", b"base\n")
    s.setup(); s.pull()
    (local / "a.txt").write_text("local\n", newline="\n")
    api.before_upload = lambda: api.remote_write(ROOT + "/a.txt", b"sneaky\n")
    rep = s.push()
    assert rep.rev_conflicts == ["a.txt"] and rep.uploaded == []
    assert api.files[(ROOT + "/a.txt").lower()]["data"] == b"sneaky\n"
    assert rep.conflicts == ["a.txt"]       # follow-up pull produced a merge conflict


def test_local_delete_not_pushed_when_disabled(env):
    s, api, local = env
    s.propagate_local_deletes = False
    api.remote_write(ROOT + "/a.txt", b"x\n")
    s.setup(); s.pull()
    (local / "a.txt").unlink()
    rep = s.push()
    assert rep.local_deleted == ["a.txt"] and rep.deleted_remote == []
    assert (ROOT + "/a.txt").lower() in api.files
    assert not any(c[0] == "delete" for c in api.calls)


def test_dry_run_changes_nothing(env):
    s, api, local = env
    api.remote_write(ROOT + "/a.txt", b"x\n")
    s.setup()
    rep = s.pull(dry_run=True)
    assert rep.pending == ["download a.txt"] and not (local / "a.txt").exists()
    assert s.state.cursor is None


def test_outside_root_refused(env, tmp_path):
    s, api, _ = env
    p = tmp_path / "f"; p.write_text("x", newline="\n")
    with pytest.raises(OutsideRootError):
        api.upload("/Python/other/f", str(p))
    with pytest.raises(OutsideRootError):
        s.remote_path("../other/f")


def test_cursor_reset_falls_back_to_full_list(env):
    s, api, local = env
    api.remote_write(ROOT + "/a.txt", b"x\n")
    s.setup(); s.state.set_cursor("bad")
    assert s.pull().downloaded == ["a.txt"]
