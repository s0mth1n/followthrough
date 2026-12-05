"""Run the same scenario three ways with real SIGKILLs and print what each one did to the outside world."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .runner import open_engine

CRASHES = ["after_send:rfq-steel:rfq:C", "after_send:chase:B:1", "after_send:po", "after_intent:award:B"]
LAST_DAY = 14


def run_mode(mode, root, crashes=CRASHES, quiet=False):
    state = os.path.join(root, mode)
    shutil.rmtree(state, ignore_errors=True)
    os.makedirs(state)
    queue, day, kills = list(crashes), 0, []
    while True:
        env = dict(os.environ, FT_CRASH=queue[0] if queue else "")
        r = subprocess.run([sys.executable, "-m", "followthrough.runner", "--state", state, "--mode", mode,
                            "--from-day", str(day), "--to-day", str(LAST_DAY)], env=env)
        if r.returncode == 0:
            break
        assert r.returncode == -9, f"unexpected exit {r.returncode}"
        day = int(Path(state, "day.txt").read_text())
        kills.append((queue.pop(0), day))
        if not quiet:
            print(f"[{mode}] SIGKILL at {kills[-1][0]} on day {day}, restarting", flush=True)
    eng = open_engine(state, mode, auto_approve=True)
    out = eng.world.report()
    out.update(mode=mode, kills=len(kills), kill_log=kills)
    if mode != "naive":
        out["jobs"] = [eng.status(j, LAST_DAY) for j in eng.store.jobs()]
    return out


def main():
    root = sys.argv[1] if len(sys.argv) > 1 else "/tmp/ft-demo"
    results = [run_mode(m, root) for m in ("naive", "checkpoint", "full")]
    print(f"{'mode':<11}{'kills':>6}{'emails':>8}{'dup emails':>12}{'POs':>5}{'dup POs':>9}")
    for r in results:
        print(f"{r['mode']:<11}{r['kills']:>6}{r['emails']:>8}{r['duplicate_emails']:>12}{r['pos']:>5}{r['duplicate_pos']:>9}")
    for r in results:
        if r["duplicated_keys"]:
            print(f"{r['mode']} sent twice:", ", ".join(r["duplicated_keys"]))
    Path(root, "results.json").write_text(json.dumps(results, indent=1))
    full = results[-1]
    eng = open_engine(os.path.join(root, "full"), "full", auto_approve=True)
    print()
    print(eng.report(eng.store.jobs()[0], LAST_DAY))
    print()
    for j in full["jobs"]:
        print(f"[{j['job_id']}] {j['state']}: {j['answer']} (confidence {j['confidence']}, {len(j['sources'])} sources)")


if __name__ == "__main__":
    main()
