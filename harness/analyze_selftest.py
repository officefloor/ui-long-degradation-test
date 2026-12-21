"""Deterministic unit tests for the pure statistics in analyze.py (no run needed).
Run: python -m harness.analyze_selftest   (expect: OK)."""
from __future__ import annotations

import math

from . import analyze as A


def _approx(a, b, tol=1e-6):
    assert abs(a - b) <= tol, f"{a} != {b} (tol {tol})"


def _rows(cond, chain, regs, strict=None, mut_at=None):
    """cp 1..len(regs); regressions=regs[i]; strict_pass=strict[i] if given."""
    out = []
    for i, rg in enumerate(regs, 1):
        out.append({
            "condition": cond, "chain": chain, "checkpoint": i,
            "regressions": rg, "true_regressions": rg, "gate_invalid": False,
            "strict_pass": (strict[i - 1] if strict else (rg == 0)),
            "checkpoint_type": "mutative" if (mut_at and i in mut_at) else "additive",
            "phase": "early" if i <= 1 else ("mid" if i <= 2 else "late"),
            "anchor_drift": 0, "behaviour_loss": rg, "seed_path": 0, "cost_usd": 1.0,
            "num_turns": 3,
        })
    return out


def test_ols_slope():
    _approx(A.ols_slope([1, 2, 3, 4], [2, 4, 6, 8]), 2.0)
    assert math.isnan(A.ols_slope([1], [2]))


def test_zero_regression_rate():
    rows = _rows("x", 1, [0, 0, 0]) + _rows("x", 2, [0, 1, 0])  # chain1 clean, chain2 not
    _approx(A.zero_regression_rate(rows), 0.5)
    _approx(A.zero_regression_rate(_rows("x", 1, [0, 0])), 1.0)


def test_evoscore():
    rows = _rows("x", 1, [0, 0, 0], strict=[True, True, False])
    _approx(A.evoscore(rows, 1.0), 2.0 / 3.0)              # gamma=1 -> plain mean of 1,1,0
    # gamma=2 discounts later checkpoints: (1*1 + 2*1 + 4*0)/(1+2+4) = 3/7
    _approx(A.evoscore(rows, 2.0), 3.0 / 7.0)


def test_regression_summary_mutative():
    # a mutative checkpoint with 2 raw regressions, 1 of them intended (true=1)
    rows = [{
        "condition": "x", "chain": 1, "checkpoint": 9, "gate_invalid": False,
        "regressions": 2, "true_regressions": 1, "checkpoint_type": "mutative",
        "anchor_drift": 1, "behaviour_loss": 1, "seed_path": 0, "strict_pass": False,
    }]
    rs = A.regression_summary(rows)
    assert rs == {"total": 2, "true": 1, "intended": 1, "mutative_cps": 1, "invalid_gates": 0,
                  "ungated": 0, "checkpoint_only": 0, "app_broken": 0, "unsatisfied_replacement": 0,
                  "anchor_drift": 1, "behaviour_loss": 1, "seed_path": 0,
                  "infrastructure": 0}, rs   # absent column reads as 0 (runs before the label)


def test_scored_drops_ungated():
    """A checkpoint the full suite did not run at (the gate queue samples them) has no verdict:
    it is left out of every correctness figure and counted on its own. Rows from before the
    `gated` column existed were all gated."""
    rows = _rows("x", 1, [0, 0]) + [{"condition": "x", "chain": 1, "checkpoint": 3,
                                     "gated": "False", "regressions": ""}]
    assert len(A.scored(rows)) == 2, A.scored(rows)
    assert A.regression_summary(rows)["ungated"] == 1
    # Only the checkpoint's own spec ran: no regression figures, but its own-spec verdict counts.
    rows.append({"condition": "x", "chain": 1, "checkpoint": 4, "gated": "checkpoint",
                 "iso_pass": "True", "regressions": ""})
    assert len(A.scored(rows)) == 2, A.scored(rows)
    assert A.regression_summary(rows)["checkpoint_only"] == 1
    assert A.own_spec_pass(rows)[0] >= 1


def test_scored_drops_invalid():
    rows = _rows("x", 1, [0, 0]) + [{"condition": "x", "chain": 1, "checkpoint": 3,
                                     "gate_invalid": True, "regressions": 0}]
    assert len(A.scored(rows)) == 2


def test_bootstrap_slope_point():
    # regressions rise 0,1,2,3 over checkpoints on two identical chains -> slope +1
    rows = _rows("x", 1, [0, 1, 2, 3]) + _rows("x", 2, [0, 1, 2, 3])
    p, lo, hi = A.bootstrap_slope(A.series_by_chain(rows, "regressions"))
    _approx(p, 1.0)
    assert lo <= p <= hi


