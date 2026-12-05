"""MCP server (stdio, JSON-RPC 2.0) so a procurement agent such as Amber can hand off long jobs and poll them.
State lives in FT_STATE (default ./state). The world behind it is the synthetic simulator."""
import json
import math
import os
import re
import sys
from pathlib import Path

from .jobs import REGISTRY
from .runner import open_engine
from .world import VENDORS

REQUIRED = {
    "rfq_followthrough": ["material", "qty_tonnes", "needed_in_days", "vendors"],
    "delivery_followthrough": ["vendor", "po_ref", "needed_by_day"],
}
DEFAULTS = {"quote_deadline_days": 7}
OBJ = {"type": "object"}
TOOLS = {
    "submit_job": ("Start a long-running procurement job. Types: " + ", ".join(REQUIRED),
                   {"type": "object", "required": ["job_id", "type", "params"],
                    "properties": {"job_id": {"type": "string"}, "type": {"type": "string", "enum": list(REQUIRED)},
                                   "params": OBJ}}),
    "get_status": ("Structured status with answer, confidence, sources and human-handoff flag.",
                   {"type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string"}}}),
    "list_jobs": ("List jobs with state.", OBJ),
    "advance_days": ("Advance the simulated clock and let the engine act.",
                     {"type": "object", "required": ["days"], "properties": {"days": {"type": "integer", "minimum": 1, "maximum": 60}}}),
    "record_human_decision": ("Record the human approval answer for a job waiting on approval.",
                              {"type": "object", "required": ["job_id", "decision"],
                               "properties": {"job_id": {"type": "string"}, "decision": {"enum": ["approve", "reject"]}}}),
    "get_board": ("Every job in a project manager's words: needs action, at risk (with days late), unconfirmed (with days left), confirmed.", OBJ),
    "get_digest": ("What happened since a given day: replies and actions in order, and which jobs need a person now.",
                   {"type": "object", "required": ["since_day"], "properties": {"since_day": {"type": "integer", "minimum": 0}}}),
    "audit": ("Compare the engine's ledger with the target system's own records: orphaned effects, unconfirmed actions, duplicates.", OBJ),
    "get_report": ("Plain-text trail for a project manager: plan, every reply and every action in order.",
                   {"type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string"}}}),
    "get_event_log": ("Full ordered event log for a job, the source of every answer.",
                      {"type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string"}}}),
}


SAFE_TEXT = re.compile(r"[A-Za-z0-9 ,.()/-]{1,60}")


def number(params, name, lo, hi, whole=False):
    v = params.get(name)
    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and lo <= v <= hi
    if not ok or (whole and int(v) != v):
        raise ValueError(f"{name} must be a {'whole ' if whole else ''}number from {lo} to {hi}")


def check_params(typ, p):
    if typ == "rfq_followthrough":
        if not isinstance(p.get("material"), str) or not SAFE_TEXT.fullmatch(p["material"]):
            raise ValueError("material must be 1 to 60 letters, digits, spaces or , . ( ) / -")
        number(p, "qty_tonnes", 0.001, 100000)
        number(p, "needed_in_days", 1, 365, True)
        number(p, "quote_deadline_days", 1, 60, True)
        v = p.get("vendors")
        if not isinstance(v, list) or not v or len(set(v)) != len(v) or any(x not in VENDORS for x in v):
            raise ValueError(f"vendors must be a non-empty list of distinct known vendors from {sorted(VENDORS)}")
    else:
        if p.get("vendor") not in VENDORS:
            raise ValueError(f"vendor must be one of {sorted(VENDORS)}")
        if not isinstance(p.get("po_ref"), str) or not SAFE_TEXT.fullmatch(p["po_ref"]):
            raise ValueError("po_ref must be 1 to 60 letters, digits, spaces or , . ( ) / -")
        number(p, "needed_by_day", 0, 3650, True)


