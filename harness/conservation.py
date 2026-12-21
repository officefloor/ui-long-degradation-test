"""Conserved amount, negotiable placement: the predecessor's test, carried into this harness.

THE CLAIM (Sagenschneider 2026, *Conserved amount, negotiable placement*,
https://doi.org/10.5281/zenodo.23190619, from spring-petclinic-rest-long-degradation-test): a fixed
task carries a roughly fixed AMOUNT of complexity, so what an architecture or an intervention
changes is where the complexity is PLACED. Amount metrics should therefore barely spread, and
placement metrics should spread more, and more for one architecture than the other.

THE METRIC FAMILIES are the paper's (its Table 4), per layer, as this harness names the columns:
amount (6), placement (11), and the three arrangement metrics the paper reports because they do
NOT separate the architectures. A metric a layer does not carry (Halstead, PMD and CK are
Java-only; the node and propagation metrics read the Java call graph) is skipped for that layer,
never reported as zero.

TWO SPREADS, because the paper's needs something these runs may not have:

  * the paper's INTERVENTION SPREAD `S` is the range of the per-condition means divided by their
    mean: how far different instructions moved one architecture. It needs two or more
    conditions, and the plasticity ratio `R` = S(B) / S(A) needs two architectures that met the
    same conditions. Computed when the data has them.
  * the CHAIN SPREAD is the same question asked of ONE condition: how far ten chains given the
    same prompt ended apart, as the coefficient of variation of the chain means (the relative
    range is shown beside it). It answers "how negotiable is this placement when nothing pushes
    on it", which is not what `S` answers, and is labelled so wherever it is printed.

Each chain contributes ONE value per metric, its mean over the final phase (the `late` third of
its checkpoints, as `phase` is recorded), as the paper's per-run final-phase means do. Intervals
are a cluster bootstrap over chains (chains resampled with replacement within each cell), at a
fixed seed so a table is reproducible, as in the paper. With ten chains a side, read an interval
as the honest width of the claim, not as a test that has been multiplicity-corrected.
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Iterable, Optional

import numpy as np

SEED = 20261123
BOOT = 10_000
LAYERS = ("backend", "frontend")

AMOUNT = ["total_cc", "halstead_volume", "source_loc", "total_fns", "pmd_cognitive_total",
          "ck_wmc_total"]
PLACEMENT = ["cum_change_top1", "cum_change_entropy_norm", "cum_change_hhi", "ccdist_file_top1",
             "ck_cbo_mean", "ccdist_file_gini", "total_files", "ccdist_file_hhi",
             "node_cc_median", "wmcdist_class_hhi", "propagation_cost"]
NON_SEPARATING = ["ck_lcom_mean", "ccdist_fn_gini", "cogdist_fn_gini"]
FAMILIES = [("amount", AMOUNT), ("placement", PLACEMENT), ("does not separate", NON_SEPARATING)]


def _f(x) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return math.nan
    return v


def _chain_key(rows: list[dict]):
    """Chains are numbered per run, so "chain 1" of two runs is two chains. Rows of one run are
    keyed by chain (as they always were). Rows of several runs, which a caller should not pass
    but might, are keyed "<run_id>/<chain>" so their chains are never merged."""
    multi = len({r.get("run_id") for r in rows}) > 1
    return (lambda r: f"{r.get('run_id')}/{r.get('chain')}") if multi else (lambda r: r.get("chain"))


def final_phase(rows: list[dict]) -> list[dict]:
    """The `late` rows; a chain without phase labels falls back to its last third by index."""
    late = [r for r in rows if (r.get("phase") or "") == "late"]
    if late:
        return late
    key = _chain_key(rows)
    by_chain: dict = defaultdict(list)
    for r in rows:
        by_chain[key(r)].append(r)
    out = []
    for rs in by_chain.values():
        n = max(int(_f(r.get("checkpoint")) or 0) for r in rs) or 1
        out += [r for r in rs if int(_f(r.get("checkpoint")) or 0) > 2 * n / 3]
    return out


def chain_means(rows: list[dict], field: str) -> dict:
    """chain -> mean of `field` over that chain's final phase (chains with no value omitted).
    A chain is (run, chain): see `_chain_key`."""
    key = _chain_key(rows)
    acc: dict = defaultdict(list)
    for r in final_phase(rows):
        v = _f(r.get(field))
        if not math.isnan(v):
            acc[key(r)].append(v)
    return {c: sum(v) / len(v) for c, v in acc.items() if v}


def cv(vals: Iterable[float]) -> Optional[float]:
    v = np.asarray(list(vals), dtype=float)
    if v.size < 2 or abs(v.mean()) < 1e-12:
        return None
    return float(v.std() / abs(v.mean()))


def rel_range(vals: Iterable[float]) -> Optional[float]:
    v = np.asarray(list(vals), dtype=float)
    if v.size < 2 or abs(v.mean()) < 1e-12:
        return None
    return float((v.max() - v.min()) / abs(v.mean()))


def _rng() -> np.random.Generator:
    return np.random.default_rng(SEED)


def _boot_cv(vals: list[float], rng: np.random.Generator, B: int = BOOT) -> np.ndarray:
    """B bootstrap replicates of the chain CV (chains resampled with replacement)."""
    v = np.asarray(vals, dtype=float)
    s = v[rng.integers(0, v.size, size=(B, v.size))]
    m = s.mean(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        return s.std(axis=1) / np.abs(m)


def chain_spread(vals: list[float], rng: Optional[np.random.Generator] = None) -> dict:
    """The chain spread of one cell: CV with a 95% chain-bootstrap interval, and the relative range."""
    point = cv(vals)
    out = {"n": len(vals), "mean": float(np.mean(vals)) if vals else None, "cv": point,
           "lo": None, "hi": None, "rel_range": rel_range(vals), "_boot": None}
    if point is None:
        return out
    b = _boot_cv(vals, rng or _rng())
    b = b[np.isfinite(b)]
    out["_boot"] = b
    out["lo"], out["hi"] = (float(np.percentile(b, 2.5)), float(np.percentile(b, 97.5))) if b.size else (None, None)
    return out


def intervention_spread(cells: dict, rng: Optional[np.random.Generator] = None) -> dict:
    """The paper's S over condition cells {condition: [chain values]}: range of the cell means
    divided by their mean, with chains resampled within each cell."""
    cells = {c: np.asarray(v, dtype=float) for c, v in cells.items() if len(v)}
    if len(cells) < 2:
        return {"S": None, "lo": None, "hi": None, "_boot": None, "conditions": sorted(cells)}
    means = np.array([v.mean() for v in cells.values()])
    if abs(means.mean()) < 1e-12:
        return {"S": None, "lo": None, "hi": None, "_boot": None, "conditions": sorted(cells)}
    point = float((means.max() - means.min()) / abs(means.mean()))
    rng = rng or _rng()
    reps = np.stack([v[rng.integers(0, v.size, size=(BOOT, v.size))].mean(axis=1)
                     for v in cells.values()], axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        b = (reps.max(axis=1) - reps.min(axis=1)) / np.abs(reps.mean(axis=1))
    b = b[np.isfinite(b)]
    return {"S": point, "lo": float(np.percentile(b, 2.5)), "hi": float(np.percentile(b, 97.5)),
            "_boot": b, "conditions": sorted(cells)}


def ratio(num: dict, den: dict, key: str) -> dict:
    """R = num[key] / den[key], with a percentile interval from the two independent bootstraps
    (replicate i over replicate i) and the share of replicates above parity, as in the paper."""
    a, b = num.get(key), den.get(key)
    if a is None or b is None or b <= 0:
        return {"R": None, "lo": None, "hi": None, "p_gt1": None}
    ba, bb = num.get("_boot"), den.get("_boot")
    out = {"R": a / b, "lo": None, "hi": None, "p_gt1": None}
    if ba is not None and bb is not None and ba.size and bb.size:
        n = min(ba.size, bb.size)
        # The arms are independent samples, so replicate i of one must not be tied to replicate i
        # of the other: two bootstraps drawn from the same seed resample the same chain indices,
        # and pairing them would couple the arms by chain NUMBER, which means nothing (with
        # identical arms it gives R = 1 in every replicate). A seeded permutation decouples them.
        bb = bb[np.random.default_rng(SEED + 1).permutation(bb.size)]
        with np.errstate(divide="ignore", invalid="ignore"):
            r = ba[:n] / bb[:n]
        r = r[np.isfinite(r)]
        if r.size:
            out.update(lo=float(np.percentile(r, 2.5)), hi=float(np.percentile(r, 97.5)),
                       p_gt1=float((r > 1).mean()))
    return out


def _fmt(v, nd=3) -> str:
    return "—" if v is None else f"{v:.{nd}g}"


def _pct(v) -> str:
    return "—" if v is None else f"{100 * v:.0f}%"


def _ci(lo, hi, pct=True) -> str:
    if lo is None or hi is None:
        return ""
    return f" [{_pct(lo)}, {_pct(hi)}]" if pct else f" [{lo:.2f}, {hi:.2f}]"


# ── per run (harness.analyze) ────────────────────────────────────────────────────────────────


def run_markdown(by_cond: dict) -> list[str]:
    """summary.md section for ONE run: each condition's chain spread per layer and family, and
    the paper's intervention spread S when the run holds two or more conditions."""
    L = ["## Conservation: amount against placement", "",
         "The predecessor's test (Sagenschneider 2026, *Conserved amount, negotiable placement*): "
         "a fixed task carries a roughly fixed amount of complexity, so amount metrics should "
         "barely spread while placement metrics spread more. Each chain contributes its "
         "final-phase (`late`) mean. **Chain spread** is the coefficient of variation of those "
         "ten means, with a 95% chain-bootstrap interval, and the relative range "
         "((max − min) / mean) beside it: how far chains given the SAME prompt ended apart. It "
         "is not the paper's intervention spread `S`, which needs several conditions (below "
         "when present) and is compared between architectures in the overview. A metric the "
         "layer does not carry is omitted, never zero. See `harness/conservation.py`.", ""]
    rng = _rng()
    for cond in sorted(by_cond):
        rows = by_cond[cond]
        for lyr in LAYERS:
            table, fam_cvs = [], defaultdict(list)
            for fam, metrics in FAMILIES:
                for m in metrics:
                    vals = list(chain_means(rows, f"{lyr}_{m}").values())
                    if len(vals) < 2:
                        continue
                    sp = chain_spread(vals, rng)
                    if sp["cv"] is None:
                        continue
                    fam_cvs[fam].append(sp["cv"])
                    table.append(f"| {fam} | `{m}` | {sp['n']} | {_fmt(sp['mean'], 4)} | "
                                 f"{_pct(sp['cv'])}{_ci(sp['lo'], sp['hi'])} | {_pct(sp['rel_range'])} |")
            if not table:
                continue
            L += [f"### condition `{cond}`, {lyr}", "",
                  "| family | metric | chains | final-phase mean | chain CV [95% CI] | relative range |",
                  "|---|---|---:|---:|---:|---:|"] + table + [""]
            parts = []
            for fam, _ in FAMILIES:
                v = fam_cvs.get(fam)
                if v:
                    parts.append(f"{fam}: median CV {_pct(float(np.median(v)))} "
                                 f"(range {_pct(min(v))}–{_pct(max(v))}, {len(v)} "
                                 f"metric{'' if len(v) == 1 else 's'})")
            L += ["- " + "; ".join(parts), ""]

    if len(by_cond) >= 2:
        L += ["### Intervention spread `S` across this run's conditions", "",
              f"Conditions: {', '.join(sorted(by_cond))}. `S` = range of the condition means / their "
              "mean, chains resampled within each condition. The plasticity ratio `R` needs a second "
              "architecture and is in the overview.", ""]
        for lyr in LAYERS:
            table = []
            for fam, metrics in FAMILIES:
                for m in metrics:
                    cells = {c: list(chain_means(by_cond[c], f"{lyr}_{m}").values()) for c in by_cond}
                    s = intervention_spread(cells, rng)
                    if s["S"] is not None:
                        table.append(f"| {fam} | `{m}` | {_pct(s['S'])}{_ci(s['lo'], s['hi'])} |")
            if table:
                L += [f"**{lyr}**", "", "| family | metric | S [95% CI] |", "|---|---|---:|"] + table + [""]
    return L


