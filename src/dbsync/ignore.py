"""Ignore rules. `.env` files are ALWAYS synced (Dropbox is the owner's backup)."""
from fnmatch import fnmatch

DEFAULT_IGNORE = [".git/", "env_*/", ".venv/", "venv/", "node_modules/",
                  "__pycache__/", "*.pyc", ".dbsync/"]

NEVER_IGNORE_FILES = (".env",)


class IgnoreRules:
    def __init__(self, patterns=None):
        pats = list(DEFAULT_IGNORE) + [p for p in (patterns or []) if p not in DEFAULT_IGNORE]
        # A pattern with a "/" inside it (e.g. "tools/cache/") is a path anchored at the synced
        # root; one without (e.g. "build/", "*.pyc") matches a single name at any depth.
        # path patterns were matched one segment at a time and never hit.
        self.path_pats = [p.strip("/") for p in pats if "/" in p.strip("/")]
        rest = [p for p in pats if "/" not in p.strip("/")]
        self.dir_pats = [p.rstrip("/") for p in rest if p.endswith("/")]
        self.file_pats = [p for p in rest if not p.endswith("/")]

    def dir_ignored(self, name):
        return any(fnmatch(name, p) for p in self.dir_pats)

    def path_ignored(self, rel):
        """True if rel (POSIX, relative) is, or is inside, an anchored path pattern."""
        return any(rel == p or rel.startswith(p + "/") or fnmatch(rel, p) for p in self.path_pats)

    def is_ignored(self, rel_path):
        """rel_path: POSIX path relative to the synced root, e.g. 'a/b/c.txt'."""
        parts = [p for p in rel_path.strip("/").split("/") if p]
        if not parts:
            return False
        if parts[-1] not in NEVER_IGNORE_FILES and self.path_ignored("/".join(parts)):
            return True
        if any(self.dir_ignored(d) for d in parts[:-1]):
            return True
        name = parts[-1]
        if name == ".git":          # .git file (worktrees/submodules) or dir
            return True
        if name in NEVER_IGNORE_FILES:
            return False
        return any(fnmatch(name, p) for p in self.file_pats)

    def is_ignored_dir(self, rel_dir):
        parts = [p for p in rel_dir.strip("/").split("/") if p]
        return self.path_ignored("/".join(parts)) or any(self.dir_ignored(d) for d in parts)

    def as_gitignore(self):
        return "\n".join(["/" + p + "/" for p in self.path_pats] + [p + "/" for p in self.dir_pats]
                         + self.file_pats) + "\n"