def test_bootstrap_diff_slope():
    a = _rows("A", 1, [0, 1, 2, 3]) + _rows("A", 2, [0, 1, 2, 3])   # slope +1
    b = _rows("B", 1, [1, 1, 1, 1]) + _rows("B", 2, [1, 1, 1, 1])   # slope 0
    p, lo, hi = A.bootstrap_diff_slope(a, b, "regressions")
    _approx(p, 1.0)
    assert lo > 0, f"expected CI to exclude 0 (rising vs flat), got [{lo},{hi}]"


def test_phase_means():
    order, vals = A.phase_means(_rows("x", 1, [0, 2, 4]), "regressions")
    assert order == ["early", "mid", "late"]
    _approx(vals[0], 0.0); _approx(vals[1], 2.0); _approx(vals[2], 4.0)


def _cost_rows(cond, chains, cost):
    out = []
    for ch in range(1, chains + 1):
        for r in _rows(cond, ch, [0, 0, 0]):
            out.append({**r, "cost_usd": cost(ch), "run_id": "R"})
    return out


def test_chain_rank_and_chain_values_csv():
    import csv
    import os
    import tempfile
    a = _cost_rows("gated", 6, lambda c: 2.0 + c / 100)      # every gated chain costs more
    b = _cost_rows("just-solve", 6, lambda c: 1.0 + c / 100)
    res = A.chain_rank(a, b, "cost_usd")
    assert res["n_a"] == 6 and res["p_ab"] == 1.0 and res["p_greater"] < 0.01, res
    with tempfile.TemporaryDirectory() as d:
        path = A.write_chain_values(a + b, d)
        rows = list(csv.DictReader(open(path)))
        assert len(rows) == 12 and {r["condition"] for r in rows} == {"gated", "just-solve"}
        assert "cost_usd" in rows[0] and set(A.rank_fields()) <= set(rows[0])
        g1 = next(r for r in rows if r["condition"] == "gated" and r["chain"] == "1")
        _approx(float(g1["cost_usd"]), 2.01)
        # the between-condition table carries the rank columns and judges levels by rank
        out = A.write_summary(a + b, "R", [1.0], d)
        text = open(out).read()
        assert "chain rank test" in text and "| p Holm | by | exp |" in text, text
        line = next(ln for ln in text.splitlines() if ln.startswith("| cost_usd |"))
        assert "| rank |" in line, line
    assert os.path.basename(path) == "chain_values.csv"



def test_analysis_preflight_distinguishes_unset_from_broken():
    """Unset is a choice; configured-but-missing is a mistake. Conflating them is how an
    incomplete analysis comes to look like a clean result."""
    from . import analyze
    real = __import__("shutil").which("python3") or "/bin/sh"

    # all unset -> warns, never fatal, and records the blanks for summary.md
    lines = analyze.analysis_preflight({}, {"frontend": {"jscpd_format": "ts"}})
    body = "\n".join(lines)
    assert "## Tooling" in body and "NOT a zero" in body, body
    for key in ("pmd", "ck", "jscpd", "astgrep"):
        assert f"`{key}`" in body, (key, body)

    # a layer with no jscpd_format is reported too — jscpd present but unusable for it
    lines = analyze.analysis_preflight({"jscpd": real}, {"backend": {}})
    assert "jscpd_format[backend]" in "\n".join(lines)

    # configured but absent -> SystemExit(2)
    for tools in ({"pmd": "/nonexistent/pmd"}, {"jscpd": "/nonexistent/jscpd"},
                  {"ck": "/nonexistent/ck.jar", "java": real}):
        try:
            analyze.analysis_preflight(tools, {})
            raise AssertionError(f"expected SystemExit for {tools}")
        except SystemExit as e:
            assert e.code == 2, e.code

    # present but its companion is missing is ALSO a misconfiguration (pmd without its ruleset)
    try:
        analyze.analysis_preflight({"pmd": real}, {})
        raise AssertionError("expected SystemExit for pmd without pmd_metrics_rules")
    except SystemExit as e:
        assert e.code == 2, e.code


def test_run_preflight_reports_everything_at_once():
    """A run costs hours and money, so every blocker is listed in ONE failure."""
    import os
    from . import run_experiment as rx
    saved = os.environ.pop(rx.OAUTH_TOKEN_ENV, None)
    try:
        cfg = {"app": {"repo": "/nonexistent/stack", "port": 0},
               "isolation": {}, "impact_gate": {"enabled": False}, "tools": {}}
        try:
            rx.preflight(cfg, "just-solve")
            raise AssertionError("expected SystemExit")
        except SystemExit as e:
            assert e.code == 2, e.code
    finally:
        if saved is not None:
            os.environ[rx.OAUTH_TOKEN_ENV] = saved


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"OK — {len(tests)} tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
