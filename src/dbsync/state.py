"""Per-folder SQLite state: cursor, path -> (rev, content_hash, size, mtime), last sync."""
import os
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS files (
    rel TEXT PRIMARY KEY,
    rel_lower TEXT NOT NULL,
    rev TEXT, content_hash TEXT, size INTEGER, mtime REAL
);
CREATE INDEX IF NOT EXISTS files_lower ON files(rel_lower);
"""


class State:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.commit()

    def get_meta(self, key, default=None):
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default

    def set_meta(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, value))
        self.db.commit()

    @property
    def cursor(self):
        return self.get_meta("cursor")

    def set_cursor(self, cursor):
        self.set_meta("cursor", cursor)

    def mark_synced(self):
        self.set_meta("last_sync", time.strftime("%Y-%m-%d %H:%M:%S"))

    def get(self, rel):
        r = self.db.execute("SELECT * FROM files WHERE rel=?", (rel,)).fetchone()
        if r is None:
            r = self.db.execute("SELECT * FROM files WHERE rel_lower=?", (rel.lower(),)).fetchone()
        return dict(r) if r else None

    def put(self, rel, rev, content_hash, size, mtime):
        self.db.execute("DELETE FROM files WHERE rel_lower=? AND rel<>?", (rel.lower(), rel))
        self.db.execute("INSERT OR REPLACE INTO files(rel, rel_lower, rev, content_hash, size, mtime) "
                        "VALUES(?,?,?,?,?,?)", (rel, rel.lower(), rev, content_hash, size, mtime))
        self.db.commit()

    def delete(self, rel):
        self.db.execute("DELETE FROM files WHERE rel=? OR rel_lower=?", (rel, rel.lower()))
        self.db.commit()

    def all(self):
        return {r["rel"]: dict(r) for r in self.db.execute("SELECT * FROM files")}

    def close(self):
        self.db.close()
