"""Classify the full-suite failures of the final checkpoint, across every chain of every stack.

Why: at cp250 no chain of any arm passes its whole suite (strict_pass final = 0 everywhere). A
reviewer will ask whether that is the agents or the instrument. Correctness is never judged
(analyze.NOT_JUDGED), but the paper has to say which failures are which (PLAN.md §3.1: harness-
defect failures are corrected in analysis, not by disturbing a run).

Evidence used, per failing test at each chain's LAST full suite:

    never-passes     it ran in >= 2 stacks and failed in EVERY chain it ran in. Nothing satisfied
                     it, so the spec, the oracle or the harness is the first suspect.
    cross-stack      it failed in >= 3 stacks but some chain passed it. The spec is satisfiable
                     (a pass anywhere is evidence against a harness bug, see the triage notes),
                     so this is a shared misreading of the stream, or a flaky test.
    stack-specific   it failed in only 1-2 stacks: the agents of those stacks.

and two modifiers, which are flags, not classes:

    flip-flop        in some chain it went fail -> pass -> fail over that chain's full suites
                     (app-broken suites skipped). A deterministic loss does not come back and go
                     again; a timing-sensitive test does.
    slow             the test or an action ran out of time (failure_kind). Slowness can be the
                     app for real (a cliff late in a chain) or the laptop being overloaded; the
                     replays of 2026-12-25 found both, so this alone decides nothing. An expect
                     that "timed out" showing a wrong value is NOT slow: it is a wrong value.

Every chain's final suite is then re-scored: strict as recorded, without the never-passes tests,
and without the flip-flop tests as well. A suite in the deferred re-run list
(results/requeue-fullsuites/fullsuites.json) is marked, since its failures may be overload.

Not automated: replaying a never-passes scenario through the oracle (harness/oracle, hell.Model +
hell_gen) to decide spec bug against oracle bug against a misreading shared by every agent. The
report lists, for each such test, the spec copy in force at cp250 and the failure text, which is
what that manual replay starts from.

Read-only on the stack repos (git cat-file on the chain branches). Usage:

    python tools/failure_class/classify.py --out <dir> [--deferred <fullsuites.json>] \
        <stack-repo>:<run_id> [...]

writes <dir>/tests.csv (one row per test id), <dir>/suites.csv (one row per chain's final suite),
<dir>/failures.csv (one row per failure at a final suite) and <dir>/report.md.
"""
from __future__ import annotations

import argparse
import collections
import csv
import json
import os
import re
import subprocess
import sys

sys.dont_write_bytecode = True
REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, REPO)
from harness import correctness  # noqa: E402  (the harness's own failure-reason classifier)

CONDITION = "just-solve"
ANSI = re.compile(r"\x1b\[[0-9;]*m|\[\d+m")
TESTS_PATH = re.compile(r"^evolve-results/tests/cp(\d+)\.json$")
JOB_FULL = re.compile(r"\.chain(\d+)\.full\.cp(\d+)\.json$")


def stack_name(repo: str) -> str:
    return os.path.basename(os.path.normpath(repo)).removeprefix("officehq-")


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True,
                          text=True).stdout


def chain_branches(repo: str, run_id: str) -> dict[int, str]:
    out = git(repo, "for-each-ref", "--format=%(refname:short)",
              f"refs/heads/evolve/{run_id}/{CONDITION}/")
    br = {}
    for line in out.split():
        m = re.search(r"/chain(\d+)$", line)
        if m:
            br[int(m.group(1))] = line
    return br


def read_blobs(repo: str, specs: list[str]) -> list[bytes]:
    """`git cat-file --batch` for many <rev>:<path>, in order."""
    if not specs:
        return []
    p = subprocess.run(["git", "-C", repo, "cat-file", "--batch"],
                       input=("\n".join(specs) + "\n").encode(), capture_output=True, check=True)
    data, out, i = p.stdout, [], 0
    for _ in specs:
        nl = data.index(b"\n", i)
        header = data[i:nl].split()
        if header[-1] == b"missing":
            out.append(b""); i = nl + 1; continue
        size = int(header[2])
        out.append(data[nl + 1: nl + 1 + size]); i = nl + 1 + size + 1
    return out


def full_suites(repo: str, branch: str) -> list[dict]:
    """Every full-suite record on a chain branch, in checkpoint order."""
    names = git(repo, "ls-tree", "--name-only", f"{branch}:evolve-results/tests/").split()
    paths = sorted((int(m.group(1)), f"evolve-results/tests/{n}")
                   for n in names if (m := TESTS_PATH.match(f"evolve-results/tests/{n}")))
    blobs = read_blobs(repo, [f"{branch}:{p}" for _, p in paths])
    suites = []
    for (cp, _), raw in zip(paths, blobs):
        if not raw:
            continue
        rec = json.loads(raw)
        if rec.get("kind") == "full":
            suites.append(rec)
    return suites


