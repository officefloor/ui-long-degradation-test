"""Selftest for tools/role_plasticity/leavek.py.   python -I tools/role_plasticity/selftest.py   (expect: OK)"""
from __future__ import annotations

import csv
import math
import os
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import leavek as L  # noqa: E402
from leavek import C  # noqa: E402  (harness.conservation, as leavek uses it)

CLEAN_A = [1.00, 1.02, 0.98, 1.01, 0.99, 1.03, 0.97, 1.00, 1.02, 0.98]      # CV about 2%
WIDE_B = [1.0, 1.2, 0.8, 1.1, 0.9, 1.3, 0.7, 1.0, 1.15, 0.85]             # CV about 17%


def test_r_point_matches_harness():
    for va, vb in ((CLEAN_A, WIDE_B), (WIDE_B, CLEAN_A), ([2.0, 3.0, 5.0, 7.0], [1.0, 4.0, 4.5, 9.0])):
        want = C.ratio(C.chain_spread(vb), C.chain_spread(va), "cv")["R"]
        assert math.isclose(L.r_point(va, vb), want, rel_tol=1e-12), (va, vb)
    assert L.r_point([1.0, 1.0, 1.0], WIDE_B) is None          # A has no spread: R undefined


def test_drop_counts_and_min_keep():
    res = L.leave_k_out(CLEAN_A, WIDE_B)
    assert res["by_k"][1]["drops"] == 20                        # any one of the 20 chains
    assert res["by_k"][2]["drops"] == 190                       # C(20, 2); no arm falls below 3
    small = L.leave_k_out(CLEAN_A[:4], WIDE_B[:4])              # 4 + 4: an arm may lose only one
    # k=2: C(8,2) = 28, less the 6 + 6 pairs that take two from one arm, leaving 16
    assert small["by_k"][1]["drops"] == 8 and small["by_k"][2]["drops"] == 16, small


def test_robust_when_spread_is_broad():
    res = L.leave_k_out(CLEAN_A, WIDE_B)
    assert res["R"] > 1 and res["fragile_at"] is None, res
    assert all(d["same_side"] == 1.0 and d["min"] > 1 for d in res["by_k"].values()), res
    assert L.verdict(res) == "robust"


def test_fragile_when_one_chain_carries_it():
    # A (the additive arm) is tight but for one runaway chain, B moderately spread: R < 1 with all
    # chains, R > 1 once the runaway is dropped. The ui angular-officefloor case, in miniature.
    a = CLEAN_A[:9] + [2.5]
    res = L.leave_k_out(a, WIDE_B)
    assert res["R"] < 1, res
    assert res["fragile_at"] == 1 and L.verdict(res) == "fragile@1", res
    k1 = res["by_k"][1]
    assert k1["max"] > 1 > k1["min"] and 0 < k1["same_side"] < 1, k1
    # two runaways: a single drop no longer flips it, a pair does
    a2 = CLEAN_A[:8] + [2.5, 2.6]
    res2 = L.leave_k_out(a2, WIDE_B)
    assert res2["R"] < 1 and res2["fragile_at"] == 2, res2


def test_result_carries_no_chain_identity():
    res = L.leave_k_out(CLEAN_A[:9] + [2.5], WIDE_B)
    keys = set(res) | {k for d in res["by_k"].values() for k in d}
    assert keys == {"R", "n_a", "n_b", "by_k", "fragile_at", "drops", "min", "max", "same_side"}, keys


def test_views_report_never_names_a_chain():
    """End to end on a synthetic checkpoints.csv whose chain labels are unmistakable strings:
    none of them, nor any chain number, may appear in the report."""
    fields = ["stack", "run_id", "condition", "chain", "checkpoint", "phase", "view",
              "total_cc", "total_fns", "fn_loc", "total_files",
              "ccdist_file_top1", "ccdist_file_hhi", "ccdist_file_gini"]
    a_stack, b_stack = "angular-officefloor", "angular-spring"     # a declared backend contrast
    rows = []
    for stack, vals in ((a_stack, CLEAN_A[:9] + [2.5]), (b_stack, WIDE_B)):
        for i, v in enumerate(vals):
            for view in ("full", "no-data-access", "no-data-access-val"):
                for cp in (240, 250):
                    rows.append({"stack": stack, "run_id": "r", "condition": "just-solve",
                                 "chain": f"SECRETCHAIN{i:02d}", "checkpoint": cp, "phase": "late",
                                 "view": view, "total_cc": 100 * v, "total_fns": 10 * v,
                                 "fn_loc": 300 * v, "total_files": 20 * v, "ccdist_file_top1": 0.1 * v,
                                 "ccdist_file_hhi": 0.03 * v, "ccdist_file_gini": 0.6 * v})
    with tempfile.TemporaryDirectory() as tmp:
        p, out = os.path.join(tmp, "checkpoints.csv"), os.path.join(tmp, "leavek.md")
        with open(p, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields); w.writeheader(); w.writerows(rows)
        subprocess.run([sys.executable, "-I", os.path.join(HERE, "leavek.py"), "--views", p, "--out", out],
                       check=True, capture_output=True)
        text = open(out).read()
    assert "SECRETCHAIN" not in text and "chain0" not in text.lower(), text[:400]
    assert f"backend: {a_stack} (A) vs {b_stack} (B)" in text, text[:600]
    assert "fragile@1" in text, text
    assert "| robust R>1 | robust R<1 | fragile |" in text, text[:800]


def test_category():
    assert L.category(L.leave_k_out(CLEAN_A, WIDE_B)) == "robust R>1"
    assert L.category(L.leave_k_out(WIDE_B, CLEAN_A)) == "robust R<1"
    assert L.category(L.leave_k_out(CLEAN_A[:9] + [2.5], WIDE_B)) == "fragile"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("OK")
