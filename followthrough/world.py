"""Simulated outside world: vendors, an email/PO gateway and a human approver. All data is synthetic."""
import json
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS sent(seq INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT, kind TEXT, to_id TEXT,
  purpose TEXT, body TEXT, day INTEGER);
CREATE TABLE IF NOT EXISTS orders(seq INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT, vendor TEXT, amount REAL, day INTEGER);
CREATE TABLE IF NOT EXISTS inbox(msg_id TEXT PRIMARY KEY, job_id TEXT, due_day INTEGER, sender TEXT, body TEXT);
CREATE TABLE IF NOT EXISTS faults(match TEXT, mode TEXT, remaining INTEGER);
"""

VENDORS = {  # synthetic vendors; reply scripts keyed by the purpose of our message
    "A": "Vendor A TMT Mills (synthetic)",
    "B": "Vendor B Rebar Works (synthetic)",
    "C": "Vendor C Steel Traders (synthetic)",
    "D": "Vendor D Cement Co (synthetic)",
}
QUOTES = {"A": (58500, 9000, 6), "B": (57200, 14000, 7), "C": (55900, 12000, 16)}
SCRIPTS = {  # purpose -> [(delay_days, kind, extra)]
    "A": {"rfq": [(2, "quote")]},
    "B": {"chase1": [(1, "ack"), (3, "quote")]},
    "C": {"rfq": [(1, "quote")]},
    "D": {"confirm_request": [(2, "eta")]},
    "human": {"approval": []},  # on leave: never answers
    "backup_approver": {"approval": [(1, "approve")]},
}
DEFAULT_FAULTS = [("confirm", "timeout_after_delivery", 1), ("award", "fail_before", 1)]


class TransientError(Exception):
    pass


def render(vendor, kind):
    if kind == "quote":
        rate, freight, lead = QUOTES[vendor]
        return f"Rate Rs {rate:,} per tonne, freight Rs {freight:,} total, delivery in {lead} days, valid 7 days."
    return {"ack": "Received your request, will revert shortly.",
            "eta": "Dispatch scheduled for day 13.",
            "approve": "APPROVED"}[kind]


class World:
    def __init__(self, path, auto_approve=False):
        self.auto_approve = auto_approve
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        if not self.db.execute("SELECT 1 FROM faults").fetchone():
            self.db.executemany("INSERT INTO faults VALUES(?,?,?)", DEFAULT_FAULTS)

    def lookup(self, key):
        row = self.db.execute("SELECT seq FROM sent WHERE key=? UNION SELECT seq FROM orders WHERE key=?",
                              (key, key)).fetchone()
        return {"delivered": True} if row else None

    def _fault(self, key):
        for match, mode, left in self.db.execute("SELECT match, mode, remaining FROM faults").fetchall():
            if match in key and left > 0:
                self.db.execute("UPDATE faults SET remaining=remaining-1 WHERE match=? AND mode=?", (match, mode))
                return mode

    def perform(self, key, kind, payload, day):
        mode = self._fault(key)
        if mode == "fail_before":
            raise TransientError("gateway unavailable")
        if kind == "place_po":
            self.db.execute("INSERT INTO orders(key, vendor, amount, day) VALUES(?,?,?,?)",
                            (key, payload["to"], payload["amount"], day))
        else:
            self.db.execute("INSERT INTO sent(key, kind, to_id, purpose, body, day) VALUES(?,?,?,?,?,?)",
                            (key, kind, payload["to"], payload["purpose"], payload.get("body", ""), day))
            self._react(key.split(":")[0], payload["to"], payload["purpose"], day)
        if mode == "timeout_after_delivery":
            raise TransientError("timed out waiting for gateway ack")
        return {"delivered": True}

    def _react(self, job_id, to_id, purpose, day):
        if to_id in ("human", "backup_approver") and not self.auto_approve:
            return
        for delay, kind in SCRIPTS.get(to_id, {}).get(purpose, []):
            self.inject(f"{to_id}:{purpose}:{kind}", job_id, day + delay, to_id, render(to_id, kind))

    def poll(self, day, job_id):
        rows = self.db.execute(
            "SELECT msg_id, due_day, sender, body FROM inbox WHERE job_id=? AND due_day<=? ORDER BY due_day, msg_id",
            (job_id, day)).fetchall()
        return [dict(msg_id=r[0], day=r[1], sender=r[2], body=r[3]) for r in rows]

    def inject(self, msg_id, job_id, day, sender, body):
        self.db.execute("INSERT OR IGNORE INTO inbox VALUES(?,?,?,?,?)", (f"{job_id}:{msg_id}", job_id, day, sender, body))

    def report(self):
        sent = self.db.execute("SELECT key, count(*) FROM sent GROUP BY key").fetchall()
        orders = self.db.execute("SELECT key, count(*) FROM orders GROUP BY key").fetchall()
        return {"emails": sum(c for _, c in sent), "duplicate_emails": sum(c - 1 for _, c in sent if c > 1),
                "pos": sum(c for _, c in orders), "duplicate_pos": sum(c - 1 for _, c in orders if c > 1),
                "duplicated_keys": sorted(k for k, c in sent + orders if c > 1)}