RECEIVED = re.compile(r"Received(?: string| value)?:\s*(.*)")
TEST_TIMEOUT = re.compile(r"test timeout of \d+ms exceeded", re.I)
ACTION_TIMEOUT = re.compile(r"(?:timeout|timed out) \d+ms (?:exceeded|waiting for (?!expect))", re.I)


def failure_kind(text: str) -> str:
    """What the failure text says happened. Playwright's web-first `expect` retries for its timeout
    and then reports "Timed out Nms waiting for expect(...)" even when the page showed a stable
    WRONG value the whole time, so "timed out" alone is not slowness:

        wrong-value      expect saw the element, with a different value (Received: "n/a")
        blank-value      expect saw the element, empty (Received: ""): missing data, or not loaded
        not-found        expect never found the element (Received: <element(s) not found>)
        slow             the whole test, or an action (click, fill, wait), ran out of time
        infrastructure   the runner or the connection failed (harness.correctness)
        other            anything else (a custom assertion message, an audit-list mismatch)
    """
    t = ANSI.sub("", text or "")
    if correctness._INFRASTRUCTURE.search(t):
        return "infrastructure"
    if TEST_TIMEOUT.search(t):
        return "slow"
    m = RECEIVED.search(t)
    if m:
        got = m.group(1).strip()
        if "not found" in got:
            return "not-found"
        if got in ('""', "''", "[]"):
            return "blank-value"
        return "wrong-value"
    if "element(s) not found" in t or "resolved to 0 elements" in t:
        return "not-found"
    if ACTION_TIMEOUT.search(t):
        return "slow"
    return "other"


def first_line(text: str, n: int = 220) -> str:
    """The failure's first line, plus the locator and expected/received values when present."""
    t = ANSI.sub("", text or "").strip()
    if not t:
        return ""
    out = [t.splitlines()[0]]
    for pat in (r"^Locator:\s*(.*)$", r"^Expected(?: string| value)?:\s*(.*)$",
                r"^Received(?: string| value)?:\s*(.*)$"):
        m = re.search(pat, t, re.M)
        if m:
            out.append(m.group(0).strip())
    return " ; ".join(out)[:n]


def spec_in_force(test_id: str, k: int) -> str:
    """acceptance/specs/cpNN/<basename> with the largest NN <= k, else the original."""
    base = test_id.split("::", 1)[0]
    root = os.path.join(REPO, "acceptance", "specs")
    best = None
    for d in os.listdir(root):
        m = re.fullmatch(r"cp(\d+)", d)
        if m and int(m.group(1)) <= k and os.path.exists(os.path.join(root, d, base)):
            if best is None or int(m.group(1)) > best:
                best = int(m.group(1))
    rel = f"cp{best:02d}/{base}" if best is not None else base
    return f"acceptance/specs/{rel}"


