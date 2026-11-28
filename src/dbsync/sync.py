"""Pull / push / status / watch for one configured folder.

Deletes and renames (phase 2):
- local delete  -> remote files/delete_v2 with parent_rev = last-known rev (mismatch = conflict).
- remote delete -> removed on the `dropbox` branch, then merged into `main`; git deletes the
  local file only if it is unchanged since the last sync, otherwise a modify/delete conflict
  keeps the local file.
- local rename (delete A + new B, same content_hash)  -> files/move_v2 (A's rev checked first).
- remote rename (deleted A + new B, same content_hash, same batch) -> git mv on `dropbox`,
  merged into `main`.
"""
import logging
import os
import shutil
import signal
import time
from dataclasses import dataclass, field

from . import gitops
from .api import CursorReset, NotFound, RevConflict, assert_within_configured_roots
from .hashing import content_hash_file
from .ignore import IgnoreRules
from .plat import file_lock
from .state import State

log = logging.getLogger("dbsync")

MAIN, MIRROR = "main", "dropbox"


@dataclass
class Report:
    downloaded: list = field(default_factory=list)
    uploaded: list = field(default_factory=list)
    remote_deleted: list = field(default_factory=list)   # remote deletes applied locally
    delete_conflicts: list = field(default_factory=list) # remote deleted, local changed: kept
    moved_local: list = field(default_factory=list)      # remote renames applied locally (a, b)
    deleted_remote: list = field(default_factory=list)   # local deletes pushed to Dropbox
    moved_remote: list = field(default_factory=list)     # local renames pushed as moves (a, b)
    local_deleted: list = field(default_factory=list)    # local deletes NOT pushed (disabled/guard)
    conflicts: list = field(default_factory=list)        # git merge conflicts (files)
    rev_conflicts: list = field(default_factory=list)    # writes/deletes refused by Dropbox
    skipped: list = field(default_factory=list)
    pending: list = field(default_factory=list)          # dry-run / status
    messages: list = field(default_factory=list)
    kept_remote: list = field(default_factory=list)      # protected: Dropbox change kept aside (rel, copy)
    error: str = ""

    @property
    def has_conflict(self):
        return bool(self.conflicts or self.rev_conflicts or self.delete_conflicts)

    @property
    def changed_anything(self):
        return bool(self.downloaded or self.uploaded or self.remote_deleted or self.moved_local
                    or self.deleted_remote or self.moved_remote)


