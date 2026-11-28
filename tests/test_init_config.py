"""`dbsync init` with no config refuses and writes nothing; a config with the placeholder is refused.


"""
import os

import pytest

from dbsync import cli
from dbsync import config as cfgmod

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def no_sync(monkeypatch, tmp_path):
    monkeypatch.setattr(cfgmod, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(cfgmod, "LOG_PATH", str(tmp_path / "data" / "dbsync.log"))

    def boom(*a, **k):
        raise AssertionError("init must not sync here")
    monkeypatch.setattr(cli, "make_sync", boom)


def test_init_without_config_refuses_and_writes_nothing(no_sync, tmp_path, capsys):
    p = tmp_path / "cfg" / "config.toml"
    assert cli.main(["--config", str(p), "init"]) == cli.EXIT_ERR
    err = capsys.readouterr().err
    assert err.strip() == cli.init_refusal(str(p)).strip()
    assert f"no config at {p}. Nothing was written or synced." in err
    assert "[[folder]]" in err and 'remote = "/CHANGE-ME/your-folder"' in err
    assert not p.exists() and not p.parent.exists()          # nothing written
    assert "my-notes" not in err


def test_no_builtin_folder_in_core():
    import dbsync, glob
    pkg = os.path.dirname(dbsync.__file__)
    for f in glob.glob(os.path.join(pkg, "**", "*.py"), recursive=True):
        assert "/Python/my-notes" not in open(f).read(), f


def test_placeholder_config_is_refused(no_sync, tmp_path, capsys):
    p = tmp_path / "config.toml"
    p.write_text(cfgmod.EXAMPLE_CONFIG)
    with pytest.raises(ValueError, match="CHANGE-ME"):
        cfgmod.load(str(p))
    for cmd in ("init", "pull", "push", "status", "daemon"):
        assert cli.main(["--config", str(p), cmd]) == cli.EXIT_ERR
        assert "CHANGE-ME" in capsys.readouterr().err
    assert p.read_text() == cfgmod.EXAMPLE_CONFIG          # never overwritten


def test_edited_example_loads(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(cfgmod.EXAMPLE_CONFIG.replace('"CHANGE-ME"', '"work"')
                 .replace("/CHANGE-ME/your-folder", "/Python/work")
                 .replace("~/CHANGE-ME/your-folder", str(tmp_path / "work")))
    cfg = cfgmod.load(str(p))
    assert cfg.folders[0].remote == "/Python/work" and cfg.roots == ["/Python/work"]
    assert cfg.ntfy_alerts is False


def test_existing_config_without_placeholder_still_loads(tmp_path):
    # the shape of an existing install's config (no ntfy_script/local_wins keys): unchanged behaviour
    p = tmp_path / "config.toml"
    p.write_text('[settings]\nntfy_alerts = true\n\n[[folder]]\nid = "notes"\n'
                 'remote = "/Python/my-notes"\nlocal = "~/my-notes"\n')
    cfg = cfgmod.load(str(p))
    assert cfg.folders[0].remote == "/Python/my-notes" and cfg.ntfy_alerts is True


def test_shipped_example_matches_default():
    with open(os.path.join(REPO, "config", "example.toml")) as f:
        assert f.read() == cfgmod.EXAMPLE_CONFIG
