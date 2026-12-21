"""Selftest for harness.overview pair pre-registration + tiered judging.

Run:  .venv/bin/python -m harness.overview_selftest
Asserts that only pre-registered cross-arm contrasts (plus the gate control) are formed, that the
model is held constant on both sides, and that only `gate`/`architecture` carry expectation marks.
"""
from __future__ import annotations

from . import overview


def _rows():
    arms = ["tanstack-officefloor", "tanstack-spring", "tanstack-mixed", "react-officefloor",
            "angular-officefloor", "angular-spring", "htmx-officefloor", "htmx-spring"]
    rows = []
    # one model for every arm; a second model only for the architecture pair, to test cross-model.
    plan = {a: ["m1"] for a in arms}
    plan["tanstack-officefloor"].append("m2")
    plan["react-officefloor"].append("m2")
    for arm in arms:
        for model in plan[arm]:
            for cond in ("gated", "just-solve"):
                for ch in (1, 2):
                    for cp in range(1, 4):
                        rows.append({"stack": f"officehq-{arm}", "model": model, "run_id": "R",
                                     "condition": cond, "chain": ch, "checkpoint": cp,
                                     "strict_pass": "True", "cost_usd": 0.1,
                                     "frontend_hot_share": 0.2, "frontend_erosion": 0.3,
                                     "backend_erosion": 0.25})
    return rows


def _check():
    rows = _rows()
    prs = overview.pairs(rows)

    # model is constant on both sides of EVERY pair.
    assert all(a[1] == b[1] for _k, a, b in prs), "a pair crossed models"

    kinds = {(k, overview._short(a[0]), overview._short(b[0]), a[1], a[2]) for k, a, b in prs}

    # architecture contrast exists, oriented additive(tanstack) - mutative(react), under BOTH models.
    for m in ("m1", "m2"):
        assert ("architecture", "tanstack-officefloor", "react-officefloor", m, "gated") in kinds, m

    # backend / framework / paradigm contrasts exist (m1 only for the spring/angular/htmx arms).
    assert ("backend", "tanstack-officefloor", "tanstack-spring", "m1", "gated") in kinds
    assert ("backend", "tanstack-officefloor", "tanstack-mixed", "m1", "just-solve") in kinds
    assert ("framework", "tanstack-spring", "angular-spring", "m1", "gated") in kinds
    assert ("paradigm", "tanstack-officefloor", "htmx-officefloor", "m1", "gated") in kinds

    # gate control: same stack, gated vs just-solve.
    assert any(k == "gate" and overview._short(a[0]) == "angular-spring" for k, a, b in prs)

    # UNREGISTERED pairs are NOT formed (vary >1 dimension), in either direction.
    def _formed(x, y):
        return any({overview._short(a[0]), overview._short(b[0])} == {x, y} for _k, a, b in prs)
    assert not _formed("angular-officefloor", "htmx-spring"), "unregistered pair formed"
    assert not _formed("angular-officefloor", "htmx-officefloor"), "unregistered pair formed"
    assert not _formed("react-officefloor", "angular-officefloor"), "unregistered pair formed"
    # no cross-model architecture pair (m1 tanstack vs m2 react, etc.)
    assert not any("architecture" == k and a[1] != b[1] for k, a, b in prs)

    # judge(): architecture and Run B's crossed pairs are marked; paradigm and `mixed` are not.
    out = "\n".join(overview.judge(rows))
    assert "architecture:" in out and "cross-arm verdict (universal metrics)" in out
    for marked in ("backend: tanstack-officefloor/gated − tanstack-spring/gated",
                   "backend: angular-officefloor/gated − angular-spring/gated",
                   "framework: tanstack-officefloor/gated − angular-officefloor/gated",
                   "framework: tanstack-spring/gated − angular-spring/gated"):
        assert f"### {marked}  [m1] — cross-arm verdict" in out, f"not marked: {marked}"
        assert f"### {marked}  [m1] — descriptive" not in out, f"marked AND descriptive: {marked}"
    assert "backend: tanstack-officefloor/gated − tanstack-mixed/gated  [m1] — descriptive" in out
    assert "paradigm: tanstack-spring/gated − htmx-spring/gated  [m1] — descriptive" in out
    # the descriptive tables must NOT carry a predicted/verdict column.
    assert "| metric | tier | A | B | A − B | rel |" in out
    # counter-signals never come from a descriptive contrast.
    for line in out.splitlines():
        if line.startswith("| paradigm:") or "mixed/" in line and line.startswith("| backend:"):
            assert False, f"a descriptive contrast leaked into counter-signals: {line}"

    # The pre-registration is frozen here: editing BACKEND_INJECTION_EXPECTATION after Run B is read
    # must also edit this test, so the change shows in review. Every name was checked against the
    # columns of results/overview/records.all.csv when declared (a typo would never be judged).
    from . import analyze
    cols = {"backend_hot_share", "backend_reedit_lines_rate", "backend_impact_new_files",
            "backend_dup_density", "cost_usd",
            "backend_sig_churn_share", "backend_wmc_max",
            "backend_ccdist_file_gini", "backend_ccdist_file_top1", "backend_ccdist_file_hhi",
            "backend_wmcdist_class_hhi", "backend_cum_change_hhi",
            "backend_total_cc", "backend_pmd_cognitive_total", "backend_ck_wmc_total"}
    assert set(analyze.BACKEND_INJECTION_EXPECTATION) == cols
    fw = analyze.FRAMEWORK_INJECTION_EXPECTATION
    assert all(fw[k] == v for k, v in analyze.ARCH_EXPECTATION.items()), "framework drifted from ARCH"
    assert set(fw) - set(analyze.ARCH_EXPECTATION) == {
        "frontend_ccdist_file_top1", "frontend_ccdist_file_hhi", "frontend_cum_change_hhi"}
    # Run C (declared 2026-12-11, before it ran): the two single-layer declarations together.
    ctl = analyze.CONTROL_EXPECTATION
    assert ctl == {**analyze.BACKEND_INJECTION_EXPECTATION, **fw}, "control drifted from backend+framework"
    assert {(k, a, b) for (k, a, b) in overview.CONTRASTS if k == "control"} == {
        ("control", s, "svelte-javalin") for s in
        ("angular-spring", "tanstack-officefloor", "angular-officefloor", "tanstack-spring")}
    assert all(overview.CONTRAST_SPEC[c] == "CONTROL_EXPECTATION"
               for c in overview.CONTRASTS if c[0] == "control")

    # NOT_JUDGED: correctness and whole-layer erosion are never marked, even where an older
    # declaration (ARCH, GATE) carries them, and are shown as levels beside the contrast instead.
    for f in ("true_regressions", "strict_pass", "frontend_erosion", "backend_erosion"):
        assert f in analyze.NOT_JUDGED
    rows2 = [dict(r, true_regressions=(3 if "officefloor" in r["stack"] else 1),
                  backend_erosion=(0.5 if "officefloor" in r["stack"] else 0.2)) for r in rows]
    out2 = "\n".join(overview.judge(rows2))
    for line in out2.splitlines():
        cells = [c.strip() for c in line.strip("|").split("|")]
        if cells and cells[0] in analyze.NOT_JUDGED:
            assert "match" not in line and "CONTRADICTS" not in line and "no diff" not in line, line
        if line.startswith("| backend:") or line.startswith("| framework:") or line.startswith("| gate:"):
            assert not any(f"| {f} |" in line for f in analyze.NOT_JUDGED), f"judged: {line}"
    assert "Not judged (NOT_JUDGED)" in out2
    assert "| true_regressions | correctness: errors, descriptive only |" in out2
    assert "| backend_erosion | location-blind: reads placement the wrong way |" in out2


