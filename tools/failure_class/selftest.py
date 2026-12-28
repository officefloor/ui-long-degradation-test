"""Selftest for tools/failure_class.   python -I tools/failure_class/selftest.py   (expect: OK)"""
from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import classify as C  # noqa: E402

ESC = "\x1b[2m"


def expect_fail(expected: str, received: str) -> str:
    return (f"Error: {ESC}Timed out 5000ms waiting for {ESC}expect({ESC}locator{ESC}).toHaveText(expected)\n\n"
            f"Locator: getByTestId('rate-current-A')\nExpected string: \"{expected}\"\n"
            f"Received string: {received}\nCall log:\n  - expect.toHaveText with timeout 5000ms\n")


def test_failure_kind():
    # a web-first expect that "timed out" on a stable wrong value is a wrong value, not slowness
    assert C.failure_kind(expect_fail("12.50", '"n/a"')) == "wrong-value"
    assert C.failure_kind(expect_fail("Ada", '""')) == "blank-value"
    assert C.failure_kind(expect_fail("Ada", "<element(s) not found>")) == "not-found"
    assert C.failure_kind("Test timeout of 30000ms exceeded.") == "slow"
    assert C.failure_kind("Error: locator.click: Timeout 30000ms exceeded.\nCall log:") == "slow"
    assert C.failure_kind("Error: page.goto: net::ERR_CONNECTION_REFUSED at http://x") == "infrastructure"
    assert C.failure_kind("Error: audit lines for x:\n- a\n+ b") == "other"
    assert C.failure_kind("Error: expect(received).toBe(expected)\n\nExpected: false\nReceived: true") \
        == "wrong-value"


def test_first_line():
    s = C.first_line(expect_fail("12.50", '"n/a"'))
    assert "\x1b" not in s and "[2m" not in s, s
    assert s.startswith("Error: Timed out 5000ms"), s
    assert "Locator: getByTestId('rate-current-A')" in s and 'Expected string: "12.50"' in s \
        and 'Received string: "n/a"' in s, s
    assert C.first_line("") == ""


def test_spec_in_force():
    root = os.path.join(C.REPO, "acceptance", "specs")
    assert C.spec_in_force("cp01_signin-and-sheet.spec.ts::signin and sheet", 250) \
        == "acceptance/specs/cp01_signin-and-sheet.spec.ts"
    # a mutated copy is in force from its directory's checkpoint on, never before
    for d in sorted(os.listdir(root)):
        if d.startswith("cp") and os.path.isdir(os.path.join(root, d)):
            base = sorted(os.listdir(os.path.join(root, d)))[0]
            k = int(d[2:])
            assert C.spec_in_force(f"{base}::t", k).startswith(f"acceptance/specs/{d}/"), (d, base)
            got = C.spec_in_force(f"{base}::t", k - 1)
            assert not got.startswith(f"acceptance/specs/{d}/"), (d, got)
            break


