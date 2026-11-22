"""Deterministic tests for the blind progress view (no run, no processes, no network).

Covers what makes it safe to watch a run with: that no result reaches the screen (test counts,
failure text, the agent's spend), that it writes nothing into the run, that the agent reads as
running, finished or stopped, that the job total comes from the run's own header, and that a
queue with waiting jobs and no processor is called out.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time

from . import gate_queue as gq, progress


def _eq(name, got, want):
    assert got == want, f"{name}: got {got!r} want {want!r}"
    print(f"  ok  {name}")


def _job(run_dir: str, state: str, seq: int, chain: int, kind: str, k: int, **extra) -> None:
    d = os.path.join(run_dir, gq.QUEUE, state)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"{seq}.just-solve.chain{chain}.{kind}.cp{k:02d}.json"), "w") as fh:
        json.dump(extra, fh)


_RUN_LOG = """
===== run r1: --config config.yaml --repo /repo --run-id r1 — pid 1 — 2026-10-27 00:03:11 =====
run_id=r1 model=m condition=just-solve port=3000 run_dir=/w/runs/r1 (sandbox/x, tmp, <condition>-chainN) chains=1,2,3 checkpoints=1..20

--- run r1 | just-solve/chain1 | cp20 of 1000000000 [late] cp20_x | elapsed 1:00:00 | agent spend so far $98.76 ---
    agent  : model=m ok=True turns=12 cost=$0.53 time=0:03:47

===== run r1: --config config.yaml --repo /repo --run-id r1 --resume — pid 2 — 2026-11-10 13:38:23 =====
run_id=r1 model=m condition=just-solve port=3000 run_dir=/w/runs/r1 (sandbox/x, tmp, <condition>-chainN) chains=1,2,3 checkpoints=1..20 (resume)
--- run r1 | just-solve/chain2 | cp07 of 1000000000 [early] cp07_y | elapsed 0:30:00 | agent spend so far $54.32 ---
"""


def _make_run(root: str, finished: bool = False) -> str:
    run_dir = os.path.join(root, "runs", "r1")
    os.makedirs(run_dir)
    with open(os.path.join(run_dir, "run.log"), "w") as fh:
        fh.write(_RUN_LOG + ("\n=== all 3 chains finished (run_id=r1) — next:\n" if finished else ""))
    with open(os.path.join(run_dir, "test.log"), "w") as fh:
        fh.write("2026-11-16 10:03:49 chain1 cp20 full | 31 passed, 7 failed of 38 in 999s\n")
    for i in range(1, 6):
        _job(run_dir, "done", i, 1, "checkpoint", i,
             result={"kind": "checkpoint", "selected": 4, "failed": 3}, failure="Expected 7.77")
    _job(run_dir, "running", 6, 1, "full", 10)
    t = time.mktime((2026, 11, 16, 9, 10, 42, 0, 0, -1))   # moved into running/ at its start
    os.utime(os.path.join(run_dir, gq.QUEUE, "running"), (t, t))
    for i in range(7, 10):
        _job(run_dir, "pending", i, 1, "checkpoint", i + 4)
    _job(run_dir, "failed", 10, 1, "checkpoint", 15, error="Traceback: boom")
    return run_dir


def _snapshot(d: str) -> dict:
    out = {}
    for base, _, files in os.walk(d):
        for f in files:
            p = os.path.join(base, f)
            out[p] = os.path.getmtime(p)
    return out


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="progress-selftest-")
    try:
        run_dir = _make_run(tmp)
        agent = [f"python -m harness.run_experiment --config c.yaml --repo /r --run-id r1 --resume"]
        proc = [f"python -m harness.gate_queue --run-dir {run_dir} process"]
        before = _snapshot(run_dir)

        p = progress.run_progress(run_dir, agent + proc)
        _eq("agent position from the last start's last header", p["agent"], "chain2 cp07")
        _eq("processor seen by --run-dir", p["processor"], True)
        _eq("job in hand", p["job"], "chain1 full cp10")
        _eq("its start time", p["started"], "2026-11-16 09:10")
        _eq("counts", (p["done"], p["pending"], p["errored"]), (5, 3, 1))
        _eq("total from the header: 3 chains x (20 tests + finalise)", p["total"], 63)

        out = progress.render(p)
        for leaked in ("$", "98.76", "54.32", "passed", "7.77", "boom", "selected", "turns", "cost"):
            assert leaked not in out, f"result leaked into the view: {leaked!r}\n{out}"
        print("  ok  no result, failure text or spend in the view")
        _eq("an errored job is called a harness error", "ERRORED (harness" in out, True)
        _eq("nothing in the run written or touched", _snapshot(run_dir), before)

        _eq("no agent process, no finish line: stopped",
            progress.run_progress(run_dir, proc)["agent"], "stopped (resume with --resume)")
        _eq("another run's processes are not this run's",
            progress.run_progress(run_dir, [c.replace("r1", "r10") for c in agent + proc])["processor"],
            False)
        waiting = progress.render(progress.run_progress(run_dir, []))
        _eq("waiting jobs with no processor are called out", "no processor is running" in waiting, True)

        shutil.rmtree(run_dir)
        run_dir = _make_run(tmp, finished=True)
        _eq("finish line after the last start: finished",
            progress.run_progress(run_dir, proc)["agent"], "finished")
        _eq("a finished run with a live processor is still shown",
            progress.active(run_dir, proc), True)
        _eq("waiting jobs and nothing running: stalled, not active",
            (progress.active(run_dir, []), progress.stalled(run_dir, [])), (False, True))
        _eq("a stalled run is named under the active ones, not shown in full",
            progress.show(None, os.path.join(tmp, "runs")).endswith(
                "stopped with jobs waiting (name one with --run-id to see it): r1"), True)
        for st in ("pending", "running"):
            shutil.rmtree(os.path.join(run_dir, gq.QUEUE, st))
        _eq("a drained, idle run is neither", (progress.active(run_dir, []),
                                                progress.stalled(run_dir, [])), (False, False))
        _eq("listing a missing queue state creates nothing",
            os.path.exists(os.path.join(run_dir, gq.QUEUE, "pending")), False)
        _eq("no active runs", progress.show(None, os.path.join(tmp, "runs")).endswith(
            "no active runs under " + os.path.join(tmp, "runs")), True)
    finally:
        shutil.rmtree(tmp)
    print("progress selftest: all ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
