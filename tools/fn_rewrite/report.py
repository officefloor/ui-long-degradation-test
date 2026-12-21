"""What the re-edited settled lines were, per stack and layer, from measure.py's CSVs.

    python tools/fn_rewrite/report.py <dir> [--results results] [--condition just-solve] [--out report.md]

Sections:
  1. Check: the per-checkpoint removed / settled / touched totals against the harness's
     <layer>_reedit_lines_* columns in results/<run>/analysis/records.concat.csv, and each chain's
     pooled re-edit rate against harness.ranktest.chain_values (the value the overview tests).
  2. Composition: of the settled lines each stack's checkpoints removed (final phase), the share
     that went as edits inside a kept function, in-place rewrites, replaced functions (renamed /
     moved / deleted), comments, declarations and imports. Then the same over ADDITIVE checkpoints
     only, the ones that are not meant to change existing behaviour.
  3. Rate decomposition: the harness's re-edit rate (settled / touched, pooled per chain) is the sum
     of one component per group. Each component is rank-tested between the arms of every declared
     contrast (exact Mann-Whitney, harness.ranktest, two-sided since no component was
     pre-registered, Holm within the table), so the table shows which group carries the difference.
  4. Functions: how many pre-existing functions lost settled lines per checkpoint, by kind, and how
     much of an edited function went.
"""
from __future__ import annotations

import argparse
import csv
import os
import statistics
import sys
from collections import defaultdict

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import ranktest as RT  # noqa: E402
from harness.overview import CONTRASTS, CONTRAST_SPEC  # noqa: E402

from measure import KINDS, FN_KINDS  # noqa: E402

GROUPS = [
    ("edited in place", ["edited"]),
    ("rewritten in place", ["rewritten"]),
    ("replaced", ["renamed", "moved", "deleted"]),
    ("comments", ["outside_comment"]),
    ("declarations", ["outside_other", "outside_annotation"]),
    ("imports", ["outside_import"]),
    ("unparsed", ["unparsed"]),
]
FN_GROUPS = GROUPS[:3]
LAYER_OF = {"backend": ["backend"], "framework": ["frontend"], "control": ["backend", "frontend"]}


