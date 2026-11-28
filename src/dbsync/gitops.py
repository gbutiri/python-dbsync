"""Git helpers. `main` = working branch (local folder), `dropbox` = mirror of remote,
kept in a separate worktree so the user's working tree is only changed by merges."""
import os
import subprocess

# core.autocrlf=false: git must store and check out bytes exactly as they are. Git for
# Windows ships core.autocrlf=true system-wide, which rewrote \n to \r\n on checkout and made
# every synced file look locally changed.
IDENT = ["-c", "user.name=dbsync", "-c", "user.email=dbsync@localhost", "-c", "core.autocrlf=false"]


class GitError(Exception):
    pass


def git(repo, *args, check=True, input=None):
    r = subprocess.run(["git", "--literal-pathspecs", "-C", str(repo), *IDENT, *args], capture_output=True, text=True,
                       input=input)
    if check and r.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {r.stderr.strip() or r.stdout.strip()}")
    return r


def git_bytes(repo, *args):
    """Like git(), but stdout as raw bytes: no newline translation, no decoding (file contents)."""
    r = subprocess.run(["git", "--literal-pathspecs", "-C", str(repo), *IDENT, *args], capture_output=True)
    return r


def is_repo(path):
    return os.path.isdir(os.path.join(path, ".git"))


def branch_exists(repo, name):
    return git(repo, "rev-parse", "-q", "--verify", f"refs/heads/{name}", check=False).returncode == 0


def setup_repo(repo, worktree, exclude_text, main="main", mirror="dropbox"):
    """Idempotent: repo with `main` + `mirror` branches and a worktree for `mirror`."""
    os.makedirs(repo, exist_ok=True)
    if not is_repo(repo):
        git(repo, "init", "-q", "-b", main)
    # In the repo's own config too, so a person resolving a conflict with plain git gets
    # byte-exact files as well (Git for Windows defaults autocrlf=true).
    git(repo, "config", "core.autocrlf", "false")
    # git keeps a full compressed copy of a file for every commit until it packs them; a chat file that grows all
    # day would pile up. A low gc.auto makes the automatic `git gc --auto` after commits pack (delta) them soon.
    git(repo, "config", "gc.auto", "100")
    if not git(repo, "rev-parse", "-q", "--verify", "HEAD", check=False).returncode == 0:
        git(repo, "commit", "-q", "--allow-empty", "-m", "dbsync: initial empty commit")
    if not branch_exists(repo, main):
        raise GitError(f"repo {repo} has no '{main}' branch")
    if not branch_exists(repo, mirror):
        git(repo, "branch", mirror, main)
    # Our ignore rules for convenience (git status); dbsync stages files explicitly with -f,
    # so .env is tracked even though the global gitignore excludes it.
    info = os.path.join(repo, ".git", "info")
    os.makedirs(info, exist_ok=True)
    with open(os.path.join(info, "exclude"), "w") as f:
        f.write("# managed by dbsync\n" + exclude_text + "!.env\n")
    git(repo, "worktree", "prune")
    if not os.path.isdir(worktree):
        git(repo, "worktree", "add", "-q", worktree, mirror)


def current_branch(repo):
    return git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()


def merge_in_progress(repo):
    return git(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode == 0


def unmerged_files(repo):
    out = git(repo, "diff", "--name-only", "--diff-filter=U").stdout
    return [l for l in out.splitlines() if l]


def stage_and_commit(path, files, message):
    """Stage exactly `files` (forced, so .env is included) plus tracked changes/deletions.
    Returns True if a commit was made."""
    if files:
        git(path, "add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul",
            input="\0".join(files))
    git(path, "add", "-u")
    if git(path, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return False
    git(path, "commit", "-q", "--no-verify", "-m", message)
    return True


def matches_any(rel, patterns):
    """True if repo-relative path `rel` matches one of the glob `patterns`
    ("logs/**" = everything under logs/, "*.csv" = csv files at any depth)."""
    from fnmatch import fnmatchcase
    for p in patterns or ():
        if p.endswith("/**") and (rel == p[:-3] or rel.startswith(p[:-2])):
            return True
        if fnmatchcase(rel, p) or ("/" not in p and fnmatchcase(rel.rsplit("/", 1)[-1], p)):
            return True
    return False


def _resolve_ours(repo, rel):
    """Resolve one conflicted file, keeping our side for conflicting hunks (as -X ours
    would) and the other side's non-conflicting hunks."""
    stages = {}
    for line in git(repo, "ls-files", "-u", "-z", "--", rel).stdout.split("\0"):
        if line:
            meta, _ = line.split("\t", 1)
            stages[int(meta.split()[2])] = meta.split()[1]
    if 2 not in stages:                              # we deleted it: stay deleted
        git(repo, "rm", "-q", "--cached", "--", rel)
        p = os.path.join(repo, rel)
        if os.path.exists(p):
            os.remove(p)
        return
    if 1 in stages and 3 in stages:
        # Bytes end to end (was text mode: on Windows it wrote \r\n, and text=True dropped \r
        # from CRLF files everywhere and failed on non-UTF-8 content).
        blobs = []
        for n in (2, 1, 3):
            r = git_bytes(repo, "cat-file", "blob", stages[n])
            if r.returncode != 0:
                raise GitError(f"git cat-file {stages[n]} failed: {r.stderr.decode(errors='replace').strip()}")
            blobs.append(r.stdout)
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            paths = []
            for name, data in zip(("ours", "base", "theirs"), blobs):
                fp = os.path.join(td, name)
                with open(fp, "wb") as f:
                    f.write(data)
                paths.append(fp)
            merged = git_bytes(repo, "merge-file", "-p", "--ours", *paths).stdout
        with open(os.path.join(repo, rel), "wb") as f:
            f.write(merged)
    else:                                            # added on both sides, etc.: take ours
        git(repo, "checkout", "--ours", "--", rel)
    git(repo, "add", "-f", "--", rel)


def merge(repo, branch, local_wins=None):
    """Merge `branch` into the checked-out branch with a normal merge.
    Returns (ok, conflicted_files). Conflicted files matching a `local_wins` glob
    (e.g. ["logs/**"]) are resolved with the checked-out side winning conflicting hunks;
    any other conflict stops the merge (left in progress) as usual."""
    r = git(repo, "merge", "--no-edit", "-m", f"dbsync: merge {branch}", branch, check=False)
    if r.returncode == 0:
        return True, []
    conflicts = unmerged_files(repo)
    if not conflicts:
        raise GitError(f"merge failed: {r.stderr.strip() or r.stdout.strip()}")
    if local_wins:
        for rel in conflicts:
            if matches_any(rel, local_wins):
                _resolve_ours(repo, rel)
        conflicts = unmerged_files(repo)
        if not conflicts:
            git(repo, "commit", "-q", "--no-verify", "--no-edit")
            return True, []
    return False, conflicts


def is_ancestor(repo, a, b):
    return git(repo, "merge-base", "--is-ancestor", a, b, check=False).returncode == 0


def head(repo, ref="HEAD"):
    return git(repo, "rev-parse", ref).stdout.strip()
