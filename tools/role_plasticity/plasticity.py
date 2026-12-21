"""Chain spread and plasticity ratio R per view, from measure.py's checkpoints.csv.

Uses the harness's own method (harness.conservation): one value per chain = its mean over the
final phase; chain spread = CV of those, with a chain bootstrap; R = spread(B) / spread(A) for the
pre-registered contrasts in harness.overview.CONTRASTS, A being the more additive arm. R > 1 is
what the paper predicts (the less additive arm moves further).

It prints, per contrast, each metric's R under all three views side by side, so a reader sees what
taking out data access and validation does to the result. Contrasts whose two stacks are not both
in the CSV are skipped. Writes Markdown to stdout (and --out FILE if given).

    python tools/role_plasticity/plasticity.py <dir>/checkpoints.csv [--condition just-solve] [--out report.md]
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
from collections import defaultdict

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import conservation as C  # noqa: E402
from harness.overview import CONTRASTS, CONTRAST_SPEC  # noqa: E402

from measure import VIEWS  # noqa: E402

AMOUNT = ["total_cc", "fn_loc", "total_fns"]
PLACEMENT = ["ccdist_file_top1", "ccdist_file_hhi", "ccdist_file_gini", "total_files"]


def chain_values(rows, stack, view, field):
    acc = defaultdict(list)
    for r in rows:
        if r["stack"] == stack and r["view"] == view and r["phase"] == "late" and r[field] not in ("", None):
            acc[r["chain"]].append(float(r[field]))
    return [sum(v) / len(v) for _, v in sorted(acc.items(), key=lambda kv: int(kv[0]))]


def fmt_r(d):
    if d["R"] is None:
        return "—"
    ci = f" [{d['lo']:.2f}, {d['hi']:.2f}]" if d["lo"] is not None else ""
    p = f" {d['p_gt1']:.0%}" if d["p_gt1"] is not None else ""
    return f"{d['R']:.2f}{ci}{p}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("csv")
    ap.add_argument("--condition", default="just-solve")
    ap.add_argument("--out")
    args = ap.parse_args()
    rows = [r for r in csv.DictReader(open(args.csv)) if r["condition"] == args.condition]
    stacks = sorted({r["stack"] for r in rows})
    md = [f"# Backend plasticity by view  (condition `{args.condition}`)", "",
          "R = chain spread(B) / chain spread(A), A the more additive arm; R > 1 is the paper's prediction.",
          "Cell: R [95% CI] P(R>1). Chain spread is the CV of the chains' final-phase means "
          "(harness.conservation). Views: " + ", ".join(f"`{v}`" for v in VIEWS) + ".", ""]

    md += ["## Levels and chain spread per stack", "",
           "| stack | view | chains | " + " | ".join(f"{f} mean (CV)" for f in AMOUNT + PLACEMENT) + " |",
           "|---|---|---:|" + "---:|" * (len(AMOUNT) + len(PLACEMENT))]
    for s in stacks:
        for v in VIEWS:
            cells, n = [], 0
            for f in AMOUNT + PLACEMENT:
                vals = chain_values(rows, s, v, f)
                n = max(n, len(vals))
                cs = C.chain_spread(vals) if vals else {"mean": None, "cv": None}
                if cs["mean"] is None:
                    cells.append("—")
                else:
                    spread = "—" if cs["cv"] is None else f"{cs['cv']:.0%}"
                    cells.append(f"{cs['mean']:,.3g} ({spread})")
            md.append(f"| {s} | {v} | {n} | " + " | ".join(cells) + " |")
    md.append("")

    for kind, a, b in CONTRASTS:
        if a not in stacks or b not in stacks:
            continue
        declared = "declared" if (kind, a, b) in CONTRAST_SPEC else "descriptive"
        md += [f"## {kind}: {a} (A, more additive) vs {b} (B)  [{declared}]", "",
               "| family | metric | " + " | ".join(f"R `{v}`" for v in VIEWS) + " |",
               "|---|---|" + "---|" * len(VIEWS)]
        for fam, fields in (("amount", AMOUNT), ("placement", PLACEMENT)):
            for f in fields:
                cells = []
                for v in VIEWS:
                    va, vb = chain_values(rows, a, v, f), chain_values(rows, b, v, f)
                    if len(va) < 2 or len(vb) < 2:
                        cells.append("—")
                        continue
                    cells.append(fmt_r(C.ratio(C.chain_spread(vb), C.chain_spread(va), "cv")))
                md.append(f"| {fam} | `{f}` | " + " | ".join(cells) + " |")
        md.append("")

    text = "\n".join(md) + "\n"
    sys.stdout.write(text)
    if args.out:
        with open(args.out, "w") as fh:
            fh.write(text)


if __name__ == "__main__":
    main()
