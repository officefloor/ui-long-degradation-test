"""Selftest for tools/trajectory.   python -I tools/trajectory/selftest.py   (expect: OK)"""
from __future__ import annotations

import itertools
import os
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import trajectory as T  # noqa: E402


def _approx(a, b, tol=1e-9):
    assert abs(a - b) <= tol, (a, b)


def test_signed_rank_matches_brute_force():
    for d in ([1.0, 2.0, 3.0, -0.5, 4.0], [1.0, 1.0, -1.0, 2.0, 0.0, 3.0, -2.0], [5.0] * 6):
        nz = [v for v in d if v != 0]
        ranks = T.RT._midranks([abs(v) for v in nz])
        obs = sum(r for r, v in zip(ranks, nz) if v > 0)
        sums = [sum(r for r, s in zip(ranks, signs) if s) for signs in itertools.product((0, 1), repeat=len(nz))]
        ge = sum(s >= obs - 1e-9 for s in sums) / len(sums)
        le = sum(s <= obs + 1e-9 for s in sums) / len(sums)
        _approx(T.signed_rank(d)["p"], min(1.0, 2 * min(ge, le)))
    assert T.signed_rank([1.0] * 10)["p"] < 0.01         # ten chains all rising: 2/1024


def test_chain_stats():
    rows = [{"checkpoint": str(c), "phase": "early" if c <= 3 else ("late" if c > 6 else "mid"),
             "cost_usd": str(c), "iso_pass": "True" if c < 8 else "False"} for c in range(1, 10)]
    s = T.chain_stats(rows, "cost_usd")
    _approx(s["early"], 2.0); _approx(s["late"], 8.0); _approx(s["delta"], 6.0); _approx(s["slope_late"], 100.0)
    f = T.chain_stats(rows, "own_spec_fail")
    _approx(f["early"], 0.0); _approx(f["late"], 2 / 3)


def test_size_normalised():
    row = {"backend_cum_change_hhi": "0.25", "backend_cum_change_files": "8", "backend_cum_change_entropy_norm": "0.9"}
    _approx(T.value(row, "backend_cum_change_hhi_xn"), 2.0)
    _approx(T.value(row, "backend_cum_change_uneven"), 0.1)
    assert T.value({}, "backend_cum_change_hhi_xn") is None


def test_spearman():
    r = T.spearman([1, 2, 3, 4, 5, 6, 7, 8], [2, 4, 6, 8, 10, 12, 14, 16], permutations=2000)
    _approx(r["rho"], 1.0)
    assert r["p"] < 0.01
    assert T.spearman([1, 2, 3, 4, 5, 6, 7, 8], [1, 2, 3, 4, 5, 6, 7, 8], permutations=500) == \
        T.spearman([1, 2, 3, 4, 5, 6, 7, 8], [1, 2, 3, 4, 5, 6, 7, 8], permutations=500)   # seeded


def main():
    for t in (test_signed_rank_matches_brute_force, test_chain_stats, test_size_normalised, test_spearman):
        t()
        print(f"  ok  {t.__name__}")
    print("OK")


if __name__ == "__main__":
    main()