def num(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def pct(a, b) -> str:
    return "—" if not b else f"{100 * a / b:.0f}%"


def check(rows, results: str) -> list[str]:
    md = ["## 1. Check against the harness", "",
          "| stack | run | checkpoint × layer rows | matched | mismatched | chains | max \\|Δ\\| pooled rate |",
          "|---|---|---:|---:|---:|---:|---:|"]
    by_run = defaultdict(list)
    for r in rows:
        by_run[(r["stack"], r["run_id"])].append(r)
    for (stack, run), rs in sorted(by_run.items()):
        path = os.path.join(results, run, "analysis", "records.concat.csv")
        if not os.path.isfile(path):
            md.append(f"| {stack} | {run} | {len(rs)} | — | — | — | not analysed yet |")
            continue
        with open(path) as fh:
            rec = list(csv.DictReader(fh))
        idx = {(r["condition"], str(r["chain"]), str(r["checkpoint"])): r for r in rec}
        ok = bad = 0
        for r in rs:
            h = idx.get((r["condition"], str(r["chain"]), str(r["checkpoint"])))
            if h is None:
                bad += 1
                continue
            same = all(int(num(h.get(f"{r['layer']}_reedit_lines_{f}"))) == int(num(r[f]))
                       for f in ("removed", "settled", "touched"))
            ok += same
            bad += not same
        worst, n_ch = 0.0, 0
        for lyr in ("backend", "frontend"):
            f = f"{lyr}_reedit_lines_rate"
            mine = chain_component(rs, lyr, None)
            for cond in {c for c, _ch in mine}:
                hv = RT.chain_values([r for r in rec if r["condition"] == cond], f,
                                     {f: (f"{lyr}_reedit_lines_settled", f"{lyr}_reedit_lines_touched")})
                for (c, ch), v in mine.items():
                    h = hv.get((run, str(ch))) if c == cond else None
                    if h is None:
                        continue
                    worst = max(worst, abs(h - v))
                    n_ch += lyr == "backend"
        md.append(f"| {stack} | {run} | {len(rs)} | {ok} | {bad} | {n_ch} | {worst:.2g} |")
    return md + ["", "`mismatched` must be 0 and the pooled-rate difference 0: these are the harness's own "
                 "re-edit numbers, only split by what the lines were.", ""]


def chain_component(rows, layer, kinds) -> dict:
    """(condition, chain) -> Σ settled (of `kinds`; all when None) / Σ touched, final phase, pooled."""
    s, t = defaultdict(float), defaultdict(float)
    for r in rows:
        if r["layer"] != layer or r["phase"] != "late":
            continue
        key = (r["condition"], r["chain"])
        t[key] += num(r["touched"])
        s[key] += num(r["settled"]) if kinds is None else sum(num(r[f"settled_{k}"]) for k in kinds)
    return {k: s[k] / t[k] for k in t if t[k] > 0}


def composition(rows, stacks, title, keep) -> list[str]:
    md = [title, "",
          "| stack | layer | checkpoints | settled lines | re-edit rate | " + " | ".join(g for g, _ in GROUPS)
          + " | in functions: kept · rewritten · replaced |",
          "|---|---|---:|---:|---:|" + "---:|" * len(GROUPS) + "---|"]
    for s in stacks:
        for lyr in ("backend", "frontend"):
            rs = [r for r in rows if r["stack"] == s and r["layer"] == lyr and r["phase"] == "late" and keep(r)]
            if not rs:
                continue
            sett = sum(num(r["settled"]) for r in rs)
            touched = sum(num(r["touched"]) for r in rs)
            g = {name: sum(num(r[f"settled_{k}"]) for r in rs for k in ks) for name, ks in GROUPS}
            fn_tot = sum(g[n] for n, _ in FN_GROUPS)
            inner = " · ".join(pct(g[n], fn_tot) for n, _ in FN_GROUPS)
            md.append(f"| {s} | {lyr} | {len(rs)} | {int(sett):,} | {pct(sett, touched)} | "
                      + " | ".join(pct(g[n], sett) for n, _ in GROUPS) + f" | {inner} |")
    return md + [""]


def decomposition(rows, stacks) -> list[str]:
    md = ["## 3. Which group carries the difference: the re-edit rate, decomposed", "",
          "Each chain's pooled re-edit rate (settled / touched, final phase) is split into one component per group; "
          "the components add up to the rate. A and B are each arm's chain median, P(A>B) the chance a chain of A "
          "beats one of B. p is two-sided (no component was pre-registered), Holm across the table's rows.", ""]
    for kind, a, b in CONTRASTS:
        if a not in stacks or b not in stacks:
            continue
        if kind not in LAYER_OF or (kind, a, b) not in CONTRAST_SPEC:
            continue
        for lyr in LAYER_OF[kind]:
            ra = [r for r in rows if r["stack"] == a]
            rb = [r for r in rows if r["stack"] == b]
            items = [("re-edit rate (total)", None)] + GROUPS
            res = []
            for name, ks in items:
                va = list(chain_component(ra, lyr, ks).values())
                vb = list(chain_component(rb, lyr, ks).values())
                res.append((name, RT.mann_whitney(va, vb)))
            adj = RT.holm([x["p_two"] if x["p_two"] is not None and min(x["n_a"], x["n_b"]) >= RT.MIN_CHAINS
                           else None for _n, x in res])
            md += [f"### {kind}: {a} (A) vs {b} (B) — {lyr}", "",
                   "| component | A median | B median | A − B | P(A>B) | p | p Holm |",
                   "|---|---:|---:|---:|---:|---:|---:|"]
            for (name, x), pa in zip(res, adj):
                if x["median_a"] is None or x["median_b"] is None:
                    continue
                md.append(f"| {name} | {x['median_a']:.4f} | {x['median_b']:.4f} | {x['median_a'] - x['median_b']:+.4f} | "
                          f"{x['p_ab']:.2f} | {RT.fmt_p(x['p_two'])} | {RT.fmt_p(pa)} |")
            md.append("")
    return md


def functions(fn_rows, ck_rows, stacks) -> list[str]:
    md = ["## 4. Functions that lost settled lines (final phase)", "",
          "Per 100 checkpoints, how many pre-existing functions lost at least one settled line, by what became of them; "
          "and for an edited (kept) function, the median share of its own lines removed and its median size.", "",
          "| stack | layer | checkpoints | " + " | ".join(FN_KINDS) + " | edited: median share removed | edited: median own lines | rewritten: median own lines |",
          "|---|---|---:|" + "---:|" * len(FN_KINDS) + "---:|---:|---:|"]
    late = {(r["stack"], r["condition"], r["chain"], r["checkpoint"]) for r in ck_rows if r["phase"] == "late"}
    for s in stacks:
        for lyr in ("backend", "frontend"):
            n_cp = sum(1 for r in ck_rows if r["stack"] == s and r["layer"] == lyr and r["phase"] == "late")
            fs = [f for f in fn_rows if f["stack"] == s and f["layer"] == lyr and num(f["settled"]) > 0
                  and (f["stack"], f["condition"], f["chain"], f["checkpoint"]) in late]
            if not n_cp:
                continue
            per = {k: 100 * sum(1 for f in fs if f["kind"] == k) / n_cp for k in FN_KINDS}
            ed = [f for f in fs if f["kind"] == "edited"]
            rw = [f for f in fs if f["kind"] == "rewritten"]
            med = (lambda v: f"{statistics.median(v):.2f}" if v else "—")
            medi = (lambda v: f"{statistics.median(v):.0f}" if v else "—")
            md.append(f"| {s} | {lyr} | {n_cp} | " + " | ".join(f"{per[k]:.0f}" for k in FN_KINDS)
                      + f" | {med([num(f['removed_share']) for f in ed])} | {medi([num(f['own_lines']) for f in ed])}"
                      f" | {medi([num(f['own_lines']) for f in rw])} |")
    return md + [""]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--results", default="results")
    ap.add_argument("--condition", default="just-solve")
    ap.add_argument("--out")
    args = ap.parse_args()
    with open(os.path.join(args.dir, "checkpoints.csv")) as fh:
        ck = [r for r in csv.DictReader(fh) if r["condition"] == args.condition]
    with open(os.path.join(args.dir, "functions.csv")) as fh:
        fn = [r for r in csv.DictReader(fh) if r["condition"] == args.condition]
    order = ["tanstack-officefloor", "tanstack-spring", "angular-officefloor", "angular-spring", "svelte-javalin"]
    stacks = sorted({r["stack"] for r in ck}, key=lambda s: (order.index(s) if s in order else 99, s))
    md = [f"# Re-edited settled lines: edits or rewrites?  (condition `{args.condition}`, final phase)", "",
          "Every settled line a checkpoint removed (the harness's `<layer>_reedit_lines_settled`) is attributed to "
          "the function that held it in the previous checkpoint, and that function classified: **edited in place** "
          "(still there, under half its own lines removed), **rewritten in place** (still there, half or more "
          "replaced), **replaced** (renamed to a similar body, moved to another file, or deleted); or the line was "
          "outside any function: **comments**, **declarations** (fields, record components, type and class headers, "
          "annotations), **imports**. Definitions: tools/fn_rewrite/measure.py.", ""]
    md += check(ck, args.results)
    md += composition(ck, stacks, "## 2a. Composition of the settled lines removed, every checkpoint", lambda r: True)
    md += composition(ck, stacks, "## 2b. The same, additive checkpoints only",
                      lambda r: r["checkpoint_type"] == "additive")
    md += decomposition(ck, stacks)
    md += functions(fn, ck, stacks)
    text = "\n".join(md) + "\n"
    sys.stdout.write(text)
    if args.out:
        with open(args.out, "w") as fh:
            fh.write(text)


if __name__ == "__main__":
    main()
