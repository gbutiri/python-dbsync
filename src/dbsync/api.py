"""Dropbox API layer. Every remote path is checked against the configured roots.

Deletes (files/delete_v2) always carry parent_rev, so Dropbox refuses them if the file
changed since our last known rev. Moves (files/move_v2) verify the source rev first.
"""
import logging
import os
import posixpath
import time

log = logging.getLogger("dbsync")

CHUNK = 8 * 1024 * 1024
SIMPLE_UPLOAD_MAX = 140 * 1024 * 1024


class OutsideRootError(Exception):
    pass


class CursorReset(Exception):
    """Saved cursor is no longer valid; do a full listing."""


class RevConflict(Exception):
    """Upload refused by Dropbox: remote changed since our last known rev (or exists)."""


class NotFound(Exception):
    """Remote path does not exist (e.g. already deleted)."""


def is_network_error(e):
    """True for connection problems (-> 'offline'), not for API errors."""
    try:
        import requests
        if isinstance(e, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
            return True
    except ImportError:
        pass
    return isinstance(e, (ConnectionError, TimeoutError)) or (
        isinstance(e, OSError) and getattr(e, "errno", None) in (101, 110, 111, 113, -2, -3))


def normalize_remote(path: str) -> str:
    if not path or not path.startswith("/"):
        raise OutsideRootError(f"remote path must be absolute: {path!r}")
    if "\\" in path or "\x00" in path:
        raise OutsideRootError(f"bad remote path: {path!r}")
    parts = path.split("/")
    if any(p in ("..", ".") for p in parts):
        raise OutsideRootError(f"relative segments not allowed: {path!r}")
    norm = posixpath.normpath(path)
    return norm.lower()   # Dropbox paths are case-insensitive


def validate_root(root: str) -> str:
    n = normalize_remote(root)
    if n == "/" or len([p for p in n.split("/") if p]) < 2:
        raise OutsideRootError(f"refusing too-broad sync root: {root!r}")
    return n


def assert_within_configured_roots(path: str, roots) -> str:
    """Raise OutsideRootError unless `path` is a configured root or below one."""
    n = normalize_remote(path)
    for r in roots:
        rn = validate_root(r)
        if n == rn or n.startswith(rn + "/"):
            return path
    raise OutsideRootError(f"REFUSED: {path!r} is outside configured roots")


def _entry(md):
    import dropbox
    if isinstance(md, dropbox.files.FileMetadata):
        tag = "file"
    elif isinstance(md, dropbox.files.FolderMetadata):
        tag = "folder"
    else:
        tag = "deleted"
    return {"tag": tag, "path": md.path_display, "path_lower": md.path_lower,
            "rev": getattr(md, "rev", None), "content_hash": getattr(md, "content_hash", None),
            "size": getattr(md, "size", None)}


class DropboxAPI:
    def __init__(self, roots, secrets_file):
        import dropbox
        from dotenv import dotenv_values
        self.roots = [validate_root(r) for r in roots]
        cfg = dotenv_values(os.path.expanduser(secrets_file))
        missing = [k for k in ("DROPBOX_APP_KEY", "DROPBOX_APP_SECRET", "DROPBOX_REFRESH_TOKEN")
                   if not cfg.get(k)]
        if missing:
            raise RuntimeError(f"missing credentials in {secrets_file}: {', '.join(missing)}")
        self._dbx = dropbox.Dropbox(app_key=cfg["DROPBOX_APP_KEY"],
                                    app_secret=cfg["DROPBOX_APP_SECRET"],
                                    oauth2_refresh_token=cfg["DROPBOX_REFRESH_TOKEN"],
                                    timeout=600)
        self._dropbox = dropbox

    def _check(self, path):
        return assert_within_configured_roots(path, self.roots)

    def longpoll_client(self):
        """Separate client for the longpoll thread (HTTP sessions are not shared across threads)."""
        c = object.__new__(DropboxAPI)
        c.roots, c._dropbox = self.roots, self._dropbox
        c._dbx = self._dbx.clone(session=self._dropbox.create_session())
        return c

    def _retry(self, fn, *a, **kw):
        exc = self._dropbox.exceptions
        for attempt in range(5):
            try:
                return fn(*a, **kw)
            except exc.RateLimitError as e:
                wait = (e.backoff or 5) + attempt
                log.warning("rate limited; sleeping %ss", wait)
                time.sleep(wait)
            except exc.InternalServerError:
                time.sleep(2 ** attempt)
        return fn(*a, **kw)

    def _filter(self, entries):
        out = []
        for md in entries:
            e = _entry(md)
            self._check(e["path_lower"])   # server should never return outside, but verify
            out.append(e)
        return out

    def list_folder(self, root):
        self._check(root)
        r = self._retry(self._dbx.files_list_folder, root, recursive=True)
        entries = self._filter(r.entries)
        while r.has_more:
            r = self._retry(self._dbx.files_list_folder_continue, r.cursor)
            entries += self._filter(r.entries)
        return entries, r.cursor

    def list_continue(self, cursor):
        entries = []
        ApiError = self._dropbox.exceptions.ApiError
        while True:
            try:
                r = self._retry(self._dbx.files_list_folder_continue, cursor)
            except ApiError as e:
                if hasattr(e.error, "is_reset") and e.error.is_reset():
                    raise CursorReset() from None
                raise
            entries += self._filter(r.entries)
            cursor = r.cursor
            if not r.has_more:
                return entries, cursor

    def get_latest_cursor(self, root):
        self._check(root)
        return self._retry(self._dbx.files_list_folder_get_latest_cursor, root, recursive=True).cursor

    def longpoll(self, cursor, timeout):
        """Returns (changes: bool, backoff: int|None). Cursor came from a checked root."""
        r = self._dbx.files_list_folder_longpoll(cursor, timeout=timeout)
        return r.changes, r.backoff

    def download(self, path, dest):
        self._check(path)
        md = self._retry(self._dbx.files_download_to_file, dest, path)
        return _entry(md)

    def upload(self, path, local_file, rev=None):
        """rev given -> mode update(rev); rev None -> mode add, autorename False."""
        self._check(path)
        WriteMode = self._dropbox.files.WriteMode
        mode = WriteMode.update(rev) if rev else WriteMode.add
        ApiError = self._dropbox.exceptions.ApiError
        size = os.path.getsize(local_file)
        try:
            with open(local_file, "rb") as f:
                if size <= SIMPLE_UPLOAD_MAX:
                    md = self._dbx.files_upload(f.read(), path, mode=mode, autorename=False,
                                                strict_conflict=True)
                else:
                    start = self._dbx.files_upload_session_start(f.read(CHUNK))
                    cur = self._dropbox.files.UploadSessionCursor(start.session_id, f.tell())
                    commit = self._dropbox.files.CommitInfo(path=path, mode=mode, autorename=False,
                                                            strict_conflict=True)
                    while True:
                        chunk = f.read(CHUNK)
                        if size - cur.offset <= CHUNK:
                            md = self._dbx.files_upload_session_finish(chunk, cur, commit)
                            break
                        self._dbx.files_upload_session_append_v2(chunk, cur)
                        cur.offset = f.tell()
        except ApiError as e:
            err = e.error
            werr = None
            if hasattr(err, "is_path") and err.is_path():
                p = err.get_path()
                werr = p.reason if hasattr(p, "reason") else p
            if werr is not None and hasattr(werr, "is_conflict") and werr.is_conflict():
                raise RevConflict(path) from None
            raise
        return _entry(md)

    def get_metadata(self, path):
        """-> entry dict, or None if the path does not exist."""
        self._check(path)
        ApiError = self._dropbox.exceptions.ApiError
        try:
            md = self._retry(self._dbx.files_get_metadata, path)
        except ApiError as e:
            err = e.error
            if hasattr(err, "is_path") and err.is_path() and err.get_path().is_not_found():
                return None
            raise
        return _entry(md)

    def delete(self, path, parent_rev):
        """Delete one FILE only if its current rev == parent_rev. Raises RevConflict / NotFound."""
        self._check(path)
        if not parent_rev:
            raise ValueError(f"refusing delete without parent_rev: {path}")
        ApiError = self._dropbox.exceptions.ApiError
        try:
            r = self._retry(self._dbx.files_delete_v2, path, parent_rev=parent_rev)
        except ApiError as e:
            cur = self.get_metadata(path)
            if cur is None:
                raise NotFound(path) from None
            if cur["tag"] != "file" or cur["rev"] != parent_rev:
                raise RevConflict(path) from None
            log.warning("delete failed for %s: %s", path, type(e.error).__name__)
            raise
        log.info("DELETED remote %s parent_rev=%s", path, parent_rev)
        return _entry(r.metadata)

    def move(self, src, dst, expect_rev):
        """Move one FILE src->dst after checking src's rev == expect_rev. Raises RevConflict."""
        self._check(src)
        self._check(dst)
        cur = self.get_metadata(src)
        if cur is None or cur["tag"] != "file" or cur["rev"] != expect_rev:
            raise RevConflict(src)
        ApiError = self._dropbox.exceptions.ApiError
        try:
            r = self._retry(self._dbx.files_move_v2, src, dst, autorename=False,
                            allow_ownership_transfer=False)
        except ApiError as e:
            log.warning("move %s -> %s refused: %s", src, dst, type(e.error).__name__)
            raise RevConflict(src) from None
        log.info("MOVED remote %s (rev=%s) -> %s", src, expect_rev, dst)
        return _entry(r.metadata)
