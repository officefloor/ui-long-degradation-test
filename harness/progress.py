"""A run's progress, blind: how far the agent and the test queue have got, never how they did.

A run is meant to be watched, and its results are meant to be read once, when it is complete.
`tail -f test.log` and `gate_queue status` both print results (every test as Playwright finishes
it, each job's pass and fail counts), and run.log's checkpoint headers carry the agent's spend.
This prints none of that. Per run it shows:

    agent      running at chainN cpK, finished, or stopped (resume it with --resume)
    processor  up or down, the job in hand and when it started
    jobs       done and pending against the run's total, and any job the HARNESS could not run
               (failed/: a traceback, not a failing test; `gate_queue retry-failed` requeues them)

It reads only the queue's directory listings (the job in hand started when it was moved into
running/, so that directory's mtime is its start), run.log's run and checkpoint headers (the
spend is never parsed) and /proc. It writes nothing and takes no lock: a
processor that finds its lock held exits, so even a momentary probe of processor.lock could stop
one from starting.

    python -m harness.progress --config config.yaml                  # every run under work_root
    python -m harness.progress --config config.yaml --run-id <id> --run-id <id2>
    python -m harness.progress --run-dir ~/ui-work/runs/<id>
    python -m harness.progress --config config.yaml --watch 60        # refresh every 60 s
"""
from __future__ import annotations

import argparse
import os
import re
import time
from datetime import datetime

from . import gate_queue as gq, runlog

_HEADER = re.compile(rb"^run_id=\S+ .* chains=([\d,]+) checkpoints=(\d+)\.\.(\d+)", re.M)
_CHECKPOINT = re.compile(rb"^--- run \S+ \| \S+/chain(\d+) \| cp(\d+) ", re.M)
_FINISHED = re.compile(rb"^=== all \d+ chains finished ", re.M)
_RUN_START = re.compile(rb"^===== run ", re.M)


def _jobs(run_dir: str, state: str) -> list[str]:
    """Job file names in one queue state; no directory is created (gate_queue.queue_dir does)."""
    d = os.path.join(run_dir, gq.QUEUE, state)
    try:
        return sorted(f for f in os.listdir(d) if f.endswith(".json"))
    except FileNotFoundError:
        return []


def _key(name: str) -> str:
    """'<seq>.<condition>.chainN.<kind>.cpNN.json' -> 'chainN <kind> cpNN'."""
    m = re.search(r"\.chain(\d+)\.(\w+)\.cp(\d+)\.json$", name)
    return f"chain{m[1]} {m[2]} cp{m[3]}" if m else name


def _processes() -> list[str]:
    """Command lines of this user's processes (Linux /proc; the harness is Linux-only)."""
    out = []
    for pid in os.listdir("/proc"):
        if pid.isdigit():
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as fh:
                    out.append(fh.read().replace(b"\0", b" ").decode(errors="replace"))
            except OSError:
                pass
    return out


def _alive(cmdlines: list[str], module: str, run_dir: str) -> bool:
    """Whether `python -m <module>` is running for this run, named by --run-id or --run-dir."""
    run_dir = os.path.normpath(run_dir)
    run_id = os.path.basename(run_dir)
    for c in cmdlines:
        args = c.split()
        if module not in args:
            continue
        for flag, want in (("--run-id", run_id), ("--run-dir", run_dir)):
            i = args.index(flag) + 1 if flag in args else 0
            if i and i < len(args) and os.path.normpath(args[i]) == want:
                return True
    return False


def read_run_log(path: str) -> dict:
    """From run.log: the chains and checkpoint range of its last start, the last checkpoint
    header after it, and whether that start went on to finish every chain."""
    try:
        with open(path, "rb") as fh:
            text = fh.read()
    except FileNotFoundError:
        return {}
    starts = list(_RUN_START.finditer(text))
    tail = text[starts[-1].start():] if starts else text
    info: dict = {}
    if h := list(_HEADER.finditer(tail)):
        chains, lo, hi = h[-1].groups()
        info["chains"] = [int(c) for c in chains.split(b",")]
        info["checkpoints"] = int(hi) - int(lo) + 1
    if c := list(_CHECKPOINT.finditer(tail)):
        info["at"] = (int(c[-1][1]), int(c[-1][2]))
    info["finished"] = bool(_FINISHED.search(tail))
    return info


def total_jobs(info: dict) -> int | None:
    """One test per checkpoint (own spec, or the full suite) plus one finalise job, per chain."""
    if "chains" not in info:
        return None
    return len(info["chains"]) * (info["checkpoints"] + 1)


