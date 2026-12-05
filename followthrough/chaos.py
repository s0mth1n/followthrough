"""Kill the process at every action boundary, one run per point, and compare each end state with a clean run."""
import sys
import tempfile
from pathlib import Path

from .demo import run_mode
from .runner import open_engine

POINTS = {"full": ("after_intent", "after_send"), "checkpoint": ("after_send",), "naive": ("after_send",)}


def fingerprint(root, mode):
    eng = open_engine(str(Path(root, mode)), mode, auto_approve=True)
    rep = eng.world.report()
    jobs = [eng.status(j, 14) for j in eng.store.jobs()] if mode != "naive" else []
    return rep, [(j["state"], j["answer"], j["confidence"]) for j in jobs], (eng.audit() if mode != "naive" else None)


def main():
    with tempfile.TemporaryDirectory() as clean:
        run_mode("full", clean, crashes=[], quiet=True)
        base_rep, base_jobs, _ = fingerprint(clean, "full")
        keys = sorted(a["key"] for j in run_mode("full", clean, crashes=[], quiet=True)["jobs"] for a in j["actions"])
    print(f"{len(keys)} actions in a clean run. One SIGKILL per run, at every action boundary.")
    print(f"{'mode':<11}{'no-kill dups':>13}{'kill points':>12}{'more dups than no-kill':>24}{'end state differs':>19}{'audit unclean':>15}")
    for mode, points in POINTS.items():
        with tempfile.TemporaryDirectory() as d:
            r = run_mode(mode, d, crashes=[], quiet=True)
            floor = r["duplicate_emails"] + r["duplicate_pos"]
        n = dup = diff = bad = 0
        for point in points:
            for key in keys:
                with tempfile.TemporaryDirectory() as d:
                    run_mode(mode, d, crashes=[f"{point}:={key}"], quiet=True)
                    rep, jobs, aud = fingerprint(d, mode)
                n += 1
                bad += bool(aud) and not aud["clean"]
                dup += rep["duplicate_emails"] + rep["duplicate_pos"] > floor
                diff += mode != "naive" and (rep["emails"] - rep["duplicate_emails"], rep["pos"] - rep["duplicate_pos"], jobs) != \
                    (base_rep["emails"], base_rep["pos"], base_jobs)
        print(f"{mode:<11}{floor:>13}{n:>12}{dup:>24}{diff:>19}{('n/a' if mode == 'naive' else bad):>15}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
