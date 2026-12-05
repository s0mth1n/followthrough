"""Run the demo scenario day by day. One process = one segment; the driver restarts it after a kill."""
import argparse
import os
from pathlib import Path

from .crashtest import maybe_crash
from .engine import Engine
from .store import Store
from .world import World

SCENARIO = [
    (0, "rfq-steel", "rfq_followthrough", dict(
        material="TMT Fe500D", qty_tonnes=20, needed_in_days=12,
        vendors=["A", "B", "C"], quote_deadline_days=7)),
    (3, "delivery-cement", "delivery_followthrough", dict(vendor="D", po_ref="PO-2041", needed_by_day=10)),
]


def open_engine(state_dir, mode, auto_approve=False):
    os.makedirs(state_dir, exist_ok=True)
    store = Store(":memory:" if mode == "naive" else os.path.join(state_dir, "store.db"))
    return Engine(store, World(os.path.join(state_dir, "world.db"), auto_approve=auto_approve), mode,
                  hook=maybe_crash if os.environ.get("FT_CRASH") else None)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", required=True)
    ap.add_argument("--mode", default="full")
    ap.add_argument("--from-day", type=int, default=0)
    ap.add_argument("--to-day", type=int, default=14)
    a = ap.parse_args(argv)
    eng = open_engine(a.state, a.mode, auto_approve=True)
    for day in range(a.from_day, a.to_day + 1):
        Path(a.state, "day.txt").write_text(str(day))
        for d, jid, typ, params in SCENARIO:
            if d <= day:
                # a naive process that restarted has lost its memory, so it starts jobs again from today
                eng.store.create_job(jid, typ, params, max(d, a.from_day) if a.mode == "naive" else d)
        eng.tick(day)


if __name__ == "__main__":
    main()
