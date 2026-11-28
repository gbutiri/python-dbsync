"""push_only: one way, local -> Dropbox (fake API, no network).

Two proofs for syncing
live chat files: (1) a change or a delete made only on the Dropbox side never replaces or removes a local file;
(2) a first sync against files already in Dropbox pulls nothing down over a newer local file.
"""
import pytest

from dbsync.config import Folder
from dbsync.sync import FolderSync
from fake_api import FakeAPI

ROOT = "/Backups/chats/-home-test"


@pytest.fixture
def env(tmp_path):
    f = Folder(id="t", remote=ROOT, local=str(tmp_path / "local"))
    f.state_path = str(tmp_path / "data" / "t.db")
    f.worktree = str(tmp_path / "data" / "t.wt")
    f.lock_path = str(tmp_path / "data" / "t.lock")
    api = FakeAPI([ROOT])
    s = FolderSync(f, api, [ROOT], out=lambda *a: None, push_only=True)
    return s, api, tmp_path / "local"


def k(rel):
    return (ROOT + "/" + rel).lower()


def test_remote_edit_and_delete_never_reach_local(env):
    s, api, local = env
    local.mkdir()
    (local / "chat.jsonl").write_bytes(b"line 1\n")
    (local / "other.jsonl").write_bytes(b"other\n")
    s.setup()
    rep = s.push()
    assert not rep.error and sorted(rep.uploaded) == ["chat.jsonl", "other.jsonl"]

    api.remote_write(ROOT + "/chat.jsonl", b"EDITED IN DROPBOX\n")   # another device edits
    api.remote_delete(ROOT + "/other.jsonl")                        # and deletes
    (local / "chat.jsonl").write_bytes(b"line 1\nline 2\n")         # the session keeps writing

    rep = s.push()
    assert not rep.error and not rep.conflicts, rep
    assert (local / "chat.jsonl").read_bytes() == b"line 1\nline 2\n"   # local not replaced
    assert (local / "other.jsonl").read_bytes() == b"other\n"           # local not removed
    assert api.files[k("chat.jsonl")]["data"] == b"line 1\nline 2\n"    # local copy won in Dropbox
    assert api.files[k("other.jsonl")]["data"] == b"other\n"            # deleted file uploaded again

    api.remote_write(ROOT + "/chat.jsonl", b"EDITED AGAIN\n")       # an edit with no local change
    rep = s.pull()
    assert (local / "chat.jsonl").read_bytes() == b"line 1\nline 2\n"   # a pull alone changes nothing
    rep = s.push()
    assert not rep.error
    assert api.files[k("chat.jsonl")]["data"] == b"line 1\nline 2\n"


def test_first_sync_over_existing_remote_pulls_nothing_down(env):
    s, api, local = env
    api.remote_write(ROOT + "/old.jsonl", b"same\n")              # already copied up, unchanged since
    api.remote_write(ROOT + "/live.jsonl", b"older copy\n")       # copied up, then grew locally
    api.remote_write(ROOT + "/only-in-dropbox.jsonl", b"x\n")     # not on this machine
    local.mkdir()
    (local / "old.jsonl").write_bytes(b"same\n")
    (local / "live.jsonl").write_bytes(b"older copy\nnewer line\n")

    s.setup()
    s.pull()                                                      # what `dbsync init` does
    assert (local / "live.jsonl").read_bytes() == b"older copy\nnewer line\n"
    assert not (local / "only-in-dropbox.jsonl").exists()          # nothing pulled into the folder
    rep = s.push()
    assert not rep.error and not rep.conflicts, rep
    assert rep.uploaded == ["live.jsonl"]                          # the unchanged file is not re-sent
    assert api.files[k("live.jsonl")]["data"] == b"older copy\nnewer line\n"
    assert (local / "live.jsonl").read_bytes() == b"older copy\nnewer line\n"


def test_file_added_only_in_dropbox_is_left_alone(env):
    # before the fix the next push deleted it from Dropbox.
    s, api, local = env
    local.mkdir()
    (local / "a.jsonl").write_bytes(b"a\n")
    s.setup()
    s.push()
    api.remote_write(ROOT + "/new-in-dropbox.txt", b"x\n")
    api.remote_move(ROOT + "/a.jsonl", ROOT + "/renamed.jsonl")      # and a remote rename
    rep = s.push()
    assert not rep.error, rep
    assert not rep.deleted_remote, rep
    assert api.files[k("new-in-dropbox.txt")]["data"] == b"x\n"
    assert not (local / "new-in-dropbox.txt").exists()
    assert (local / "a.jsonl").read_bytes() == b"a\n"
    assert api.files[k("a.jsonl")]["data"] == b"a\n"
    rep = s.push()                                   # and again: still nothing deleted
    assert not rep.deleted_remote and k("new-in-dropbox.txt") in api.files
