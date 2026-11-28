"""Phase 2: delete and rename propagation (fake API, no network)."""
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


def k(rel):
    return (ROOT + "/" + rel).lower()


def tracked(repo, branch):
    return sorted(gitops.git(repo, "ls-tree", "-r", "--name-only", branch).stdout.split())


def synced(env, files):
    s, api, local = env
    for rel, data in files.items():
        api.remote_write(ROOT + "/" + rel, data)
    s.setup(); s.pull()
    return s, api, local


# ---------- local -> remote ----------
def test_local_delete_deletes_remote_with_parent_rev(env):
    s, api, local = synced(env, {"a.txt": b"a\n", "sub/b.txt": b"b\n"})
    rev = api.files[k("a.txt")]["rev"]
    (local / "a.txt").unlink()
    rep = s.push()
    assert rep.deleted_remote == ["a.txt"] and not rep.has_conflict
    assert ("delete", ROOT + "/a.txt", rev) in api.calls
    assert k("a.txt") not in api.files and k("sub/b.txt") in api.files
    assert s.state.get("a.txt") is None
    assert tracked(local, "dropbox") == ["sub/b.txt"]
    assert gitops.is_ancestor(local, "dropbox", "main")
    assert s.push().deleted_remote == []          # idempotent
    assert s.pull().remote_deleted == []          # our own delete is not echoed back


def test_local_delete_with_stale_rev_refused(env):
    s, api, local = synced(env, {"a.txt": b"base\n"})
    (local / "a.txt").unlink()
    s.pull()                                       # commit the deletion on main
    # someone edits it remotely after our last sync but before our delete
    api.before_upload = None
    real_delete = api.delete

    def racing_delete(path, parent_rev):
        api.remote_write(ROOT + "/a.txt", b"remote edit\n")
        return real_delete(path, parent_rev)
    api.delete = racing_delete
    rep = s.push()
    assert rep.rev_conflicts == ["a.txt"] and rep.deleted_remote == []
    assert api.files[k("a.txt")]["data"] == b"remote edit\n"     # NOT deleted
    assert rep.conflicts == ["a.txt"]               # modify/delete conflict on main
    assert (local / "a.txt").read_text() == "remote edit\n"     # remote version kept


def test_local_delete_when_remote_already_changed_becomes_conflict(env):
    s, api, local = synced(env, {"a.txt": b"base\n"})
    (local / "a.txt").unlink()
    api.remote_write(ROOT + "/a.txt", b"newer\n")
    rep = s.push()
    assert rep.conflicts == ["a.txt"] and rep.deleted_remote == []
    assert k("a.txt") in api.files
    assert not any(c[0] == "delete" for c in api.calls)


def test_local_rename_uses_move(env):
    s, api, local = synced(env, {"old/name.txt": b"same content\n", "keep.txt": b"k\n"})
    rev = api.files[k("old/name.txt")]["rev"]
    os.makedirs(local / "new")
    os.rename(local / "old/name.txt", local / "new/name.txt")
    rep = s.push()
    assert rep.moved_remote == [("old/name.txt", "new/name.txt")]
    assert rep.uploaded == [] and rep.deleted_remote == []
    assert ("move", ROOT + "/old/name.txt", ROOT + "/new/name.txt", rev) in api.calls
    assert k("new/name.txt") in api.files and k("old/name.txt") not in api.files
    assert s.state.get("old/name.txt") is None and s.state.get("new/name.txt")
    assert tracked(local, "dropbox") == ["keep.txt", "new/name.txt"]
    assert s.pull().downloaded == [] and s.push().uploaded == []


def test_local_rename_stale_rev_falls_back_and_refuses_delete(env):
    s, api, local = synced(env, {"a.txt": b"x\n"})
    os.rename(local / "a.txt", local / "b.txt")
    real_move = api.move

    def racing_move(src, dst, expect_rev):
        api.remote_write(ROOT + "/a.txt", b"changed remotely\n")
        return real_move(src, dst, expect_rev)
    api.move = racing_move
    rep = s.push()
    assert rep.moved_remote == [] and rep.uploaded == ["b.txt"]
    assert rep.rev_conflicts == ["a.txt"]
    assert api.files[k("a.txt")]["data"] == b"changed remotely\n"   # not deleted