def _git(repo, *a):
    subprocess.run(["git", "-C", repo, *a], check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


def _suite(cp, results, failures=None, broken=False):
    failures = failures or {}
    return {"kind": "full", "checkpoint": cp, "started_at": "2026-01-01T00:00:00", "seconds": 1,
            "tests": {"app_broken": broken, "gate_invalid": False, "total_selected": len(results),
                      "results": results,
                      "detail": [{"test_id": t, "passed": ok, "duration_ms": 1,
                                  "failure": "" if ok else failures.get(t, expect_fail("1", '"2"'))}
                                 for t, ok in results.items()]}}


def _make_stack(root, name, run, chains):
    """chains: {n: [suite, ...]}; each suite becomes evolve-results/tests/cpNN.json on the branch."""
    repo = os.path.join(root, f"officehq-{name}")
    os.makedirs(repo)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    for n, suites in chains.items():
        _git(repo, "checkout", "-q", "-b", f"evolve/{run}/just-solve/chain{n}", "main")
        d = os.path.join(repo, "evolve-results", "tests")
        os.makedirs(d, exist_ok=True)
        for s in suites:
            json.dump(s, open(os.path.join(d, f"cp{s['checkpoint']:02d}.json"), "w"))
        # an own-spec record must be ignored: only kind == "full" counts
        json.dump({"kind": "checkpoint", "checkpoint": 3, "tests": {}}, open(os.path.join(d, "cp03.json"), "w"))
        _git(repo, "add", "-A"); _git(repo, "commit", "-q", "-m", f"chain{n}")
        _git(repo, "checkout", "-q", "main")
        subprocess.run(["rm", "-rf", os.path.join(repo, "evolve-results")], check=True)
    return repo


def test_end_to_end():
    A, B, F, Z = "cp01_a.spec.ts::a", "cp02_b.spec.ts::b", "cp03_f.spec.ts::f", "cp04_z.spec.ts::z"
    P, Q = "cp05_p.spec.ts::p", "cp06_q.spec.ts::q"
    with tempfile.TemporaryDirectory() as tmp:
        repos = []
        for i, name in enumerate(("s1", "s2", "s3")):
            final = {A: True, B: False, Z: False, P: i == 0, Q: i != 0}
            # chain1: F goes fail -> pass -> fail (a flip-flop); a broken suite in between is skipped
            c1 = [_suite(10, {A: True, F: False}), _suite(20, {}, broken=True),
                  _suite(30, {A: True, F: True}), _suite(40, {**final, F: False})]
            c2 = [_suite(40, {A: True, B: False, Z: False, F: True, P: True, Q: True})]
            repos.append(_make_stack(tmp, name, f"r{i}", {1: c1, 2: c2}))
        out = os.path.join(tmp, "out")
        argv = sys.argv
        sys.argv = ["classify.py", "--out", out, *[f"{r}:r{i}" for i, r in enumerate(repos)]]
        try:
            C.main()
        finally:
            sys.argv = argv
        tests = {r["test_id"]: r for r in csv.DictReader(open(os.path.join(out, "tests.csv")))}
        # B and Z fail in every chain of every stack: never-passes
        assert tests[B]["class"] == "never-passes" and tests[Z]["class"] == "never-passes", tests
        # F fails in chain1 of all three stacks but chain2 passes it: cross-stack, and it flip-flops
        assert tests[F]["class"] == "cross-stack" and tests[F]["flipflop"] == "True", tests[F]
        assert tests[F]["flipflop_chains"] == "3", tests[F]
        # P fails in chain1 of two stacks only; Q in chain1 of one: stack-specific
        assert tests[P]["class"] == "stack-specific" and tests[P]["stacks_failed"] == "2", tests[P]
        assert tests[Q]["class"] == "stack-specific" and tests[Q]["stacks_failed"] == "1", tests[Q]
        assert A not in tests                         # never failed at a final suite
        assert tests[B]["slow_share"] == "0.0"         # a wrong value is not slowness
        suites = list(csv.DictReader(open(os.path.join(out, "suites.csv"))))
        assert len(suites) == 6 and all(s["checkpoint"] == "40" for s in suites), suites
        c2 = [s for s in suites if s["chain"] == "2"]
        # chain2 fails only the never-passes tests: strict once they are set aside
        assert all(s["strict"] == "False" and s["strict_less_never"] == "True" for s in c2), c2
        c1 = {s["stack"]: s for s in suites if s["chain"] == "1"}
        # chain1 of s2 fails B, Z, F, P: without never-passes F and P remain; without flip-flop, P
        assert c1["s2"]["failed"] == "4" and c1["s2"]["failed_less_never"] == "2" \
            and c1["s2"]["failed_less_never_flipflop"] == "1", c1["s2"]
        report = open(os.path.join(out, "report.md")).read()
        assert "## never-passes" in report and f"`{B}`" in report


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("OK")
