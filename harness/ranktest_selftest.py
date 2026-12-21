"""Self-test: the exact Mann-Whitney U, the Holm adjustment, chain values and the verdict rule.

    .venv/bin/python -m harness.ranktest_selftest
"""
from __future__ import annotations

import itertools
import math
import random

from . import ranktest as rt


def _brute(a, b):
    """Every split of the pooled values, counted directly: the definition the DP must reproduce."""
    pool = a + b
    ranks = rt._midranks(pool)
    obs = sum(ranks[:len(a)])
    ge = le = tot = 0
    for idx in itertools.combinations(range(len(pool)), len(a)):
        s = sum(ranks[i] for i in idx)
        tot += 1
        ge += s >= obs - 1e-9
        le += s <= obs + 1e-9
    return ge / tot, le / tot


def test_complete_separation_is_the_smallest_p():
    a, b = [1, 2, 3, 4, 5], [6, 7, 8, 9, 10]
    r = rt.mann_whitney(a, b)
    assert r["u"] == 0 and r["p_ab"] == 0.0
    assert abs(r["p_less"] - 1 / math.comb(10, 5)) < 1e-15, r
    assert r["p_greater"] == 1.0 and abs(r["p_two"] - 2 / 252) < 1e-15
    # ten a side: 1 / C(20, 10)
    r10 = rt.mann_whitney(range(10), range(10, 20))
    assert abs(r10["p_less"] - 1 / 184756) < 1e-15, r10


def test_exact_distribution_matches_brute_force_with_and_without_ties():
    rng = random.Random(7)
    for _ in range(25):
        m, n = rng.randint(2, 6), rng.randint(2, 6)
        a = [rng.choice([1, 2, 2, 3, 4, 5, 5, 6]) + rng.choice([0, 0, 0.5]) for _ in range(m)]
        b = [rng.choice([1, 2, 3, 3, 4, 6, 7]) + rng.choice([0, 0, 0.5]) for _ in range(n)]
        r = rt.mann_whitney(a, b)
        ge, le = _brute(a, b)
        assert abs(r["p_greater"] - ge) < 1e-12 and abs(r["p_less"] - le) < 1e-12, (a, b, r, ge, le)


def test_identical_arms_do_not_separate():
    v = [3.0, 1.0, 4.0, 1.0, 5.0, 9.0]
    r = rt.mann_whitney(v, v)
    assert r["p_ab"] == 0.5 and r["p_two"] == 1.0, r
    r = rt.mann_whitney([2.0] * 6, [2.0] * 6)      # all tied: no information at all
    assert r["p_greater"] == 1.0 and r["p_less"] == 1.0 and r["p_two"] == 1.0, r


def test_holm():
    assert rt.holm([0.01, 0.04, 0.03, None]) == [0.03, 0.06, 0.06, None]
    assert rt.holm([0.5, 0.9]) == [1.0, 1.0]
    assert rt.holm([]) == []


def test_chain_values_use_the_final_phase_and_pool_ratios():
    rows = []
    for ch, (late_v, num, den) in {1: (10, 1, 4), 2: (20, 3, 4)}.items():
        for cp in range(1, 10):
            phase = "late" if cp > 6 else "early"
            rows.append({"run_id": "r", "chain": str(ch), "checkpoint": str(cp), "phase": phase,
                         "x": str(late_v if phase == "late" else 999),
                         "n": str(num if phase == "late" else 99), "d": str(den if phase == "late" else 1),
                         "rate": "0.9"})
    assert rt.chain_values(rows, "x") == {("r", "1"): 10.0, ("r", "2"): 20.0}
    # pooled: sum(n)/sum(d) over the late rows, NOT the mean of the per-checkpoint `rate` column
    assert rt.chain_values(rows, "rate", {"rate": ("n", "d")}) == {("r", "1"): 0.25, ("r", "2"): 0.75}
    unlabelled = [{**r, "phase": ""} for r in rows]
    assert rt.chain_values(unlabelled, "x") == {("r", "1"): 10.0, ("r", "2"): 20.0}
    assert rt.chain_values(rows, "absent") == {}


def test_verdict_rule():
    lo, hi = list(range(10)), list(range(10, 20))
    sep = rt.mann_whitney(lo, hi)                       # A clearly lower
    assert rt.observed(sep, -1, rt.test_p(sep, -1)) == -1    # predicted lower: observed lower
    assert rt.observed(sep, +1, rt.test_p(sep, +1)) == -1    # predicted higher: the opposite
    assert rt.observed(sep, 0, rt.test_p(sep, 0)) == -1      # predicted none: a difference
    same = rt.mann_whitney(lo, lo)
    assert rt.observed(same, -1, rt.test_p(same, -1)) == 0
    assert rt.observed(same, 0, rt.test_p(same, 0)) == 0
    # too few chains: no rank verdict at all, whatever the values
    few = rt.mann_whitney([1, 2], [3, 4])
    assert rt.observed(few, -1, rt.test_p(few, -1)) is None
    # a Holm-adjusted p above alpha withholds the predicted direction
    assert rt.observed(sep, -1, 0.2) == 0


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"OK — {len(tests)} tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
