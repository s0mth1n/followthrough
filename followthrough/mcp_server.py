"""MCP server (stdio, JSON-RPC 2.0) so a procurement agent such as Amber can hand off long jobs and poll them.
State lives in FT_STATE (default ./state). The world behind it is the synthetic simulator."""
import json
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
    "get_report": ("Plain-text trail for a project manager: plan, every reply and every action in order.",
                   {"type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string"}}}),
    "get_event_log": ("Full ordered event log for a job, the source of every answer.",
                      {"type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string"}}}),
}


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
        for _ in range(n):
            self.eng.tick(self.day)
            Path(self.day_file).write_text(str(self.day + 1))

    def call(self, name, a):
        if name == "submit_job":
            typ, params = a["type"], {**DEFAULTS, **a["params"]}
            if not re.fullmatch(r"[A-Za-z0-9_-]+", a["job_id"]):
                raise ValueError("job_id may only use letters, digits, - and _")
            if typ not in REQUIRED:
                raise ValueError(f"unknown job type {typ!r}")
            missing = [k for k in REQUIRED[typ] if k not in params]
            if missing:
                raise ValueError(f"missing params: {missing}")
            bad = [v for v in params.get("vendors", [params.get("vendor")]) if v not in VENDORS]
            if bad:
                raise ValueError(f"unknown vendors {bad}; known: {sorted(VENDORS)}")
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
            self.advance(a["days"])
            return {"day": self.day}
        if name == "record_human_decision":
            j = self.job(a["job_id"])
            body = "APPROVED" if a["decision"] == "approve" else "REJECTED"
            self.eng.world.inject("decision", j["id"], self.day, "human", body)
            self.eng.tick(self.day)
            return self.eng.status(j, self.day)
        if name == "get_report":
            return {"report": self.eng.report(self.job(a["job_id"]), self.day)}
        if name == "get_event_log":
            return {"events": self.eng.store.events(self.job(a["job_id"])["id"])}
        raise ValueError(f"unknown tool {name!r}")


def handle(app, msg):
    mid, method = msg.get("id"), msg.get("method")
    if mid is None:
        return None
    if method == "initialize":
        res = {"protocolVersion": msg.get("params", {}).get("protocolVersion", "2025-03-26"),
               "capabilities": {"tools": {}}, "serverInfo": {"name": "followthrough", "version": "0.1.0"}}
    elif method == "tools/list":
        res = {"tools": [{"name": n, "description": d, "inputSchema": s} for n, (d, s) in TOOLS.items()]}
    elif method == "tools/call":
        p = msg.get("params", {})
        try:
            out = app.call(p["name"], p.get("arguments", {}))
            res = {"content": [{"type": "text", "text": json.dumps(out)}], "structuredContent": out}
        except (ValueError, KeyError) as e:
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