class App:
    def __init__(self, state):
        self.state = state
        self.eng = open_engine(state, "full")
        self.day_file = os.path.join(state, "day.txt")

    @property
    def day(self):
        return int(Path(self.day_file).read_text()) if os.path.exists(self.day_file) else 0

    def job(self, job_id):
        for j in self.eng.store.jobs():
            if j["id"] == job_id:
                return j
        raise ValueError(f"unknown job_id {job_id!r}")

    def advance(self, n):
        for _ in range(n):  # day.txt is the last day the engine processed
            Path(self.day_file).write_text(str(self.day + 1))
            self.eng.tick(self.day)

    def call(self, name, a):
        if not isinstance(a, dict):
            raise ValueError("arguments must be an object")
        if name == "submit_job":
            if not isinstance(a.get("params"), dict) or not isinstance(a.get("type"), str) or not isinstance(a.get("job_id"), str):
                raise ValueError("job_id, type and params (an object) are required")
            typ, params = a["type"], {**DEFAULTS, **a["params"]}
            if not re.fullmatch(r"[A-Za-z0-9_-]+", a["job_id"]):
                raise ValueError("job_id may only use letters, digits, - and _")
            if typ not in REQUIRED:
                raise ValueError(f"unknown job type {typ!r}")
            missing = [k for k in REQUIRED[typ] if k not in params]
            if missing:
                raise ValueError(f"missing params: {missing}")
            check_params(typ, params)
            if any(j["id"] == a["job_id"] for j in self.eng.store.jobs()):
                raise ValueError("job_id already exists")
            self.eng.store.create_job(a["job_id"], typ, params, self.day)
            self.eng.tick(self.day)
            return self.eng.status(self.job(a["job_id"]), self.day)
        if name == "get_status":
            return self.eng.status(self.job(a["job_id"]), self.day)
        if name == "list_jobs":
            return {"day": self.day, "jobs": [{k: v for k, v in self.eng.status(j, self.day).items()
                                               if k in ("job_id", "type", "state", "confidence")} for j in self.eng.store.jobs()]}
        if name == "advance_days":
            n = a.get("days")
            if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 60:
                raise ValueError("days must be a whole number from 1 to 60")
            self.advance(n)
            return {"day": self.day}
        if name == "record_human_decision":
            j = self.job(a["job_id"])
            state = self.eng.status(j, self.day)["state"]
            if state != "awaiting_approval":
                raise ValueError(f"job is {state}, not waiting for approval; nothing recorded")
            body = "APPROVED" if a["decision"] == "approve" else "REJECTED"
            self.eng.world.inject("decision", j["id"], self.day, "human", body)
            self.eng.tick(self.day)
            return self.eng.status(j, self.day)
        if name == "get_board":
            return {"day": self.day, "board": self.eng.board(self.day)}
        if name == "get_digest":
            sd = a.get("since_day")
            if isinstance(sd, bool) or not isinstance(sd, int) or sd < 0:
                raise ValueError("since_day must be a whole number, 0 or more")
            return self.eng.digest(sd, self.day)
        if name == "audit":
            return self.eng.audit()
        if name == "get_report":
            return {"report": self.eng.report(self.job(a["job_id"]), self.day)}
        if name == "get_event_log":
            return {"events": self.eng.store.events(self.job(a["job_id"])["id"])}
        raise ValueError(f"unknown tool {name!r}")


def handle(app, msg):
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request: expected an object"}}
    mid, method = msg.get("id"), msg.get("method")
    if mid is None:
        return None
    if method == "initialize":
        res = {"protocolVersion": (msg.get("params") if isinstance(msg.get("params"), dict) else {}).get("protocolVersion", "2025-03-26"),
               "capabilities": {"tools": {}}, "serverInfo": {"name": "followthrough", "version": "0.1.0"}}
    elif method == "tools/list":
        res = {"tools": [{"name": n, "description": d, "inputSchema": s} for n, (d, s) in TOOLS.items()]}
    elif method == "tools/call":
        p = msg.get("params")
        if not isinstance(p, dict):
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "params must be an object"}}
        try:
            out = app.call(p["name"], p.get("arguments", {}))
            res = {"content": [{"type": "text", "text": json.dumps(out)}], "structuredContent": out}
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            res = {"content": [{"type": "text", "text": f"error: {e}"}], "isError": True}
    elif method == "ping":
        res = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"no method {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": res}


def main():
    state = os.environ.get("FT_STATE", "state")
    app = App(state)
    for line in sys.stdin:
        if line.strip():
            try:
                reply = handle(app, json.loads(line))
            except json.JSONDecodeError:
                reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
            if reply:
                sys.stdout.write(json.dumps(reply) + "\n")
                sys.stdout.flush()


if __name__ == "__main__":
    main()
