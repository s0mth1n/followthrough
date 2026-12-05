"""Talk to the MCP server over stdio the way a client would, and print each call with a short result."""
import json
import os
import subprocess
import sys
import tempfile

PARAMS = dict(material="TMT Fe500D", qty_tonnes=20, needed_in_days=12, approval_limit=1_000_000,
              vendors=["A", "B", "C"], quote_deadline_days=7)
proc = subprocess.Popen([sys.executable, "-m", "followthrough.mcp_server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                        text=True, env=dict(os.environ, FT_STATE=tempfile.mkdtemp()))
n = 0


def rpc(method, params=None, show=lambda r: r):
    global n
    n += 1
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params or {}}) + "\n")
    proc.stdin.flush()
    res = json.loads(proc.stdout.readline())["result"]
    print(f"> {method} {json.dumps(params)[:90] if params else ''}\n< {show(res)}\n")
    return res


def call(name, args, show):
    return rpc("tools/call", {"name": name, "arguments": args}, lambda r: show(r["structuredContent"]))["structuredContent"]


brief = lambda s: f"{s['state']} | {s['answer']} | confidence {s['confidence']} | handoff {s['handoff']['needed']}"
rpc("initialize", show=lambda r: r["serverInfo"])
rpc("tools/list", show=lambda r: [t["name"] for t in r["tools"]])
call("submit_job", {"job_id": "rfq-steel", "type": "rfq_followthrough", "params": PARAMS}, brief)
call("advance_days", {"days": 7}, lambda s: s)
st = call("get_status", {"job_id": "rfq-steel"}, brief)
print("  sources:", [f"event {x['event_id']}: {x['excerpt'][:48]}" for x in st["sources"]], "\n")
call("record_human_decision", {"job_id": "rfq-steel", "decision": "approve"}, brief)
proc.stdin.close()
