"""Leave-k-out robustness of the plasticity ratio R: does a contrast's R rest on one or two chains?

R = chain spread(B) / chain spread(A), the coefficient of variation of each arm's chain
final-phase means (harness.conservation), A the more additive arm; R > 1 is the prediction. The
bootstrap interval says how uncertain R is. It does not say whether one runaway chain carries it,
which is what this asks: R is recomputed with every subset of k of the contrast's chains removed
(k = 1, 2; the subsets drawn from both arms together, each arm keeping at least MIN_KEEP chains),
and the report gives, per k, the range of R and the share of drops that leave R on the same side
of 1 as R with every chain. A contrast is

    robust      no drop of up to K_MAX chains moves R across 1
    fragile@k   some drop of k chains moves it across 1 (the smallest such k)

A sensitivity analysis beside the registered numbers, not a new test.

CHAINS ARE NEVER NAMED. Which chains move R most is mostly which chains concentrated far beyond
their siblings, and on the ui runs that is close to naming the classes that grew into black holes,
a confirmatory question of ~/placement-choice-study (its PLAN.md §5: Runs A and B, and C, are its
locked data before the plan-v1 tag). So this reports only how far R moves and how often it
crosses 1. Nothing it prints or returns identifies a chain; the selftest checks that.

Two sources, same method:

    --views CSV      tools/role_plasticity's checkpoints.csv: backend, three views (full,
                     no-data-access, no-data-access-val), the tool's amount and placement metrics
    --overview DIR   results/overview/records.all.csv through harness.overview's own choice of one
                     run per arm (contrast_runs) and pairs: every layer and the conservation
                     families, as the overview's plasticity section reads them

    python tools/role_plasticity/leavek.py [--views CSV] [--overview DIR] [--out report.md]
"""
from __future__ import annotations

import argparse
import csv
import itertools
import os
import sys
from collections import Counter

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import conservation as C  # noqa: E402

K_MAX = 2
MIN_KEEP = 3          # an arm never drops below this many chains (a CV of two says little)
MIN_CHAINS = 5        # contrasts whose arms hold fewer chains are skipped (as the rank test does)


def r_point(va: list[float], vb: list[float]) -> float | None:
    """R = CV(B) / CV(A), exactly as harness.conservation.ratio's point value."""
    ca, cb = C.cv(va), C.cv(vb)
    if ca is None or cb is None or ca <= 0:
        return None
    return cb / ca


def _side(r: float) -> int:
    return (r > 1) - (r < 1)


def leave_k_out(va: list[float], vb: list[float], k_max: int = K_MAX,
                min_keep: int = MIN_KEEP) -> dict | None:
    """R with all chains, then for k = 1..k_max over every way of removing k chains (from either
    arm or both): the number of drops, R's min and max, and the share of drops on R's side of 1.
    Only counts and ranges come back, never which chains were dropped."""
    full = r_point(va, vb)
    if full is None:
        return None
    side = _side(full)
    pool = [("a", i) for i in range(len(va))] + [("b", i) for i in range(len(vb))]
    out = {"R": full, "n_a": len(va), "n_b": len(vb), "by_k": {}, "fragile_at": None}
    for k in range(1, k_max + 1):
        rs = []
        for drop in itertools.combinations(pool, k):
            da = {i for arm, i in drop if arm == "a"}
            db = {i for arm, i in drop if arm == "b"}
            if len(va) - len(da) < min_keep or len(vb) - len(db) < min_keep:
                continue
            r = r_point([v for i, v in enumerate(va) if i not in da],
                        [v for i, v in enumerate(vb) if i not in db])
            if r is not None:
                rs.append(r)
        if not rs:
            continue
        same = sum(_side(r) == side for r in rs) / len(rs)
        out["by_k"][k] = {"drops": len(rs), "min": min(rs), "max": max(rs), "same_side": same}
        if same < 1 and out["fragile_at"] is None:
            out["fragile_at"] = k
    return out


def verdict(res: dict) -> str:
    return "robust" if res["fragile_at"] is None else f"fragile@{res['fragile_at']}"


def category(res: dict) -> str:
    """For the summary: robust in the predicted direction, robust against it, or fragile."""
    if res["fragile_at"] is not None:
        return "fragile"
    return "robust R>1" if res["R"] > 1 else "robust R<1"


CATEGORIES = ("robust R>1", "robust R<1", "fragile")


def row_cells(res: dict) -> list[str]:
    cells = [f"{res['R']:.2f}"]
    for k in range(1, K_MAX + 1):
        d = res["by_k"].get(k)
        cells += ["—", "—"] if d is None else [f"{d['min']:.2f} – {d['max']:.2f}", f"{d['same_side']:.0%}"]
    return cells + [verdict(res)]


HEADER = ("| R | k=1 range | k=1 same side | k=2 range | k=2 same side | verdict |",
          "|---:|---|---:|---|---:|:--:|")


# --- source 1: the role_plasticity views --------------------------------------------------------

def views_values(rows: list[dict], stack: str, view: str, field: str) -> list[float]:
    """Each chain's final-phase mean, in no particular order and with no chain label kept."""
    acc: dict = {}
    for r in rows:
        if r["stack"] == stack and r["view"] == view and r["phase"] == "late" and r[field] not in ("", None):
            acc.setdefault(r["chain"], []).append(float(r[field]))
    return [sum(v) / len(v) for v in acc.values()]