def _check_rank_verdict():
    """A declared contrast with ten chains a side is judged by the chain rank test; with two
    chains a side it falls back to the level, and says so."""
    def arm(stack, chains, hot):
        rows = []
        for ch in range(1, chains + 1):
            for cp in range(1, 10):
                rows.append({"stack": f"officehq-{stack}", "model": "m", "run_id": "R", "condition": "just-solve",
                             "chain": str(ch), "checkpoint": str(cp), "phase": "late" if cp > 6 else "early",
                             "backend_hot_share": str(hot(ch)), "cost_usd": "1.0"})
        return rows

    def row(rows, field):
        out = "\n".join(overview.judge(rows))
        return out, next(ln for ln in out.splitlines() if ln.startswith(f"| {field} |"))

    # OfficeFloor's hot share lower in every chain: predicted lower -> match, by rank.
    _o, line = row(arm("tanstack-officefloor", 10, lambda c: 0.20 + c / 1000)
                   + arm("tanstack-spring", 10, lambda c: 0.40 + c / 1000), "backend_hot_share")
    assert "| rank | match |" in line, line
    # Spring's lower instead: the opposite, by rank, and a counter-signal carrying its p.
    out, line = row(arm("tanstack-officefloor", 10, lambda c: 0.40 + c / 1000)
                    + arm("tanstack-spring", 10, lambda c: 0.20 + c / 1000), "backend_hot_share")
    assert "| rank | CONTRADICTS |" in line, line
    assert any(ln.startswith("| backend: ") and "| backend_hot_share |" in ln and "the opposite" in ln
               for ln in out.splitlines()), out
    # Two chains a side: no rank verdict is possible, the level decides and the row says `level`.
    _o, line = row(arm("tanstack-officefloor", 2, lambda c: 0.20)
                   + arm("tanstack-spring", 2, lambda c: 0.40), "backend_hot_share")
    assert "| level | match |" in line, line
    # Cost identical in both arms: predicted higher, no difference found -> `no diff`, by rank.
    _o, line = row(arm("tanstack-officefloor", 10, lambda c: 0.2)
                   + arm("tanstack-spring", 10, lambda c: 0.4), "cost_usd")
    assert "| rank | no diff |" in line, line


def main() -> int:
    _check()
    _check_rank_verdict()
    print("overview selftest: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
