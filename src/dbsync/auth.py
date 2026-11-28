"""`dbsync auth`: get a Dropbox refresh token and save it in the secrets file, without printing it.

the same steps as scripts/dropbox_reauth.py,
as a command, so someone who installed dbsync with pip can set up their own Dropbox app.
Run it in your own terminal: the code you paste is read hidden, and no token is ever printed.
"""
import getpass
import os
import re
import shutil
import stat
import time
import urllib.parse
import webbrowser

from dotenv import dotenv_values

AUTH_URL = "https://www.dropbox.com/oauth2/authorize?"
TOKEN_URL = "https://api.dropboxapi.com/oauth2/token"


def _set(text, name, value):
    line = f"{name}={value}"
    if re.search(rf"^\s*{name}\s*=.*$", text, flags=re.M):
        return re.sub(rf"^\s*{name}\s*=.*$", lambda m: line, text, count=1, flags=re.M)
    return (text.rstrip("\n") + "\n" if text.strip() else "") + line + "\n"


def run(secrets_file, ask=input, ask_hidden=getpass.getpass, out=print, post=None, open_url=webbrowser.open):
    path = os.path.expanduser(secrets_file)
    old = dotenv_values(path) if os.path.isfile(path) else {}
    key = old.get("DROPBOX_APP_KEY") or ask("Dropbox app key (App Console > your app > Settings): ").strip()
    secret = old.get("DROPBOX_APP_SECRET") or ask_hidden("Dropbox app secret (input hidden): ").strip()
    if not key or not secret:
        raise SystemExit("an app key and an app secret are needed")
    url = AUTH_URL + urllib.parse.urlencode(
        {"client_id": key, "response_type": "code", "token_access_type": "offline"})
    out("\n1) A Dropbox page opens. Sign in if asked and click 'Allow'.")
    out("   If it does not open, copy this address into your browser:\n   " + url)
    open_url(url)
    code = ask_hidden("\n2) Paste the code Dropbox shows you (input hidden), then Enter: ").strip()
    if post is None:
        import requests
        post = requests.post
    r = post(TOKEN_URL, data={"code": code, "grant_type": "authorization_code"},
             auth=(key, secret), timeout=30)
    if not r.ok:
        raise SystemExit(f"token exchange failed ({r.status_code}): {r.text[:200]}")
    j = r.json()
    refresh = j.get("refresh_token")
    if not refresh:
        raise SystemExit("Dropbox returned no refresh token")
    text = ""
    if os.path.isfile(path):
        bak = f"{path}.bak-{time.strftime('%Y%m%d-%H%M%S')}"
        shutil.copy2(path, bak)
        os.chmod(bak, stat.S_IRUSR | stat.S_IWUSR)
        out(f"   old file kept as {bak}")
        with open(path) as fh:
            text = fh.read()
    else:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    for name, value in (("DROPBOX_APP_KEY", key), ("DROPBOX_APP_SECRET", secret),
                        ("DROPBOX_REFRESH_TOKEN", refresh)):
        text = _set(text, name, value)
    with open(path, "w") as fh:
        fh.write(text)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    scopes = sorted((j.get("scope") or "").split())
    out(f"\n3) Saved to {path} (mode 600). Scopes: {', '.join(scopes) if scopes else '(none listed)'}")
    need = {"files.metadata.read", "files.content.read", "files.content.write"}
    if scopes and not need <= set(scopes):
        out("   Missing: " + ", ".join(sorted(need - set(scopes))) +
            ". Enable them under Permissions in the App Console, then run `dbsync auth` again.")
    return 0
