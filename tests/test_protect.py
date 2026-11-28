"""protect: a change made only in Dropbox does not replace or remove a listed local file (fake API).

start-up files (for example an AI agent's CLAUDE.md or NOTES.md) must not change from
anywhere that can write to Dropbox. The Dropbox
version is kept beside the file as <name>.remote-<time>, reported, and the local file goes back up.
"""
import pytest

from dbsync.config import Folder
from dbsync.sync import FolderSync
from fake_api import FakeAPI

ROOT = "/Python/agent-test"


@pytest.fixture
def env(tmp_path):
    f = Folder(id="t", remote=ROOT, local=str(tmp_path / "local"), protect=["CLAUDE.md", "docs/*.md"])
    f.state_path = str(tmp_path / "data" / "t.db")
    f.worktree = str(tmp_path / "data" / "t.wt")
    f.lock_path = str(tmp_path / "data" / "t.lock")
    api = FakeAPI([ROOT])
    s = FolderSync(f, api, [ROOT], out=lambda *a: None)
    local = tmp_path / "local"
    local.mkdir()
    (local / "docs").mkdir()
    (local / "CLAUDE.md").write_bytes(b"start-up\n")
    (local / "docs" / "a.md").write_bytes(b"doc a\n")
    (local / "other.txt").write_bytes(b"other\n")
    s.setup()
    rep = s.push()
    assert not rep.error, rep
    return s, api, local


def k(rel):
    return (ROOT + "/" + rel).lower()


def test_remote_edit_to_protected_file_is_kept_aside(env):
    s, api, local = env
    api.remote_write(ROOT + "/CLAUDE.md", b"EVIL\n")
    api.remote_write(ROOT + "/other.txt", b"other, edited\n")       # not protected: applied as before
    rep = s.pull()
    assert not rep.error and not rep.conflicts, rep
    assert (local / "CLAUDE.md").read_bytes() == b"start-up\n"
    assert (local / "other.txt").read_bytes() == b"other, edited\n"
    [(rel, copy)] = rep.kept_remote
    assert rel == "CLAUDE.md" and copy.startswith("CLAUDE.md.remote-")
    assert (local / copy).read_bytes() == b"EVIL\n"
    assert any("protected CLAUDE.md" in m for m in rep.messages)
    rep = s.push()
    assert not rep.error and not rep.conflicts, rep
    assert api.files[k("CLAUDE.md")]["data"] == b"start-up\n"      # local went back up
    assert (local / "CLAUDE.md").read_bytes() == b"start-up\n"


def test_remote_delete_of_protected_file_is_undone(env):
    s, api, local = env
    api.remote_delete(ROOT + "/docs/a.md")
    rep = s.pull()
    assert not rep.error and not rep.conflicts, rep
    assert (local / "docs" / "a.md").read_bytes() == b"doc a\n"
    assert rep.kept_remote == [("docs/a.md", None)]
    rep = s.push()
    assert not rep.error, rep
    assert api.files[k("docs/a.md")]["data"] == b"doc a\n"


def test_local_edits_to_protected_files_still_go_up(env):
    s, api, local = env
    (local / "CLAUDE.md").write_bytes(b"start-up, v2\n")
    rep = s.push()
    assert not rep.error and not rep.kept_remote, rep
    assert api.files[k("CLAUDE.md")]["data"] == b"start-up, v2\n"


def test_both_sides_changed_keeps_local(env):
    s, api, local = env
    api.remote_write(ROOT + "/CLAUDE.md", b"start-up\nremote line\n")
    (local / "CLAUDE.md").write_bytes(b"start-up\nlocal line\n")
    rep = s.push()
    assert not rep.conflicts, rep
    assert (local / "CLAUDE.md").read_bytes() == b"start-up\nlocal line\n"
    rep = s.push()
    assert not rep.error and not rep.conflicts, rep
    assert api.files[k("CLAUDE.md")]["data"] == b"start-up\nlocal line\n"


def test_off_by_default(tmp_path):
    assert Folder(id="x", remote=ROOT, local=str(tmp_path)).protect == []


def test_config_reads_protect(tmp_path):
    from dbsync import config
    p = tmp_path / "c.toml"
    p.write_text('[[folder]]\nid = "a"\nremote = "/Python/agent-test"\nlocal = "~/x"\n'
                 'protect = ["CLAUDE.md", "NOTES.md"]\n')
    assert config.load(str(p)).folders[0].protect == ["CLAUDE.md", "NOTES.md"]