def test_mass_delete_guard(env):
    s, api, local = synced(env, {f"f{i}.txt": f"{i}\n".encode() for i in range(5)})
    s.max_deletes = 3
    for i in range(5):
        (local / f"f{i}.txt").unlink()
    rep = s.push()
    assert rep.error and rep.deleted_remote == [] and len(api.files) == 5
    rep = s.push(allow_mass_delete=True)
    assert len(rep.deleted_remote) == 5 and not api.files


def test_push_refuses_when_local_folder_missing(env, tmp_path):
    s, api, local = synced(env, {"a.txt": b"x\n"})
    import shutil
    # Windows: git object files are read-only, so clear the flag and retry.
    shutil.rmtree(local, onerror=lambda fn, p, _e: (os.chmod(p, 0o700), fn(p)))
    rep = s.push()
    assert rep.error and k("a.txt") in api.files


def test_delete_outside_root_refused(env):
    s, api, _ = env
    with pytest.raises(OutsideRootError):
        api.delete("/Python/other/a.txt", "r1")
    with pytest.raises(OutsideRootError):
        api.move(ROOT + "/a.txt", "/Python/other/a.txt", "r1")


# ---------- remote -> local ----------
def test_remote_delete_removes_unchanged_local(env):
    s, api, local = synced(env, {"a.txt": b"a\n", "b.txt": b"b\n"})
    api.remote_delete(ROOT + "/a.txt")
    rep = s.pull()
    assert rep.remote_deleted == ["a.txt"] and not rep.has_conflict
    assert not (local / "a.txt").exists() and (local / "b.txt").exists()
    assert s.state.get("a.txt") is None
    assert tracked(local, "main") == ["b.txt"]


def test_remote_folder_delete(env):
    s, api, local = synced(env, {"d/x.txt": b"x\n", "d/e/y.txt": b"y\n", "z.txt": b"z\n"})
    api.remote_delete(ROOT + "/d")
    rep = s.pull()
    assert sorted(rep.remote_deleted) == ["d/e/y.txt", "d/x.txt"]
    assert not (local / "d").exists() and (local / "z.txt").exists()


def test_remote_delete_keeps_locally_changed_file(env):
    s, api, local = synced(env, {"a.txt": b"a\n"})
    (local / "a.txt").write_text("my edit\n", newline="\n")
    api.remote_delete(ROOT + "/a.txt")
    rep = s.pull()
    assert rep.delete_conflicts == ["a.txt"] and rep.has_conflict
    assert (local / "a.txt").read_text() == "my edit\n"
    assert gitops.merge_in_progress(local)
    assert s.push().uploaded == []                 # blocked until resolved
    gitops.git(local, "add", "a.txt"); gitops.git(local, "commit", "-q", "--no-edit")
    rep = s.push()
    assert rep.uploaded == ["a.txt"]               # kept file goes back up as new
    assert api.files[k("a.txt")]["data"] == b"my edit\n"


def test_remote_rename_becomes_local_git_mv(env):
    s, api, local = synced(env, {"a/one.txt": b"content 1\n", "keep.txt": b"k\n"})
    api.remote_move(ROOT + "/a/one.txt", ROOT + "/b/one.txt")
    rep = s.pull()
    assert rep.moved_local == [("a/one.txt", "b/one.txt")]
    assert rep.downloaded == [] and rep.remote_deleted == []
    assert not any(c[0] == "download" and "b/one" in c[1] for c in api.calls)
    assert (local / "b/one.txt").read_text() == "content 1\n" and not (local / "a").exists()
    assert tracked(local, "main") == ["b/one.txt", "keep.txt"]
    assert s.state.get("b/one.txt") and s.state.get("a/one.txt") is None
    assert s.push().uploaded == [] and s.push().deleted_remote == []


def test_remote_rename_with_local_edit_merges(env):
    s, api, local = synced(env, {"a.txt": b"l1\nl2\nl3\nl4\nl5\nl6\n"})
    (local / "a.txt").write_text("l1\nl2\nl3\nl4\nl5\nCHANGED\n", newline="\n")
    api.remote_move(ROOT + "/a.txt", ROOT + "/b.txt")
    rep = s.pull()
    assert rep.moved_local == [("a.txt", "b.txt")] and not rep.conflicts
    assert (local / "b.txt").read_text().endswith("CHANGED\n") and not (local / "a.txt").exists()