def load_deferred(path: str | None) -> set[tuple[str, int, int]]:
    if not path or not os.path.exists(path):
        return set()
    out = set()
    for run, sel in json.load(open(path)).items():
        for job in sel.get("jobs", []):
            if m := JOB_FULL.search(job):
                out.add((run, int(m.group(1)), int(m.group(2))))
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--deferred", help="fullsuites.json of the deferred re-runs")
    ap.add_argument("targets", nargs="+", help="<stack-repo>:<run_id>")
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    deferred = load_deferred(a.deferred)

    finals = []                          # (stack, run, chain, record)
    history = collections.defaultdict(list)   # (stack, chain, test) -> [passed, ...] over suites
    stacks = []
    for t in a.targets:
        repo, run = t.rsplit(":", 1)
        repo = os.path.expanduser(repo)
        st = stack_name(repo)
        stacks.append(st)
        for chain, br in sorted(chain_branches(repo, run).items()):
            suites = full_suites(repo, br)
            for rec in suites:
                tests = rec["tests"]
                if tests.get("app_broken") or tests.get("gate_invalid"):
                    continue
                for tid, ok in tests.get("results", {}).items():
                    history[(st, chain, tid)].append(bool(ok))
            if suites:
                finals.append((st, run, chain, suites[-1]))
            print(f"  {st} chain{chain}: {len(suites)} full suites", file=sys.stderr)

    # per-test tallies at the final suites
    ran = collections.defaultdict(set)        # tid -> {(stack, chain)}
    failed = collections.defaultdict(set)
    fail_rows = []
    for st, run, chain, rec in finals:
        tests = rec["tests"]
        if tests.get("app_broken"):
            continue
        for row in tests.get("detail", []):
            tid = row["test_id"]
            ran[tid].add((st, chain))
            if not row["passed"]:
                failed[tid].add((st, chain))
                fail_rows.append({"stack": st, "run_id": run, "chain": chain,
                                  "checkpoint": rec["checkpoint"], "test_id": tid,
                                  "kind": failure_kind(row.get("failure", "")),
                                  "duration_ms": row.get("duration_ms"),
                                  "failure": first_line(row.get("failure", ""))})
    kinds = collections.defaultdict(collections.Counter)
    for r in fail_rows:
        kinds[r["test_id"]][r["kind"]] += 1

    def flipflop_chains(tid: str) -> int:
        n = 0
        for st in stacks:
            for chain in range(1, 100):
                seq = history.get((st, chain, tid))
                if not seq:
                    continue
                s = "".join("P" if x else "F" for x in seq)
                if re.search(r"FP+F", s):
                    n += 1
        return n

    test_rows = {}
    for tid in failed:
        stacks_ran = {s for s, _ in ran[tid]}
        stacks_failed = {s for s, _ in failed[tid]}
        if len(stacks_ran) >= 2 and failed[tid] == ran[tid]:
            cls = "never-passes"
        elif len(stacks_failed) >= 3:
            cls = "cross-stack"
        else:
            cls = "stack-specific"
        ff = flipflop_chains(tid)
        k = kinds[tid]
        test_rows[tid] = {
            "test_id": tid, "class": cls,
            "chains_failed": len(failed[tid]), "chains_ran": len(ran[tid]),
            "stacks_failed": len(stacks_failed), "stacks_ran": len(stacks_ran),
            "failing_stacks": " ".join(sorted(stacks_failed)),
            "flipflop_chains": ff, "flipflop": ff > 0,
            "slow_share": round(k["slow"] / sum(k.values()), 3),
            "kinds": " ".join(f"{x}={n}" for x, n in k.most_common()),
            "spec_in_force": spec_in_force(tid, 250),
        }

    never = {t for t, r in test_rows.items() if r["class"] == "never-passes"}
    flappy = {t for t, r in test_rows.items() if r["flipflop"]}
    suite_rows = []
    for st, run, chain, rec in finals:
        tests = rec["tests"]
        fails = {r["test_id"] for r in tests.get("detail", []) if not r["passed"]}
        nt = sum(1 for r in fail_rows if r["stack"] == st and r["chain"] == chain
                 and r["kind"] == "slow")
        suite_rows.append({
            "stack": st, "run_id": run, "chain": chain, "checkpoint": rec["checkpoint"],
            "started_at": rec.get("started_at"), "seconds": rec.get("seconds"),
            "app_broken": bool(tests.get("app_broken")),
            "selected": tests.get("total_selected"), "failed": len(fails),
            "slow": nt,
            "failed_less_never": len(fails - never),
            "failed_less_never_flipflop": len(fails - never - flappy),
            "strict": not fails and not tests.get("app_broken"),
            "strict_less_never": not (fails - never) and not tests.get("app_broken"),
            "strict_less_never_flipflop": not (fails - never - flappy)
                                          and not tests.get("app_broken"),
            "deferred_rerun": (run, chain, rec["checkpoint"]) in deferred,
        })

    def write_csv(name, rows, fields=None):
        rows = list(rows)
        with open(os.path.join(a.out, name), "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields or list(rows[0]) if rows else ["empty"])
            w.writeheader(); w.writerows(rows)

    write_csv("tests.csv", sorted(test_rows.values(),
                                  key=lambda r: (r["class"], -r["chains_failed"], r["test_id"])))
    write_csv("suites.csv", suite_rows)
    write_csv("failures.csv", fail_rows)
    write_report(a.out, stacks, suite_rows, test_rows, fail_rows)
    print(f"wrote {a.out}/report.md", file=sys.stderr)


KINDS = ("wrong-value", "blank-value", "not-found", "slow", "infrastructure", "other")


def write_report(out, stacks, suites, tests, fails):
    med = lambda xs: sorted(xs)[len(xs) // 2] if xs else 0
    L = ["# Final full-suite failures, classified", "",
         "Generated by `tools/failure_class/classify.py`. One final full suite per chain (normally "
         "cp250). Classes, flags and failure kinds are defined in the script; they are evidence "
         "for triage, not verdicts.", ""]
    L += ["## Per stack: would the chains pass if the suspect tests were set aside?", "",
          "| stack | chains | app broken | strict as recorded | without never-passes | "
          "without never-passes + flip-flop | median failed | median failed w/o both | "
          "final suite in deferred re-run list |",
          "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for st in stacks:
        rows = [r for r in suites if r["stack"] == st]
        if not rows:
            continue
        L.append(f"| {st} | {len(rows)} | {sum(r['app_broken'] for r in rows)} | "
                 f"{sum(r['strict'] for r in rows)} | {sum(r['strict_less_never'] for r in rows)} | "
                 f"{sum(r['strict_less_never_flipflop'] for r in rows)} | "
                 f"{med([r['failed'] for r in rows])} | "
                 f"{med([r['failed_less_never_flipflop'] for r in rows])} | "
                 f"{sum(r['deferred_rerun'] for r in rows)} |")
    L.append("")
    L += ["## What the failures were, per stack (share of failures at the final suites)", "",
          "| stack | failures | " + " | ".join(KINDS) + " |",
          "|---|---:|" + "---:|" * len(KINDS)]
    for st in stacks:
        fs = [f for f in fails if f["stack"] == st]
        c = collections.Counter(f["kind"] for f in fs)
        n = len(fs) or 1
        L.append(f"| {st} | {len(fs)} | " + " | ".join(f"{c[k] / n:.2f}" for k in KINDS) + " |")
    L.append("")
    counts = collections.Counter(r["class"] for r in tests.values())
    L += ["## Failing tests by class", "",
          "| class | tests | of which flip-flop | failures at final suites |",
          "|---|---:|---:|---:|"]
    for cls in ("never-passes", "cross-stack", "stack-specific"):
        ts = {t for t, r in tests.items() if r["class"] == cls}
        L.append(f"| {cls} | {len(ts)} | {sum(tests[t]['flipflop'] for t in ts)} | "
                 f"{sum(1 for f in fails if f['test_id'] in ts)} |")
    L.append("")
    by_test = collections.defaultdict(collections.Counter)
    for f in fails:
        by_test[f["test_id"]][f["failure"]] += 1

    def table(title, intro, rows, with_spec):
        nonlocal L
        L += [title, ""] + ([intro, ""] if intro else [])
        hdr = "| test | chains failed/ran | failing stacks | slow share | flip-flop chains |"
        L += [hdr + (" spec | failure |" if with_spec else ""),
              "|---|---:|---|---:|---:|" + ("---|---|" if with_spec else "")]
        for r in rows:
            line = (f"| `{r['test_id']}` | {r['chains_failed']}/{r['chains_ran']} | "
                    f"{r['failing_stacks']} | {r['slow_share']:.2f} | {r['flipflop_chains']} |")
            if with_spec:
                msg = by_test[r["test_id"]].most_common(1)[0][0].replace("|", "\\|")
                line += f" `{r['spec_in_force']}` | {msg} |"
            L.append(line)
        if not rows:
            L.append("| (none) |  |  |  |  |" + ("  |  |" if with_spec else ""))
        L.append("")

    table("## never-passes: for the manual oracle replay",
          "Replay each scenario through `harness/oracle` (hell.Model + hell_gen) to decide a spec "
          "or oracle bug against a misreading every agent shared.",
          sorted((r for r in tests.values() if r["class"] == "never-passes"),
                 key=lambda r: r["test_id"]), True)
    table("## cross-stack: the 40 most widespread",
          "Failing in at least 3 stacks yet passed by some chain, so satisfiable. The first "
          "candidates for a shared misreading of the stream (or the oracle), worth the same "
          "replay; a high flip-flop count instead points at timing.",
          sorted((r for r in tests.values() if r["class"] == "cross-stack"),
                 key=lambda r: (-r["chains_failed"], r["test_id"]))[:40], True)
    L += ["## Per chain", "",
          "| stack | chain | cp | failed | slow | w/o never | w/o never+flip-flop | "
          "app broken | deferred |", "|---|---:|---:|---:|---:|---:|---:|:--:|:--:|"]
    for r in suites:
        L.append(f"| {r['stack']} | {r['chain']} | {r['checkpoint']} | {r['failed']} | "
                 f"{r['slow']} | {r['failed_less_never']} | "
                 f"{r['failed_less_never_flipflop']} | {'yes' if r['app_broken'] else ''} | "
                 f"{'yes' if r['deferred_rerun'] else ''} |")
    open(os.path.join(out, "report.md"), "w").write("\n".join(L) + "\n")


if __name__ == "__main__":
    main()