def run_progress(run_dir: str, cmdlines: list[str]) -> dict:
    info = read_run_log(os.path.join(run_dir, runlog.RUN_LOG))
    running = _jobs(run_dir, "running")
    started = ""
    if running:
        # started_at is only written when the job finishes; the move into running/ is its start
        mtime = os.stat(os.path.join(run_dir, gq.QUEUE, "running")).st_mtime
        started = f"{datetime.fromtimestamp(mtime):%Y-%m-%d %H:%M}"
    if _alive(cmdlines, "harness.run_experiment", run_dir):
        agent = "chain{} cp{:02d}".format(*info["at"]) if "at" in info else "starting"
    elif info.get("finished"):
        agent = "finished"
    else:
        agent = "stopped (resume with --resume)"
    return {
        "run_id": os.path.basename(os.path.normpath(run_dir)),
        "agent": agent,
        "processor": _alive(cmdlines, "harness.gate_queue", run_dir),
        "job": _key(running[0]) if running else None,
        "started": started,
        "done": len(_jobs(run_dir, "done")),
        "pending": len(_jobs(run_dir, "pending")),
        "errored": len(_jobs(run_dir, "failed")),
        "total": total_jobs(info),
    }


def render(p: dict) -> str:
    lines = [p["run_id"], f"  agent      {p['agent']}"]
    proc = "up  " if p["processor"] else "down"
    if p["job"]:
        lines.append(f"  processor  {proc}  testing {p['job']} (since {p['started'] or '?'})")
    else:
        lines.append(f"  processor  {proc}  {'idle' if p['processor'] else 'no job in hand'}")
    jobs = f"  jobs       {p['done']} done, {p['pending']} pending"
    if p["total"]:
        jobs += f" of {p['total']} ({100 * p['done'] // p['total']}%)"
    if p["errored"]:
        jobs += f"   {p['errored']} ERRORED (harness, not test failures: gate_queue retry-failed)"
    lines.append(jobs)
    if (not p["processor"] and (p["pending"] or p["job"])):
        lines.append("  !          jobs are waiting but no processor is running: "
                     "resume the run, or gate_queue retry-failed starts one")
    return "\n".join(lines)


def active(run_dir: str, cmdlines: list[str]) -> bool:
    """A run worth showing when none is named: its agent or its test processor is running."""
    return (_alive(cmdlines, "harness.run_experiment", run_dir)
            or _alive(cmdlines, "harness.gate_queue", run_dir))


def stalled(run_dir: str, cmdlines: list[str]) -> bool:
    """Jobs waiting with nothing running: a run that was stopped, or abandoned."""
    return (not active(run_dir, cmdlines)
            and bool(_jobs(run_dir, "pending") or _jobs(run_dir, "running")))


def show(run_dirs: list[str] | None, runs_root: str | None) -> str:
    cmdlines = _processes()
    footer = ""
    if run_dirs is None:
        names = sorted(os.listdir(runs_root)) if runs_root and os.path.isdir(runs_root) else []
        queued = [d for d in (os.path.join(runs_root, n) for n in names)
                  if os.path.isdir(os.path.join(d, gq.QUEUE))]
        run_dirs = [d for d in queued if active(d, cmdlines)]
        if stale := [os.path.basename(d) for d in queued if stalled(d, cmdlines)]:
            footer = ("\n\nstopped with jobs waiting (name one with --run-id to see it): "
                      + ", ".join(stale))
        if not run_dirs:
            return f"{datetime.now():%a %d %b %H:%M}\n\nno active runs under {runs_root}{footer}"
    body = "\n\n".join(render(run_progress(d, cmdlines)) for d in run_dirs)
    return f"{datetime.now():%a %d %b %H:%M}\n\n{body}{footer}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", help="config.yaml (for paths.work_root)")
    ap.add_argument("--run-id", action="append", default=[],
                    help="a run to show (repeatable); none: every active run under work_root")
    ap.add_argument("--run-dir", action="append", default=[],
                    help="work_root/runs/<run_id> directly (repeatable)")
    ap.add_argument("--watch", type=int, metavar="SECONDS",
                    help="refresh every SECONDS until Ctrl-C")
    args = ap.parse_args()
    runs_root = None
    if args.config:
        runs_root = os.path.dirname(gq._run_dir_from_config(args.config, "x"))
    elif args.run_id or not args.run_dir:
        ap.error("give --config (with or without --run-id), or --run-dir")
    run_dirs = list(args.run_dir) + [os.path.join(runs_root, r) for r in args.run_id]
    for d in run_dirs:
        if not os.path.isdir(d):
            ap.error(f"no run directory {d}")
    if not args.watch:
        print(show(run_dirs or None, runs_root))
        return 0
    try:
        while True:
            print("\033[H\033[2J" + show(run_dirs or None, runs_root), flush=True)
            time.sleep(args.watch)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
