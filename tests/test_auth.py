"""`dbsync auth` writes the three keys, keeps a backup, prints no secret."""
import os
import stat

from dbsync import auth


class R:
    ok = True
    status_code = 200

    def json(self):
        return {"refresh_token": "REFRESH-SECRET", "scope": "files.content.read files.content.write files.metadata.read"}


def test_auth_writes_new_file_without_printing_secrets(tmp_path):
    p = tmp_path / "s" / "api.env"
    said = []
    answers = iter(["APPKEY"])
    hidden = iter(["APPSECRET", "THECODE"])
    sent = {}

    def post(url, data, auth, timeout):
        sent.update(data=data, auth=auth)
        return R()

    auth.run(str(p), ask=lambda q: next(answers), ask_hidden=lambda q: next(hidden),
             out=said.append, post=post, open_url=lambda u: None)
    text = p.read_text()
    assert "DROPBOX_APP_KEY=APPKEY" in text and "DROPBOX_APP_SECRET=APPSECRET" in text
    assert "DROPBOX_REFRESH_TOKEN=REFRESH-SECRET" in text
    assert sent["data"]["code"] == "THECODE" and sent["auth"] == ("APPKEY", "APPSECRET")
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    printed = "\n".join(said)
    assert "REFRESH-SECRET" not in printed and "APPSECRET" not in printed and "THECODE" not in printed


def test_auth_replaces_token_and_keeps_backup(tmp_path):
    p = tmp_path / "api.env"
    p.write_text("OTHER=1\nDROPBOX_APP_KEY=K\nDROPBOX_APP_SECRET=S\nDROPBOX_REFRESH_TOKEN=OLD\n")
    auth.run(str(p), ask=lambda q: "", ask_hidden=lambda q: "CODE", out=lambda *a: None,
             post=lambda *a, **k: R(), open_url=lambda u: None)
    text = p.read_text()
    assert "OTHER=1" in text and "DROPBOX_REFRESH_TOKEN=REFRESH-SECRET" in text and "OLD" not in text
    assert any(f.name.startswith("api.env.bak-") for f in tmp_path.iterdir())