def test_deleted_then_recreated_in_same_batch_is_not_deleted(env):
    s, api, local = synced(env, {"a.txt": b"v1\n"})
    api.remote_delete(ROOT + "/a.txt")
    api.remote_write(ROOT + "/a.txt", b"v2\n")
    rep = s.pull()
    assert rep.remote_deleted == [] and rep.downloaded == ["a.txt"]
    assert (local / "a.txt").read_text() == "v2\n"


def test_dry_run_reports_deletes_and_renames(env):
    s, api, local = synced(env, {"a.txt": b"a\n", "b.txt": b"b\n"})
    api.remote_delete(ROOT + "/a.txt")
    api.remote_move(ROOT + "/b.txt", ROOT + "/c.txt")
    rep = s.pull(dry_run=True)
    assert sorted(rep.pending) == ["delete locally a.txt", "rename locally b.txt -> c.txt"]
    assert (local / "a.txt").exists()


def test_hot_file_uploaded_at_most_once_per_interval(env):
    s, api, local = synced(env, {"logs/t.csv": b"a\n", "doc.md": b"d\n"})
    s.settle_seconds, s.hot_upload_interval = 60, 600
    with open(local / "logs/t.csv", "a", newline="\n") as f:
        f.write("b\n")
    assert s.push().uploaded == ["logs/t.csv"]          # first hot upload goes through
    with open(local / "logs/t.csv", "a", newline="\n") as f:
        f.write("c\n")
    (local / "doc.md").write_text("edited\n", newline="\n")
    old = os.path.getmtime(local / "doc.md") - 120
    os.utime(local / "doc.md", (old, old))               # settled file
    rep = s.push()
    assert rep.uploaded == ["doc.md"] and rep.skipped == ["logs/t.csv"]
    s._last_upload["logs/t.csv"] -= 601                  # interval elapsed
    assert s.push().uploaded == ["logs/t.csv"]
    assert api.files[k("logs/t.csv")]["data"] == b"a\nb\nc\n"


def test_file_growing_during_push_does_not_conflict(env):
    s, api, local = synced(env, {"keep.txt": b"k\n"})
    (local / "logs").mkdir()
    (local / "logs/t.csv").write_text("1\n", newline="\n")
    real_upload = api.upload

    def growing_upload(path, local_file, rev=None):
        md = real_upload(path, local_file, rev)
        with open(local / "logs/t.csv", "a", newline="\n") as f:      # appended while we upload
            f.write("2\n")
        return md
    api.upload = growing_upload
    rep = s.push()
    assert rep.uploaded == ["logs/t.csv"] and not rep.conflicts, rep
    assert not gitops.merge_in_progress(local)
    assert (local / "logs/t.csv").read_text() == "1\n2\n"
    api.upload = real_upload
    assert s.push().uploaded == ["logs/t.csv"]
    assert api.files[k("logs/t.csv")]["data"] == b"1\n2\n"


def test_local_wins_only_for_logs(env):
    """after a push, only paths matching local_wins (default logs/**) keep the
    local side; the same race on any other file stops with a normal conflict."""
    s, api, local = synced(env, {"keep.txt": b"k\n"})
    assert s.local_wins == ["logs/**"]
    (local / "notes.md").write_text("1\n", newline="\n")
    real_upload = api.upload

    def growing_upload(path, local_file, rev=None):
        md = real_upload(path, local_file, rev)
        with open(local / "notes.md", "a", newline="\n") as f:
            f.write("2\n")
        return md
    api.upload = growing_upload
    rep = s.push()
    assert rep.conflicts == ["notes.md"], rep
    assert gitops.merge_in_progress(local)


def test_matches_any_globs():
    m = gitops.matches_any
    assert m("logs/a.csv", ["logs/**"]) and m("logs/x/y.log", ["logs/**"])
    assert not m("logsx/a.csv", ["logs/**"]) and not m("docs/logs/a", ["logs/**"])
    assert not m("notes.md", ["logs/**"]) and not m("a", [])
    assert m("deep/dir/f.csv", ["*.csv"])