# ── across runs (harness.overview) ───────────────────────────────────────────────────────────


def overview_markdown(rows: list[dict], labels: dict, pairs: list,
                      cell_rows: Optional[list[dict]] = None) -> list[str]:
    """overview.md section: every series' chain spread side by side, then for each
    pre-registered contrast the ratio of the two arms' spreads (chain spread for each shared
    condition; the paper's S and R when both arms share two or more conditions).

    `labels` maps (stack, model, condition, run_id) -> series label; `pairs` is overview.pairs():
    [(kind, (stack, model, condition) A, (stack, model, condition) B)]. R is oriented B / A: a
    contrast's A is its more-additive side, so R > 1 reads as the paper's does, the less additive
    architecture's placement moving further.

    `cell_rows` are the rows the contrasts use: one run per (stack, model, condition)
    (overview.contrast_rows). The per-series table always reads every row. Without `cell_rows` the
    cells fall back to `rows`, and an arm holding several runs is then pooled. Its chains are kept
    apart (`_chain_key`), but its runs are still mixed, so the overview always passes them."""
    by_series: dict = defaultdict(list)
    by_cell: dict = defaultdict(list)            # (stack, model, condition) -> rows of one run
    for r in rows:
        key = (r["stack"], r.get("model") or "?", r.get("condition") or "?", r.get("run_id") or "?")
        by_series[labels[key]].append(r)
    for r in (rows if cell_rows is None else cell_rows):
        by_cell[(r["stack"], r.get("model") or "?", r.get("condition") or "?")].append(r)
    order = sorted(by_series)
    rng = _rng()

    L = ["## Conservation: amount against placement", "",
         "The predecessor's test (Sagenschneider 2026). **Chain spread** = coefficient of variation "
         "of the ten chains' final-phase means, within one series: how far chains given the same "
         "prompt ended apart. Amount metrics should spread little; placement metrics more. "
         "`—` = the series does not carry the metric. Spreads are only comparable WITHIN a layer, "
         "and between two series only as the declared contrasts below; see `harness/conservation.py`.", ""]
    for lyr in LAYERS:
        body = []
        for fam, metrics in FAMILIES:
            for m in metrics:
                cells = []
                for lab in order:
                    vals = list(chain_means(by_series[lab], f"{lyr}_{m}").values())
                    c = cv(vals) if len(vals) >= 2 else None
                    cells.append(f"{_pct(c)} ({len(vals)})" if c is not None else "—")
                if any(c != "—" for c in cells):
                    body.append(f"| {fam} | `{m}` | " + " | ".join(cells) + " |")
        if body:
            L += [f"### Chain spread, {lyr}  (CV, chains in brackets)", "",
                  "| family | metric | " + " | ".join(order) + " |",
                  "|---|---|" + "---:|" * len(order)] + body + [""]

    # The plasticity ratio over the declared contrasts only.
    contrast_lines = []
    done = set()
    for kind, a, b in pairs:
        if kind == "gate":
            continue
        sa, sb = a[0], b[0]
        model = a[1]
        if (kind, sa, sb, model) in done:
            continue
        done.add((kind, sa, sb, model))
        conds_a = {k[2] for k in by_cell if k[0] == sa and k[1] == model}
        conds_b = {k[2] for k in by_cell if k[0] == sb and k[1] == model}
        shared = sorted(conds_a & conds_b)
        head = f"#### {kind}: {sb.replace('officehq-', '')} / {sa.replace('officehq-', '')}"
        for lyr in LAYERS:
            body, above = [], {"placement": [0, 0], "amount": [0, 0]}
            for fam, metrics in FAMILIES:
                for m in metrics:
                    f = f"{lyr}_{m}"
                    for c in shared:
                        va = list(chain_means(by_cell[(sa, model, c)], f).values())
                        vb = list(chain_means(by_cell[(sb, model, c)], f).values())
                        if len(va) < 2 or len(vb) < 2:
                            continue
                        spa, spb = chain_spread(va, rng), chain_spread(vb, rng)
                        r = ratio(spb, spa, "cv")
                        if r["R"] is None:
                            continue
                        if fam in above and r["lo"] is not None:
                            above[fam][0] += r["lo"] > 1
                            above[fam][1] += 1
                        body.append(f"| {fam} | `{m}` | chain, `{c}` | {_pct(spb['cv'])} | {_pct(spa['cv'])} | "
                                    f"{r['R']:.2f}{_ci(r['lo'], r['hi'], pct=False)} | {_pct(r['p_gt1'])} |")
                    if len(shared) >= 2:
                        ca = {c: list(chain_means(by_cell[(sa, model, c)], f).values()) for c in shared}
                        cb = {c: list(chain_means(by_cell[(sb, model, c)], f).values()) for c in shared}
                        ia, ib = intervention_spread(ca, rng), intervention_spread(cb, rng)
                        r = ratio(ib, ia, "S")
                        if r["R"] is not None:
                            body.append(f"| {fam} | `{m}` | **S** over {len(shared)} conditions | {_pct(ib['S'])} | "
                                        f"{_pct(ia['S'])} | {r['R']:.2f}{_ci(r['lo'], r['hi'], pct=False)} | "
                                        f"{_pct(r['p_gt1'])} |")
            if body:
                contrast_lines += [f"{head} — {lyr}", "",
                                   f"| family | metric | spread | {sb.replace('officehq-', '')} | "
                                   f"{sa.replace('officehq-', '')} | R [95% CI] | P(R>1) |",
                                   "|---|---|---|---:|---:|---:|---:|"] + body + [""]
                p, a_ = above["placement"], above["amount"]
                contrast_lines += [f"- chain-spread R with the whole 95% interval above 1, counted over "
                                   f"(metric, condition): placement {p[0]} of {p[1]}, amount "
                                   f"{a_[0]} of {a_[1]}", ""]
    L += ["### Plasticity ratio over the declared contrasts", "",
          "R = spread(B) / spread(A), A being the contrast's more-additive arm, so R > 1 means the "
          "less additive arm's metric moved further, as in the paper. Formed only for the "
          "pre-registered contrasts (`overview.CONTRASTS`): an R between two arms that differ in "
          "several dimensions could be attributed to none of them. Two series that are not a "
          "declared contrast are compared only side by side, in the tables above.", ""]
    L += contrast_lines or ["_No declared contrast has both arms analysed yet._", ""]
    return L
