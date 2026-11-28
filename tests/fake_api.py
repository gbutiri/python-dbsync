"""In-memory fake of dbsync.api.DropboxAPI (same interface, same root enforcement)."""
import itertools
import shutil

from dbsync.api import CursorReset, NotFound, RevConflict, assert_within_configured_roots, validate_root
from dbsync.hashing import content_hash_bytes


class FakeAPI:
    def __init__(self, roots):
        self.roots = [validate_root(r) for r in roots]
        self.files = {}      # path_lower -> dict(path, data, rev)
        self.events = []     # list of entries (change log)
        self._rev = itertools.count(1)
        self.calls = []
        self.before_upload = None   # hook to simulate races

    def _check(self, p):
        return assert_within_configured_roots(p, self.roots)

    def _md(self, f):
        return {"tag": "file", "path": f["path"], "path_lower": f["path"].lower(), "rev": f["rev"],
                "content_hash": content_hash_bytes(f["data"]), "size": len(f["data"])}

    # simulate another device
    def remote_write(self, path, data):
        self._check(path)
        f = {"path": path, "data": data, "rev": f"r{next(self._rev):09x}"}
        self.files[path.lower()] = f
        self.events.append(self._md(f))
        return f["rev"]

    def remote_delete(self, path):
        """Delete a file, or a folder (one 'deleted' entry for the folder, like Dropbox)."""
        self._check(path)
        pl = path.lower()
        gone = [k for k in self.files if k == pl or k.startswith(pl + "/")]
        assert gone, path
        for k in gone:
            del self.files[k]
        self.events.append({"tag": "deleted", "path": path, "path_lower": pl, "rev": None,
                            "content_hash": None, "size": None})

    def remote_move(self, src, dst):
        self._check(src); self._check(dst)
        f = self.files.pop(src.lower())
        self.events.append({"tag": "deleted", "path": src, "path_lower": src.lower(), "rev": None,
                            "content_hash": None, "size": None})
        return self.remote_write(dst, f["data"])

    def get_metadata(self, path):
        self._check(path)
        f = self.files.get(path.lower())
        return self._md(f) if f else None

    def delete(self, path, parent_rev):
        self._check(path)
        self.calls.append(("delete", path, parent_rev))
        assert parent_rev
        f = self.files.get(path.lower())
        if f is None:
            raise NotFound(path)
        if f["rev"] != parent_rev:
            raise RevConflict(path)
        md = self._md(f)
        self.remote_delete(path)
        return md

    def move(self, src, dst, expect_rev):
        self._check(src); self._check(dst)
        self.calls.append(("move", src, dst, expect_rev))
        f = self.files.get(src.lower())
        if f is None or f["rev"] != expect_rev or dst.lower() in self.files:
            raise RevConflict(src)
        self.remote_move(src, dst)
        return self._md(self.files[dst.lower()])

    def list_folder(self, root):
        self._check(root)
        self.calls.append(("list_folder", root))
        return [self._md(f) for f in self.files.values()], str(len(self.events))

    def list_continue(self, cursor):
        self.calls.append(("list_continue", cursor))
        if cursor == "bad":
            raise CursorReset()
        return list(self.events[int(cursor):]), str(len(self.events))

    def get_latest_cursor(self, root):
        self._check(root)
        return str(len(self.events))

    def longpoll(self, cursor, timeout):
        return len(self.events) > int(cursor), None

    def download(self, path, dest):
        self._check(path)
        self.calls.append(("download", path))
        f = self.files[path.lower()]
        with open(dest, "wb") as fh:
            fh.write(f["data"])
        return self._md(f)

    def upload(self, path, local_file, rev=None):
        self._check(path)
        self.calls.append(("upload", path, rev))
        if self.before_upload:
            hook, self.before_upload = self.before_upload, None
            hook()
        with open(local_file, "rb") as fh:
            data = fh.read()
        cur = self.files.get(path.lower())
        if rev is None and cur is not None and cur["data"] != data:
            raise RevConflict(path)
        if rev is not None and (cur is None or cur["rev"] != rev):
            raise RevConflict(path)
        if cur and cur["data"] == data and rev is None:
            return self._md(cur)
        self.remote_write(path, data)
        return self._md(self.files[path.lower()])