def walk_local(root, rules):
    """Return {rel: abspath} for syncable regular files under root."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root).replace(os.sep, "/")
        rel_dir = "" if rel_dir == "." else rel_dir
        dirnames[:] = [d for d in dirnames
                       if not rules.is_ignored_dir(f"{rel_dir}/{d}" if rel_dir else d)
                       and d != ".git" and not os.path.islink(os.path.join(dirpath, d))]
        for fn in filenames:
            rel = f"{rel_dir}/{fn}" if rel_dir else fn
            ap = os.path.join(dirpath, fn)
            if rules.is_ignored(rel) or os.path.islink(ap) or not os.path.isfile(ap):
                continue
            if fn.endswith(".dbsync-tmp"):
                continue
            out[rel] = ap
    return out


def _pair_renames(gone, new, hash_of_gone, hash_of_new):
    """Pair deleted paths with new paths of identical content_hash (prefer same basename).
    -> [(old, new)]"""
    pairs, used = [], set()
    for b in new:
        hb = hash_of_new(b)
        cands = [a for a in gone if a not in used and hash_of_gone(a) == hb]
        if not cands:
            continue
        same = [a for a in cands if a.rsplit("/", 1)[-1] == b.rsplit("/", 1)[-1]]
        a = (same or cands)[0]
        used.add(a)
        pairs.append((a, b))
    return pairs


class FolderSync:
    def __init__(self, folder, api, roots, extra_ignore=None, out=print,
                 propagate_local_deletes=True, max_deletes=20,
                 settle_seconds=0, hot_upload_interval=0, local_wins=("logs/**",), push_only=False):
        self.f = folder
        self.api = api
        self.roots = roots
        self.rules = IgnoreRules(extra_ignore)
        self.out = out
        self.state = State(folder.state_path)
        self.propagate_local_deletes = propagate_local_deletes
        self.max_deletes = max_deletes
        # Debounce for files that are still being written (e.g. a log appended every 2 s):
        # a file modified < settle_seconds ago is "hot"; a hot file is uploaded at most once
        # per hot_upload_interval (per process). Settled files upload right away.
        self.settle_seconds = settle_seconds
        self.hot_upload_interval = hot_upload_interval
        self._last_upload = {}
        # After a push, conflicts in files matching these globs keep the local side
        # (a log that grew while its snapshot uploaded). Everything else stops on conflict.
        self.local_wins = list(local_wins or ())
        # push_only: one way, local -> Dropbox (files only
        # this machine writes, e.g. live chat transcripts). Remote changes are still fetched into the
        # `dropbox` mirror branch (kept aside there) but never merged into `main`, so a Dropbox-side edit or
        # delete never replaces or removes a local file; the local file is then uploaded over it (the state
        # holds the remote rev, so the rev-checked upload succeeds), and a remotely deleted file is uploaded
        # again as new.
        self.push_only = push_only

    # ---------- helpers ----------
    def remote_path(self, rel):
        p = self.f.remote + "/" + rel
        assert_within_configured_roots(p, self.roots)
        return p

    def rel_of(self, remote_display):
        root = self.f.remote
        if remote_display.lower() == root.lower():
            return ""
        if not remote_display.lower().startswith(root.lower() + "/"):
            raise ValueError(f"entry outside root: {remote_display}")
        rel = remote_display[len(root) + 1:]
        if any(p in ("", ".", "..") for p in rel.split("/")):
            raise ValueError(f"bad entry path: {remote_display}")
        return rel

    def _safe_join(self, base, rel):
        p = os.path.realpath(os.path.join(base, *rel.split("/")))
        if not p.startswith(os.path.realpath(base) + os.sep):
            raise ValueError(f"path escapes folder: {rel}")
        return p

    def _wt_remove(self, rel):
        """Remove a file from the mirror worktree (+ now-empty parent dirs)."""
        p = self._safe_join(self.f.worktree, rel)
        if os.path.isfile(p):
            os.remove(p)
        d = os.path.dirname(p)
        root = os.path.realpath(self.f.worktree)
        while d.startswith(root + os.sep) and os.path.isdir(d) and not os.listdir(d):
            os.rmdir(d)
            d = os.path.dirname(d)

    def lock(self):
        return file_lock(self.f.lock_path,
                         on_wait=lambda: self.out("waiting for another dbsync run to finish..."))

    def setup(self):
        gitops.setup_repo(self.f.local, self.f.worktree, self.rules.as_gitignore(), MAIN, MIRROR)

    # ---------- remote change detection ----------
    def _fetch_changes(self, cursor):
        """-> (entries, new_cursor, full_listing)"""
        if cursor:
            try:
                entries, cur = self.api.list_continue(cursor)
                return entries, cur, False
            except CursorReset:
                log.warning("cursor reset; doing full listing")
        entries, cur = self.api.list_folder(self.f.remote)
        return entries, cur, True

    def _plan(self, entries, full_listing=False):
        """-> (downloads [(rel, e)], meta_only [(rel, e)], remote_deleted [rel], renames [(a, b, e)])

        A deleted entry for a folder covers everything below it. Order matters inside a batch:
        an entry only counts if no later entry for the same path (or an ancestor) supersedes it.
        With a full listing, tracked files missing from the listing are deleted remotely.
        """
        files_final = {}            # path_lower -> (idx, e)
        dels = []                   # (idx, path_lower)
        for i, e in enumerate(entries):
            if e["tag"] == "file":
                files_final[e["path_lower"]] = (i, e)
            elif e["tag"] == "deleted":
                dels.append((i, e["path_lower"]))

        def last_del(pl):
            return max((i for i, d in dels if pl == d or pl.startswith(d + "/")), default=-1)

        live = {}                   # rel -> e for files that exist remotely at the end of the batch
        for pl, (i, e) in files_final.items():
            if last_del(pl) > i:
                continue
            rel = self.rel_of(e["path"])
            if not rel or self.rules.is_ignored(rel) or self.rules.is_ignored_dir(rel):
                continue
            live[rel] = e

        tracked = self.state.all()
        live_lower = {r.lower() for r in live}
        deleted = []
        for rel in tracked:
            if rel.lower() in live_lower or self.rules.is_ignored(rel):
                continue
            if full_listing or last_del(self.remote_path(rel).lower()) >= 0:
                deleted.append(rel)

        downloads, meta_only = [], []
        for rel, e in live.items():
            st = self.state.get(rel)
            if st and st["content_hash"] == e["content_hash"]:
                if st["rev"] != e["rev"]:
                    meta_only.append((rel, e))
                continue
            wt = os.path.join(self.f.worktree, *rel.split("/"))
            if os.path.isfile(wt) and content_hash_file(wt) == e["content_hash"]:
                meta_only.append((rel, e))
                continue
            downloads.append((rel, e))

        new_rels = [rel for rel, _ in downloads if self.state.get(rel) is None]
        pairs = _pair_renames(deleted, new_rels, lambda a: tracked[a]["content_hash"],
                              lambda b: live[b]["content_hash"])
        renames = [(a, b, live[b]) for a, b in pairs]
        moved_to = {b for _, b in pairs}
        moved_from = {a for a, _ in pairs}
        downloads = [(r, e) for r, e in downloads if r not in moved_to]
        deleted = sorted(r for r in deleted if r not in moved_from)
        return downloads, meta_only, deleted, renames

    def advance_if_quiet(self):
        """Longpoll can report 'changes' that list_continue shows as an empty batch (activity
        elsewhere in the account). If the batch is empty, just advance the cursor and return
        True; otherwise leave state alone and return False (caller then does a real sync)."""
        with self.lock():
            cursor = self.state.cursor
            if not cursor:
                return False
            try:
                entries, new_cursor = self.api.list_continue(cursor)
            except CursorReset:
                return False
            if entries:
                return False
            self.state.set_cursor(new_cursor)
            return True

    # ---------- pull ----------
    def pull(self, dry_run=False):
        with self.lock():
            return self._pull(dry_run)

    def _local_unchanged(self, rel, st):
        p = os.path.join(self.f.local, *rel.split("/"))
        if not os.path.isfile(p):
            return True
        return content_hash_file(p) == st["content_hash"]

    def _pull(self, dry_run=False, rep=None):
        rep = rep or Report()
        entries, new_cursor, full = self._fetch_changes(self.state.cursor)
        downloads, meta_only, deleted, renames = self._plan(entries, full_listing=full)
        if dry_run:
            rep.pending += [f"download {rel}" for rel, _ in downloads]
            rep.pending += [f"delete locally {rel}" for rel in deleted]
            rep.pending += [f"rename locally {a} -> {b}" for a, b, _ in renames]
            return rep
        touched = []
        for rel, e in downloads:
            dest = self._safe_join(self.f.worktree, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            tmp = dest + ".dbsync-tmp"
            md = self.api.download(self.remote_path(rel), tmp)
            got = content_hash_file(tmp)
            if got != md["content_hash"]:
                os.remove(tmp)
                raise RuntimeError(f"hash mismatch downloading {rel}")
            os.replace(tmp, dest)
            log.info("downloaded %s rev=%s", rel, md["rev"])
            rep.downloaded.append((rel, md))
            touched.append(rel)
        for a, b, e in renames:
            src = self._safe_join(self.f.worktree, a)
            dst = self._safe_join(self.f.worktree, b)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.isfile(src) and content_hash_file(src) == e["content_hash"]:
                os.replace(src, dst)
            else:                                   # mirror out of step: fetch B instead
                tmp = dst + ".dbsync-tmp"
                self.api.download(self.remote_path(b), tmp)
                os.replace(tmp, dst)
            self._wt_remove(a)
            st = self.state.get(a)
            log.info("remote rename %s (rev=%s) -> %s rev=%s", a, st and st["rev"], b, e["rev"])
            rep.moved_local.append((a, b))
            touched.append(b)
        for rel in deleted:
            st = self.state.get(rel)
            if self._local_unchanged(rel, st):
                rep.remote_deleted.append(rel)
                log.info("remote delete %s (last rev=%s): deleting local copy", rel, st["rev"])
            else:
                rep.delete_conflicts.append(rel)
                log.warning("remote delete %s (last rev=%s) but local file changed: kept, conflict",
                            rel, st["rev"])
            self._wt_remove(rel)
        if touched or deleted:
            n = len(downloads) + len(renames) + len(deleted)
            gitops.stage_and_commit(self.f.worktree, touched,
                                    f"dbsync: pull {n} change(s) from Dropbox")
        for rel, md in rep.downloaded:
            if self._push_only_skip(rel):
                continue
            self.state.put(rel, md["rev"], md["content_hash"], md["size"], None)
        rep.downloaded = [r for r, _ in rep.downloaded]
        for a, b, e in renames:
            self.state.delete(a)
            if not self._push_only_skip(b):
                self.state.put(b, e["rev"], e["content_hash"], e["size"], None)
        for rel in deleted:
            self.state.delete(rel)
        for rel, e in meta_only:
            st = self.state.get(rel) or {}
            self.state.put(rel, e["rev"], e["content_hash"], e["size"], st.get("mtime"))
        self.state.set_cursor(new_cursor)
        self.state.mark_synced()
        hits = [rel for rel, _ in downloads] + list(deleted) + [a for a, _, _ in renames]
        self._merge_into_main(rep, protected=[r for r in hits if self._is_protected(r)])
        return rep

    def _push_only_skip(self, rel):
        # a file that came down only into the
        # mirror, with no copy in the local folder, must not go into state. Otherwise local_changes()
        # reads it as a local delete and the next push deletes it from Dropbox.
        return self.push_only and not os.path.isfile(os.path.join(self.f.local, *rel.split("/")))

    def _is_protected(self, rel):
        return bool(self.f.protect) and gitops.matches_any(rel, self.f.protect)

    def _merge_into_main(self, rep, prefer_local=False, protected=()):
        repo = self.f.local
        # a protected file keeps its local bytes;
        # what came from Dropbox is kept beside it as <name>.remote-<time> and reported, and the
        # next push puts the local file back up (state holds the remote rev, so the upload is allowed).
        saved = {}
        for rel in protected:
            p = os.path.join(repo, *rel.split("/"))
            if os.path.isfile(p):
                with open(p, "rb") as fh:
                    saved[rel] = fh.read()
        if self.push_only:   # push_only: never bring the mirror into the local folder
            return
        if gitops.merge_in_progress(repo):
            rep.conflicts += gitops.unmerged_files(repo) or ["(merge in progress)"]
            rep.messages.append("main has an unfinished merge; resolve it, then commit")
            return
        if gitops.current_branch(repo) != MAIN:
            rep.error = f"local repo is not on '{MAIN}'; not merging"
            return
        files = list(walk_local(repo, self.rules))
        if gitops.stage_and_commit(repo, files, "dbsync: auto-commit local changes"):
            rep.messages.append("auto-committed local changes on main")
        if gitops.is_ancestor(repo, MIRROR, MAIN):
            return
        wins = (list(self.local_wins) if prefer_local else []) + list(self.f.protect)
        ok, conflicts = gitops.merge(repo, MIRROR, local_wins=wins or None)
        if ok:
            log.info("merged %s into %s", MIRROR, MAIN)
            self._restore_protected(rep, saved)
        else:
            rep.conflicts += conflicts
            log.warning("merge conflict: %s", conflicts)

    def _restore_protected(self, rep, saved):
        repo = self.f.local
        stamp = time.strftime("%Y%m%d-%H%M%S")
        touched = []
        for rel, data in saved.items():
            p = os.path.join(repo, *rel.split("/"))
            remote = None
            if os.path.isfile(p):
                with open(p, "rb") as fh:
                    remote = fh.read()
            if remote == data:
                continue
            copy = None
            if remote is not None:
                copy = f"{rel}.remote-{stamp}"
                with open(os.path.join(repo, *copy.split("/")), "wb") as fh:
                    fh.write(remote)
                touched.append(copy)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as fh:
                fh.write(data)
            touched.append(rel)
            what = f"kept beside it as {copy}" if copy else "it was deleted in Dropbox"
            rep.kept_remote.append((rel, copy))
            rep.messages.append(f"protected {rel}: Dropbox change not applied ({what}); local copy goes back up")
            log.warning("protected %s: remote change not applied (%s)", rel, what)
        if touched:
            gitops.stage_and_commit(repo, touched, "dbsync: protected files kept local")

    def is_hot(self, ap, now=None):
        try:
            return (now or time.time()) - os.stat(ap).st_mtime < self.settle_seconds
        except OSError:
            return False

    def is_deferred(self, rel, ap, now=None):
        """Hot and uploaded less than hot_upload_interval ago -> wait."""
        now = now or time.time()
        return self.is_hot(ap, now) and \
            now - self._last_upload.get(rel, float("-inf")) < self.hot_upload_interval

    # ---------- local change detection ----------
    def local_changes(self):
        """-> (changed [(rel, abspath, hash, prev_state)], local_deleted [rel])"""
        local = walk_local(self.f.local, self.rules)
        changed = []
        for rel, ap in sorted(local.items()):
            st = self.state.get(rel)
            stt = os.stat(ap)
            if st and st["size"] == stt.st_size and st["mtime"] == stt.st_mtime:
                continue
            h = content_hash_file(ap)
            if st and st["content_hash"] == h:
                self.state.put(st["rel"], st["rev"], h, stt.st_size, stt.st_mtime)
                continue
            changed.append((rel, ap, h, st))
        local_lower = {r.lower() for r in local}
        deleted = [r for r in self.state.all() if r.lower() not in local_lower
                   and not self.rules.is_ignored(r)]
        return changed, sorted(deleted)

    # ---------- push ----------
    def push(self, dry_run=False, allow_mass_delete=False):
        with self.lock():
            return self._push(dry_run, allow_mass_delete)

    def _push(self, dry_run, allow_mass_delete=False):
        repo = self.f.local
        rep = Report()
        if not os.path.isdir(repo) or not gitops.is_repo(repo):
            rep.error = f"local folder {repo} is missing or not a git repo; refusing to push"
            return rep
        if gitops.merge_in_progress(repo):
            rep.conflicts = gitops.unmerged_files(repo) or ["(merge in progress)"]
            rep.error = "unfinished merge on main; resolve and commit before pushing"
            return rep
        self._pull(dry_run, rep)
        if rep.has_conflict or rep.error:
            rep.error = rep.error or "pull produced conflicts; nothing pushed"
            return rep
        if not dry_run and not self.push_only and not gitops.is_ancestor(repo, MIRROR, MAIN):
            rep.error = f"'{MIRROR}' is not merged into '{MAIN}'; merge it before pushing"
            return rep
        changed, deleted = self.local_changes()
        renames = []
        if self.propagate_local_deletes:
            new = {c[0]: c for c in changed if c[3] is None}
            tracked = self.state.all()
            pairs = _pair_renames(deleted, list(new), lambda a: tracked[a]["content_hash"],
                                  lambda b: new[b][2])
            renames = [(a, new[b]) for a, b in pairs]
            moved_to = {b for _, b in pairs}
            moved_from = {a for a, _ in pairs}
            changed = [c for c in changed if c[0] not in moved_to]
            deleted = [d for d in deleted if d not in moved_from]
            if len(deleted) > self.max_deletes and not allow_mass_delete:
                rep.error = (f"{len(deleted)} local deletions exceed max_deletes={self.max_deletes}; "
                             "not deleting remotely (run `dbsync push --allow-mass-delete`)")
                rep.local_deleted = deleted
                deleted = []
        else:
            rep.local_deleted = deleted
            deleted = []
        if dry_run:
            rep.pending += [f"upload {c[0]}" for c in changed]
            rep.pending += [f"move remote {a} -> {c[0]}" for a, c in renames]
            rep.pending += [f"delete remote {rel}" for rel in deleted]
            return rep

        deferred = [c for c in changed if self.is_deferred(c[0], c[1])]
        if deferred:
            rep.skipped += [c[0] for c in deferred]
            changed = [c for c in changed if c not in deferred]
            log.info("deferred %d hot file(s) (upload at most every %ss): %s", len(deferred),
                     self.hot_upload_interval, ", ".join(c[0] for c in deferred[:5]))
        pushed = []
        for a, (b, ap, h, _) in renames:
            st = self.state.get(a)
            try:
                md = self.api.move(self.remote_path(a), self.remote_path(b), expect_rev=st["rev"])
            except RevConflict:
                log.warning("rename %s -> %s: remote changed or move refused; "
                            "falling back to upload + rev-checked delete", a, b)
                changed.append((b, ap, h, None))
                deleted.append(a)
                continue
            wt_a = self._safe_join(self.f.worktree, a)
            wt_b = self._safe_join(self.f.worktree, b)
            os.makedirs(os.path.dirname(wt_b), exist_ok=True)
            if os.path.isfile(wt_a):
                os.replace(wt_a, wt_b)
            else:
                shutil.copy2(ap, wt_b)
            self._wt_remove(a)
            stt = os.stat(ap)
            mtime = stt.st_mtime if content_hash_file(ap) == md["content_hash"] else None
            self.state.delete(a)
            self.state.put(b, md["rev"], md["content_hash"], md["size"], mtime)
            log.info("moved remote %s (rev=%s) -> %s rev=%s", a, st["rev"], b, md["rev"])
            rep.moved_remote.append((a, b))
            pushed.append(b)

        for rel, ap, h, st in changed:
            dest = self._safe_join(self.f.worktree, rel)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            tmp = dest + ".dbsync-tmp"
            shutil.copy2(ap, tmp)               # snapshot = exactly what gets uploaded
            snap_hash = content_hash_file(tmp)
            rev = st["rev"] if st else None
            try:
                md = self.api.upload(self.remote_path(rel), tmp, rev=rev)
            except RevConflict:
                os.remove(tmp)
                rep.rev_conflicts.append(rel)
                log.warning("rev conflict on %s (remote changed); not overwritten", rel)
                continue
            except Exception:
                os.remove(tmp)
                raise
            if md["content_hash"] != snap_hash:
                log.warning("uploaded hash differs for %s", rel)
            os.replace(tmp, dest)
            stt = os.stat(ap)
            mtime = stt.st_mtime if content_hash_file(ap) == snap_hash else None
            self.state.put(rel, md["rev"], md["content_hash"], md["size"], mtime)
            log.info("uploaded %s rev=%s (mode=%s)", rel, md["rev"], "update" if rev else "add")
            rep.uploaded.append(rel)
            pushed.append(rel)
            self._last_upload[rel] = time.time()

        for rel in deleted:
            st = self.state.get(rel)
            if not st or not st.get("rev"):          # hard rule: only paths tracked in state
                log.warning("not deleting %s: not tracked in state", rel)
                continue
            try:
                self.api.delete(self.remote_path(rel), parent_rev=st["rev"])
                log.info("deleted remote %s rev=%s (recoverable in Dropbox)", rel, st["rev"])
            except NotFound:
                log.info("remote %s already gone (last rev=%s)", rel, st["rev"])
            except RevConflict:
                rep.rev_conflicts.append(rel)
                log.warning("delete of %s refused: remote rev != %s (changed elsewhere); kept",
                            rel, st["rev"])
                continue
            self._wt_remove(rel)
            self.state.delete(rel)
            rep.deleted_remote.append(rel)

        if pushed or rep.deleted_remote:
            n = len(pushed) + len(rep.deleted_remote)
            gitops.stage_and_commit(self.f.worktree, pushed, f"dbsync: push {n} change(s)")
            self.state.mark_synced()
            # `dropbox` now only adds our own uploads (remote changes were merged by the pull
            # above). A file that kept growing locally after its snapshot was taken must not
            # conflict with that older snapshot: keep main's (newer) side, but only for
            # paths in local_wins (default logs/**); other conflicts stop as usual.
            self._merge_into_main(rep, prefer_local=True)
        if rep.rev_conflicts:
            rep.messages.append("remote changed during push; pulling + merging. Re-run push after.")
            self._pull(False, rep)
        return rep

    # ---------- status ----------
    def status(self):
        rep = Report()
        changed, deleted = self.local_changes()
        rep.pending = [f"local change: {r}" for r, *_ in changed]
        rep.pending += [f"local delete: {r}" for r in deleted]
        if self.state.cursor:
            entries, _, full = self._fetch_changes(self.state.cursor)
            downloads, _, rdel, ren = self._plan(entries, full_listing=full)
            rep.pending += [f"remote change: {r}" for r, _ in downloads]
            rep.pending += [f"remote delete: {r}" for r in rdel]
            rep.pending += [f"remote rename: {a} -> {b}" for a, b, _ in ren]
        else:
            rep.messages.append("never synced (run dbsync init)")
        if gitops.is_repo(self.f.local) and gitops.merge_in_progress(self.f.local):
            rep.conflicts = gitops.unmerged_files(self.f.local) or ["(merge in progress)"]
        return rep

    # ---------- watch (phase 1 foreground loop; the daemon lives in daemon.py) ----------
    def watch(self, timeout, fallback, on_report):
        def _term(*_):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, _term)
        try:
            on_report(self.pull())
            while True:
                try:
                    changes, backoff = self.api.longpoll(self.state.cursor, timeout)
                    if changes:
                        log.info("longpoll: changes")
                        on_report(self.pull())
                    if backoff:
                        time.sleep(backoff)
                except KeyboardInterrupt:
                    raise
                except Exception as e:  # network drop etc.: fall back to polling
                    log.warning("longpoll failed (%s); fallback poll in %ss", type(e).__name__, fallback)
                    time.sleep(fallback)
                    try:
                        on_report(self.pull())
                    except KeyboardInterrupt:
                        raise
                    except Exception as e2:
                        log.warning("fallback pull failed: %s", type(e2).__name__)
        except KeyboardInterrupt:
            self.out("watch stopped")