def views_section(rows: list[dict], contrasts, views, amount, placement) -> tuple[list[str], Counter]:
    stacks = {r["stack"] for r in rows}
    L, tally = [], Counter()
    for kind, a, b in contrasts:
        if a not in stacks or b not in stacks:
            continue
        body = []
        for fam, fields in (("amount", amount), ("placement", placement)):
            for f in fields:
                for v in views:
                    va, vb = views_values(rows, a, v, f), views_values(rows, b, v, f)
                    if min(len(va), len(vb)) < MIN_CHAINS:
                        continue
                    res = leave_k_out(va, vb)
                    if res is None:
                        continue
                    tally[(kind, a, b, fam, category(res))] += 1
                    body.append(f"| {fam} | `{f}` | `{v}` | " + " | ".join(row_cells(res)) + " |")
        if body:
            L += [f"### {kind}: {a} (A) vs {b} (B)", "",
                  "| family | metric | view " + HEADER[0], "|---|---|---" + HEADER[1]] + body + [""]
    return L, tally


# --- source 2: the overview's harness metrics -------------------------------------------------

def overview_section(results_overview: str) -> tuple[list[str], Counter]:
    from harness import overview as O
    path = os.path.join(results_overview, "records.all.csv")
    rows = list(csv.DictReader(open(path)))
    chosen = O.contrast_runs(rows)
    crow = O.contrast_rows(rows, chosen)
    cells: dict = {}
    for r in crow:
        cells.setdefault((r["stack"], r.get("model") or "?", r.get("condition") or "?"), []).append(r)
    L, tally, done = [], Counter(), set()
    for kind, a, b in O.pairs(crow):
        if kind == "gate" or (kind, a, b) in done:
            continue
        done.add((kind, a, b))
        ra, rb = cells.get(a, []), cells.get(b, [])
        body = []
        for lyr in C.LAYERS:
            for fam, metrics in C.FAMILIES:
                for m in metrics:
                    f = f"{lyr}_{m}"
                    va, vb = list(C.chain_means(ra, f).values()), list(C.chain_means(rb, f).values())
                    if min(len(va), len(vb)) < MIN_CHAINS:
                        continue
                    res = leave_k_out(va, vb)
                    if res is None:
                        continue
                    tally[(kind, O._short(a[0]), O._short(b[0]), f"{lyr} {fam}", category(res))] += 1
                    body.append(f"| {lyr} | {fam} | `{m}` | " + " | ".join(row_cells(res)) + " |")
        if body:
            L += [f"### {kind}: {O._short(a[0])} (A) vs {O._short(b[0])} (B)  [{a[1]}, {a[2]}]", "",
                  "| layer | family | metric " + HEADER[0], "|---|---|---" + HEADER[1]] + body + [""]
    return L, tally


def summary(tally: Counter) -> list[str]:
    groups = sorted({k[:4] for k in tally})
    L = ["Metrics per contrast and family. **robust R>1**: the prediction holds whichever one or two "
         "chains are dropped; **robust R<1**: it is contradicted whichever are dropped; **fragile**: "
         "one or two chains decide the side. For the amount family, R near 1 (fragile) is what "
         "conservation predicts, so only placement's fragile rows weaken a claim.", "",
         "| contrast | family | " + " | ".join(CATEGORIES) + " |", "|---|---|" + "---:|" * len(CATEGORIES)]
    for kind, a, b, fam in groups:
        L.append(f"| {kind}: {a} vs {b} | {fam} | "
                 + " | ".join(str(tally[(kind, a, b, fam, c)]) for c in CATEGORIES) + " |")
    return L + [""]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--views", help="tools/role_plasticity checkpoints.csv")
    ap.add_argument("--overview", help="results/overview directory (records.all.csv)")
    ap.add_argument("--out")
    a = ap.parse_args()
    if not a.views and not a.overview:
        ap.error("give --views and/or --overview")
    md = ["# Leave-k-out robustness of the plasticity ratio R", "",
          "R = chain spread(B) / chain spread(A) (harness.conservation), A the more additive arm; "
          f"R > 1 is the prediction. Each row recomputes R with every subset of k = 1..{K_MAX} chains "
          f"removed (from both arms together, each arm keeping at least {MIN_KEEP}): the range of R and "
          "the share of drops leaving R on the same side of 1. **robust**: no such drop moves R across 1; "
          "**fragile@k**: some drop of k chains does. A sensitivity analysis, not a test. Chains are "
          "never named (see the script's docstring: the ui runs are placement-choice-study's locked "
          "confirmatory data).", ""]
    if a.views:
        from harness.overview import CONTRASTS
        from measure import VIEWS
        from plasticity import AMOUNT, PLACEMENT
        rows = list(csv.DictReader(open(a.views)))
        rows = [r for r in rows if r.get("condition", "just-solve") == "just-solve"]
        body, tally = views_section(rows, CONTRASTS, VIEWS, AMOUNT, PLACEMENT)
        md += ["## Backend by view (tools/role_plasticity)", "", "### Summary", ""] + summary(tally) + body
    if a.overview:
        body, tally = overview_section(a.overview)
        md += ["## Harness metrics (the overview's plasticity section)", "", "### Summary", ""] \
            + summary(tally) + body
    text = "\n".join(md) + "\n"
    if a.out:
        with open(a.out, "w") as fh:
            fh.write(text)
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
