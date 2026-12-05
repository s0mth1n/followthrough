import json
import os
import signal

from .jobs import REGISTRY, fold
from .world import TransientError

MODES = ("naive", "checkpoint", "full")


def maybe_crash(point, key):
    """Test hook: FT_CRASH='after_send:po,...' SIGKILLs this process at that point for a matching key."""
    for spec in filter(None, os.environ.get("FT_CRASH", "").split(",")):
        where, _, needle = spec.partition(":")
        if where == point and needle in key:
            os.kill(os.getpid(), signal.SIGKILL)


class Engine:
    """mode full: outbox + reconcile (the product). checkpoint: durable log, unsafe effects.
    naive: in-memory log, unsafe effects. Same decision logic in all three."""

    def __init__(self, store, world, mode="full"):
        assert mode in MODES
        self.store, self.world, self.mode = store, world, mode

    def tick(self, day):
        for job in self.store.jobs():
            self.step(job, day)

    def step(self, job, day):
        for m in self.world.poll(day, job["id"]):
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
            maybe_crash("after_intent", key)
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
        maybe_crash("after_send", key)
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
        return dict(job_id=job["id"], type=job["type"], day=day, synthetic_data=True, **s)
