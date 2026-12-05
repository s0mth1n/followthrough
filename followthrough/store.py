import hashlib
import json
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, type TEXT, params TEXT, created_day INTEGER);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, day INTEGER, kind TEXT, data TEXT, uniq TEXT UNIQUE, hash TEXT);
CREATE TABLE IF NOT EXISTS outbox(
  key TEXT PRIMARY KEY, job_id TEXT, action TEXT, status TEXT, attempts INTEGER DEFAULT 0, last_error TEXT);
"""


class Store:
    """Append-only event log plus an outbox of intended side effects, in one SQLite file."""

    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)

    def create_job(self, job_id, type_, params, day):
        self.db.execute("INSERT OR IGNORE INTO jobs VALUES(?,?,?,?)", (job_id, type_, json.dumps(params), day))

    def jobs(self):
        rows = self.db.execute("SELECT id, type, params, created_day FROM jobs ORDER BY rowid").fetchall()
        return [dict(id=r[0], type=r[1], params=json.loads(r[2]), created_day=r[3]) for r in rows]

    def _insert_event(self, job_id, day, kind, data_json, uniq):
        """Each row's hash covers the previous row's hash, so an edit or a deletion breaks the chain after it."""
        prev = self.db.execute("SELECT hash FROM events ORDER BY id DESC LIMIT 1").fetchone()
        digest = hashlib.sha256(json.dumps([prev[0] if prev else "", job_id, day, kind, data_json]).encode()).hexdigest()
        return self.db.execute(
            "INSERT OR IGNORE INTO events(job_id, day, kind, data, uniq, hash) VALUES(?,?,?,?,?,?)",
            (job_id, day, kind, data_json, uniq, digest))

    def verify_chain(self):
        """Id of the first event whose hash does not match its content and predecessor, or None."""
        prev = ""
        for eid, job_id, day, kind, data, h in self.db.execute(
                "SELECT id, job_id, day, kind, data, hash FROM events ORDER BY id").fetchall():
            if h != hashlib.sha256(json.dumps([prev, job_id, day, kind, data]).encode()).hexdigest():
                return eid
            prev = h
        return None

    def add_event(self, job_id, day, kind, data, uniq=None):
        cur = self._insert_event(job_id, day, kind, json.dumps(data), uniq)
        return cur.lastrowid if cur.rowcount else None

    def events(self, job_id):
        rows = self.db.execute(
            "SELECT id, day, kind, data FROM events WHERE job_id=? ORDER BY id", (job_id,)).fetchall()
        return [dict(id=r[0], day=r[1], kind=r[2], data=json.loads(r[3])) for r in rows]

    def outbox_row(self, key):
        return self.db.execute("SELECT status, attempts FROM outbox WHERE key=?", (key,)).fetchone()

    def outbox_intend(self, job_id, action):
        self.db.execute("INSERT OR IGNORE INTO outbox(key, job_id, action, status) VALUES(?,?,?,'pending')",
                        (action["key"], job_id, json.dumps(action)))

    def outbox_failed(self, key, err):
        self.db.execute("UPDATE outbox SET attempts=attempts+1, last_error=? WHERE key=?", (err, key))

    def pending(self, job_id):
        rows = self.db.execute("SELECT action FROM outbox WHERE job_id=? AND status='pending' ORDER BY rowid",
                               (job_id,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def complete(self, job_id, action, result, day):
        """Mark the effect done and log it in one transaction, so the log never disagrees with the outbox."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute("UPDATE outbox SET status='done' WHERE key=?", (action["key"],))
            self._insert_event(job_id, day, "action_done", json.dumps({"action": action, "result": result}),
                               "act:" + action["key"])
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
