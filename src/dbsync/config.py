"""Config loading (<plat.CONFIG_DIR>/config.toml).

default paths come from
plat.CONFIG_DIR / plat.DATA_DIR; the hardcoded ALLOWED_ROOTS list is gone: the allowed roots are
the remote paths of the configured [[folder]] entries, each an explicit absolute Dropbox path
(never "/" or empty; validate_root also refuses a single top-level folder).

no
built-in folder anywhere; `init` with no config refuses and writes nothing; the example config
(EXAMPLE_CONFIG = config/example.toml) has a CHANGE-ME [[folder]] that load() refuses.
"""
import os
import tomllib
from dataclasses import dataclass, field

from . import plat
from .api import OutsideRootError, validate_root

CONFIG_PATH = os.path.join(plat.CONFIG_DIR, "config.toml")
DATA_DIR = plat.DATA_DIR
LOG_PATH = os.path.join(DATA_DIR, "dbsync.log")

STATUS_PATH = os.path.join(DATA_DIR, "status.json")

PLACEHOLDER = "CHANGE-ME"   # in the example [[folder]]; a config that still has it is refused

EXAMPLE_CONFIG = """# dbsync config (exactly one folder for now): copy to the config path, then replace every
# CHANGE-ME in [[folder]] with your own folder. dbsync refuses to run until you do.
[settings]
secrets_file = "~/.config/secrets/api.env"   # .env with DROPBOX_APP_KEY, DROPBOX_APP_SECRET, DROPBOX_REFRESH_TOKEN
longpoll_timeout = 240      # seconds (30-480)
fallback_poll = 30          # seconds, used when longpoll fails / retry delay when offline
extra_ignore = []           # extra patterns; ".env" files are never ignored
propagate_local_deletes = true   # local delete/rename -> rev-checked remote delete/move
max_deletes = 20            # more local deletions than this in one sync -> refused (error)
auto_push = true            # daemon uploads local changes automatically
local_scan = 10             # seconds between local change scans in the daemon
settle_seconds = 30         # file modified < this many s ago is "hot" (still being written)
hot_upload_interval = 600   # hot files upload at most once per this many s (e.g. logs)
ntfy_alerts = false         # phone push on conflict/error, rate-limited (needs ntfy_script)
ntfy_script = ""            # e.g. "~/bin/notify.sh"
local_wins = ["logs/**"]    # after a push, conflicts in these paths keep the local side
push_only = false           # true: one way, local -> Dropbox; Dropbox-side edits/deletes never reach the local folder

[[folder]]
id = "CHANGE-ME"                     # short name: state file, lock and log use it
remote = "/CHANGE-ME/your-folder"    # explicit Dropbox path, at least two levels deep; must exist
local = "~/CHANGE-ME/your-folder"    # outside the official Dropbox client's folder
protect = []                         # e.g. ["CLAUDE.md", "NOTES.md"]: a Dropbox-only change to these is kept aside, not applied
"""

FOLDER_HELP = EXAMPLE_CONFIG[EXAMPLE_CONFIG.index("\n[[folder]]") + 1:]

@dataclass
class Folder:
    id: str
    remote: str
    local: str
    # files a change made only in Dropbox may not
    # replace or remove (an agent's start-up files). Globs, relative to the folder. Empty = off.
    protect: list = field(default_factory=list)
    state_path: str = ""
    worktree: str = ""
    lock_path: str = ""

    def __post_init__(self):
        self.local = os.path.expanduser(self.local)
        raw = (self.remote or "").strip()
        if not raw.startswith("/") or raw.strip("/") == "":
            raise ValueError(f"folder {self.id!r}: remote must be an explicit absolute Dropbox path "
                             f"(not empty, not '/'): {self.remote!r}")
        self.remote = "/" + raw.strip("/")
        try:
            validate_root(self.remote)
        except OutsideRootError as e:
            raise ValueError(f"folder {self.id!r}: {e}") from None
        self.state_path = os.path.join(DATA_DIR, f"{self.id}.db")
        self.worktree = os.path.join(DATA_DIR, f"{self.id}.dropbox-worktree")
        self.lock_path = os.path.join(DATA_DIR, f"{self.id}.lock")


@dataclass
class Config:
    folders: list
    secrets_file: str = "~/.config/secrets/api.env"
    longpoll_timeout: int = 240
    fallback_poll: int = 30
    extra_ignore: list = field(default_factory=list)
    propagate_local_deletes: bool = True
    max_deletes: int = 20
    auto_push: bool = True
    local_scan: int = 10
    settle_seconds: int = 30
    hot_upload_interval: int = 600
    ntfy_alerts: bool = True
    ntfy_script: str = ""
    local_wins: list = field(default_factory=lambda: ["logs/**"])
    # push_only: local -> Dropbox only.
    push_only: bool = False

    @property
    def roots(self):
        return [f.remote for f in self.folders]


def load(path=CONFIG_PATH, strict=True):
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    s = raw.get("settings", {})
    for d in raw.get("folder", []):
        if any(PLACEHOLDER in str(d.get(k, "")) for k in ("id", "remote", "local")):
            raise ValueError(f"config {path} still has the example [[folder]] ({PLACEHOLDER}): "
                             f"set its id, remote and local first")
    folders = [Folder(id=d["id"], remote=d.get("remote", ""), local=d["local"],
                      protect=list(d.get("protect", [])))
               for d in raw.get("folder", [])]
    if not folders:
        raise ValueError("config has no [[folder]] entries")
    if strict:
        if len(folders) != 1:
            raise ValueError("this build supports exactly one folder")
    timeout = max(30, min(480, int(s.get("longpoll_timeout", 240))))
    return Config(folders=folders, secrets_file=s.get("secrets_file", "~/.config/secrets/api.env"),
                  longpoll_timeout=timeout, fallback_poll=int(s.get("fallback_poll", 30)),
                  extra_ignore=list(s.get("extra_ignore", [])),
                  propagate_local_deletes=bool(s.get("propagate_local_deletes", True)),
                  max_deletes=max(0, int(s.get("max_deletes", 20))),
                  auto_push=bool(s.get("auto_push", True)),
                  local_scan=max(2, int(s.get("local_scan", 10))),
                  settle_seconds=max(0, int(s.get("settle_seconds", 30))),
                  hot_upload_interval=max(0, int(s.get("hot_upload_interval", 600))),
                  ntfy_alerts=bool(s.get("ntfy_alerts", True)),
                  ntfy_script=str(s.get("ntfy_script", "")),
                  local_wins=list(s.get("local_wins", ["logs/**"])),
                  push_only=bool(s.get("push_only", False)))
