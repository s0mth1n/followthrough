import json

from .jobs import REGISTRY, fold
from .world import TransientError

MODES = ("naive", "checkpoint", "full")


class Engine:
    """mode full: outbox + reconcile (the product). checkpoint: durable log, unsafe effects.
    naive: in-memory log, unsafe effects. Same decision logic in all three."""

    def __init__(self, store, world, mode="full", extractor=None, hook=None):
        assert mode in MODES
        self.store, self.world, self.mode, self.extractor, self.hook = store, world, mode, extractor, hook

    def tick(self, day):
        for job in self.store.jobs():
            self.step(job, day)

    def step(self, job, day):
        seen = {x["data"].get("msg_id") for x in self.store.events(job["id"]) if x["kind"] == "inbound"}
        for m in self.world.poll(day, job["id"]):
            if m["msg_id"] in seen:
                continue
            if self.extractor:  # the model's reading is logged as an event, so replays never call it again
                m = {**m, "parsed": self.extractor(m["body"])}
            self.store.add_event(job["id"], m["day"], "inbound", m, uniq=f"{job['id']}:{m['msg_id']}")
        if self.mode == "full":
            for action in self.store.pending(job["id"]):
                self.execute(job, action, day)
        st = fold(self.store.events(job["id"]), job)
        for action in REGISTRY[job["type"]].decide(st, day):
            self.execute(job, action, day)

    def execute(self, job, action, day):
        key = action["key"]
        if self.mode == "full":
            row = self.store.outbox_row(key)
            if row and row[0] == "done":
                return
            self.store.outbox_intend(job["id"], action)
            if self.hook:
                self.hook("after_intent", key)
        for _ in range(3 if self.mode == "full" else 2):
            try:
                # full: ask the gateway first, so a send that landed before a crash or timeout is never repeated
                result = (self.world.lookup(key) if self.mode == "full" else None) or \
                    self.world.perform(key, action["kind"], action["payload"], day)
                break
            except TransientError as e:
                if self.mode == "full":
                    self.store.outbox_failed(key, str(e))
        else:
            return
        if self.hook:
            self.hook("after_send", key)
        if self.mode == "full":
            self.store.complete(job["id"], action, result, day)
        else:
            self.store.add_event(job["id"], day, "action_done", {"action": action, "result": result}, uniq="act:" + key)

    def status(self, job, day):
        st = fold(self.store.events(job["id"]), job)
        s = REGISTRY[job["type"]].summary(st, day)
        events = {e["id"]: e for e in self.store.events(job["id"])}
        s["sources"] = [dict(event_id=i, day=events[i]["day"], kind=events[i]["kind"],
                             excerpt=(events[i]["data"].get("body") or json.dumps(events[i]["data"]))[:160])
                        for i in s["sources"] if i in events]
        s["actions"] = [dict(key=d["action"]["key"], kind=d["action"]["kind"], to=d["action"]["payload"]["to"],
                             day=d["day"], event_id=d["event"]) for d in st["done"].values()]
        s["plan"] = REGISTRY[job["type"]].plan(st)
        return dict(job_id=job["id"], type=job["type"], day=day, synthetic_data=True, **s)

    def report(self, job, day):
        """Plain-text trail a project manager can read top to bottom."""
        s = self.status(job, day)
        lines = [f"Job {s['job_id']} ({s['type']}), day {day}: {s['state']}", s["answer"],
                 f"Confidence: {s['confidence']}. Needs a person: {'yes, ' + str(s['handoff'].get('reason')) if s['handoff']['needed'] else 'no'}.",
                 "", "Plan:"] + [f"  [{p['status']}] {p['step']}" for p in s["plan"]] + ["", "Trail:"]
        for e in self.store.events(job["id"]):
            if e["kind"] == "inbound":
                lines.append(f"  day {e['day']:>2}  reply from {e['data']['sender']}: {e['data']['body'][:70]}")
            elif e["kind"] == "action_done":
                a = e["data"]["action"]
                lines.append(f"  day {e['day']:>2}  {a['kind']} to {a['payload']['to']} ({a['key']})")
        return "\n".join(lines)

    def audit(self):
        """Compare the engine's ledger with what the target system holds. The target is the oracle:
        a ledger that says done is not proof that the effect exists, and an effect with no ledger row is an orphan."""
        ledger = [e["data"]["action"]["key"] for j in self.store.jobs()
                  for e in self.store.events(j["id"]) if e["kind"] == "action_done"]
        w = self.world.db
        target = [r[0] for r in w.execute("SELECT key FROM sent UNION ALL SELECT key FROM orders")]
        ledger_set, target_set = set(ledger), set(target)
        dups = sorted({k for k in target if target.count(k) > 1})
        orphaned, unconfirmed = sorted(target_set - ledger_set), sorted(ledger_set - target_set)
        in_flight = sorted(k for (k,) in self.store.db.execute("SELECT key FROM outbox WHERE status != 'done'")) \
            if self.mode == "full" else []
        broken = self.store.verify_chain()
        return dict(clean=not (orphaned or unconfirmed or dups) and broken is None, log_broken_at=broken, ledger_actions=len(ledger_set),
                    target_effects=len(target_set), orphaned=orphaned, unconfirmed=unconfirmed,
                    duplicated=dups, in_flight=in_flight)

    def board(self, day):
        """One line per job in a project manager's words: what is confirmed, at risk, or needs a person."""
        rows = []
        for job in self.store.jobs():
            s, p = self.status(job, day), job["params"]
            row = dict(job_id=job["id"], type=job["type"], state=s["state"], confidence=s["confidence"],
                       sources=[x["event_id"] for x in s["sources"]])
            if job["type"] == "delivery_followthrough":
                st = fold(self.store.events(job["id"]), job)
                got = REGISTRY[job["type"]].eta(st)
                left = p["needed_by_day"] - day
                if got and got[0] > p["needed_by_day"]:
                    late = got[0] - p["needed_by_day"]
                    row.update(bucket="at_risk", days_late=late, headline=
                               f"{p['po_ref']} dispatches day {got[0]}, {late} days after the site needs it (day {p['needed_by_day']})")
                elif got:
                    row.update(bucket="confirmed", headline=f"{p['po_ref']} dispatches day {got[0]}, in time")
                elif s["state"] == "handed_off":
                    row.update(bucket="needs_action", days_left=left, headline=
                               f"{p['po_ref']}: vendor silent after two chases, {left} days left to the need date")
                else:
                    row.update(bucket="unconfirmed", days_left=left, headline=
                               f"{p['po_ref']}: no dispatch date yet, {left} days left to the need date")
            else:
                bucket = {"awaiting_approval": "needs_action", "handed_off": "needs_action",
                          "ordered": "confirmed"}.get(s["state"], "unconfirmed")
                row.update(bucket=bucket, headline=s["answer"])
            rows.append(row)
        order = {"needs_action": 0, "at_risk": 1, "unconfirmed": 2, "confirmed": 3}
        rows.sort(key=lambda r: order[r["bucket"]])
        return rows

    def digest(self, since_day, day):
        """What happened since a given day, in order, plus who needs a person now."""
        items = []
        for job in self.store.jobs():
            for e in self.store.events(job["id"]):
                if e["day"] <= since_day:
                    continue
                if e["kind"] == "inbound":
                    items.append(dict(day=e["day"], job_id=job["id"], what="reply", event_id=e["id"],
                                      text=f"{e['data']['sender']}: {e['data']['body'][:80]}"))
                elif e["kind"] == "action_done":
                    a = e["data"]["action"]
                    items.append(dict(day=e["day"], job_id=job["id"], what="action", event_id=e["id"],
                                      text=f"{a['kind']} to {a['payload']['to']} ({a['key']})"))
        items.sort(key=lambda i: (i["day"], i["event_id"]))
        return dict(since_day=since_day, day=day, items=items,
                    needs_action=[r["job_id"] for r in self.board(day) if r["bucket"] == "needs_action"])
