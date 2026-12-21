"""The chain-level rank test: the cross-arm test docs/PLAN.md §3.2 names.

"The chain is the unit of analysis; cross-stack claims use the chain-level rank test (ten chains a
side), never per-checkpoint slopes." Checkpoints within a chain are not independent (each builds on
the last), so a claim about an arm rests on its chains. Each chain contributes ONE value per metric:

  * its mean over the final phase (the `late` third of its checkpoints), the end state a claim of
    "concentration grows in the mutative arm and stays spread in the additive one" is about, and
    the same value conservation.chain_means gives the chain spread;
  * for a ratio metric (POOLED: re-edit rates), the ratio POOLED over that chain's final phase
    (sum of numerators / sum of denominators), never a mean of per-checkpoint ratios, for the
    reason analyze.POOLED_RATIOS gives.

The test is the Mann-Whitney U (Wilcoxon rank-sum) with its EXACT permutation distribution:
mid-ranks for ties, and the null distribution of the rank sum enumerated over every way of
choosing which chains are A's, conditional on the tie pattern. With ten chains a side that is
184,756 splits, counted by dynamic programming rather than listed. No normal approximation, and no
scipy: the harness venv has none, and an exact count needs none.

Reported per metric: each arm's chain median, P(A > B) (the probability that a random chain of A
beats one of B, ties counting half: U / (n_a·n_b), 0.5 = no separation), the one-sided p-values in
both directions and the two-sided one, and the Holm adjustment across the family a caller tests
together. A verdict is formed only when both arms have at least MIN_CHAINS chains: with fewer, the
smallest attainable p cannot fall below ALPHA (2 against 2 gives 1/6), so a rank verdict would be
"no difference" by construction, not by evidence.
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Iterable, Optional

ALPHA = 0.05
MIN_CHAINS = 5          # 5 against 5: smallest one-sided p is 1/252


def _f(x) -> Optional[float]:
    if isinstance(x, str):
        t = x.strip().lower()
        if t in ("true", "yes"):
            return 1.0
        if t in ("false", "no"):
            return 0.0
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) else v


def _late(rows: list[dict]) -> list[dict]:
    """The final-phase rows: `phase == late`, else each chain's last third by checkpoint."""
    late = [r for r in rows if (r.get("phase") or "") == "late"]
    if late:
        return late
    by_chain: dict = defaultdict(list)
    for r in rows:
        by_chain[(r.get("run_id"), r.get("chain"))].append(r)
    out = []
    for rs in by_chain.values():
        n = max(int(_f(r.get("checkpoint")) or 0) for r in rs) or 1
        out += [r for r in rs if (_f(r.get("checkpoint")) or 0) > 2 * n / 3]
    return out


def chain_values(rows: list[dict], field: str, pooled: Optional[dict] = None) -> dict:
    """(run_id, chain) -> the chain's value of `field` over its final phase.

    `pooled` maps a ratio field to (numerator field, denominator field); such a field is pooled per
    chain. A chain with no value (blank, or a zero denominator) is omitted, not counted as zero."""
    pooled = pooled or {}
    num: dict = defaultdict(float)
    den: dict = defaultdict(float)
    acc: dict = defaultdict(list)
    for r in _late(rows):
        key = (r.get("run_id"), r.get("chain"))
        if field in pooled:
            n, d = _f(r.get(pooled[field][0])), _f(r.get(pooled[field][1]))
            if n is not None and d is not None:
                num[key] += n
                den[key] += d
        else:
            v = _f(r.get(field))
            if v is not None:
                acc[key].append(v)
    if field in pooled:
        return {k: num[k] / den[k] for k in den if den[k] > 0}
    return {k: sum(v) / len(v) for k, v in acc.items() if v}


def _midranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return ranks


def _rank_sum_distribution(ranks: list[float], m: int) -> dict[int, int]:
    """Doubled rank sum -> number of m-subsets of `ranks` with that sum (exact, ties included).
    Ranks are mid-ranks, multiples of 0.5, so doubling makes them integers."""
    # dp[k] = {doubled sum: count} over subsets of size k of the ranks seen so far
    dp: list[dict[int, int]] = [defaultdict(int) for _ in range(m + 1)]
    dp[0][0] = 1
    for r in ranks:
        w = int(round(2 * r))
        for k in range(min(m, len(ranks)) - 1, -1, -1):
            if dp[k]:
                tgt = dp[k + 1]
                for s, c in dp[k].items():
                    tgt[s + w] += c
    return dict(dp[m])


def mann_whitney(a: Iterable[float], b: Iterable[float]) -> dict:
    """Exact Mann-Whitney U of A against B. Keys: n_a, n_b, median_a, median_b, u (A's U, ties
    counting half), p_ab (P(A > B) = u / (n_a n_b)), p_greater (one-sided, A tends larger),
    p_less (A tends smaller), p_two (two-sided, twice the smaller one-sided, capped at 1)."""
    a, b = [float(x) for x in a], [float(x) for x in b]
    m, n = len(a), len(b)
    out = {"n_a": m, "n_b": n, "median_a": _median(a), "median_b": _median(b),
           "u": None, "p_ab": None, "p_greater": None, "p_less": None, "p_two": None}
    if m == 0 or n == 0:
        return out
    ranks = _midranks(a + b)
    obs = int(round(2 * sum(ranks[:m])))
    dist = _rank_sum_distribution(ranks, m)
    total = sum(dist.values())
    ge = sum(c for s, c in dist.items() if s >= obs) / total
    le = sum(c for s, c in dist.items() if s <= obs) / total
    u = sum(ranks[:m]) - m * (m + 1) / 2
    out.update(u=u, p_ab=u / (m * n), p_greater=ge, p_less=le, p_two=min(1.0, 2 * min(ge, le)))
    return out


def _median(v: list[float]) -> Optional[float]:
    if not v:
        return None
    s = sorted(v)
    k = len(s) // 2
    return s[k] if len(s) % 2 else (s[k - 1] + s[k]) / 2


def holm(ps: list[Optional[float]]) -> list[Optional[float]]:
    """Holm step-down adjustment of a family of p-values (None entries pass through untouched and
    do not count toward the family size)."""
    idx = [i for i, p in enumerate(ps) if p is not None]
    order = sorted(idx, key=lambda i: ps[i])
    k = len(order)
    adj: list[Optional[float]] = list(ps)
    running = 0.0
    for rank, i in enumerate(order):
        running = max(running, min(1.0, (k - rank) * ps[i]))
        adj[i] = running
    return adj


def test_p(res: dict, expected: int) -> Optional[float]:
    """The p-value the verdict on a declared direction rests on: one-sided in the predicted
    direction for a predicted difference, two-sided for a predicted 'no difference'."""
    if res.get("p_two") is None:
        return None
    if expected > 0:
        return res["p_greater"]
    if expected < 0:
        return res["p_less"]
    return res["p_two"]


def observed(res: dict, expected: int, p_adj: Optional[float], alpha: float = ALPHA) -> Optional[int]:
    """The observed direction (+1 / -1 / 0) for expectation_mark, or None when no rank verdict can
    be formed (an arm with fewer than MIN_CHAINS chains).

    A predicted difference is observed when its one-sided (adjusted) p clears alpha; the OPPOSITE
    direction is observed when the other one-sided p clears alpha, uncorrected for the family.
    Deliberately lenient toward a contradiction, so a result against the claim is not hidden by the
    correction that guards the claim. Otherwise nothing is observed (0). A predicted 'no
    difference' is contradicted when the two-sided (adjusted) p clears alpha."""
    if res.get("p_two") is None or min(res["n_a"], res["n_b"]) < MIN_CHAINS or p_adj is None:
        return None
    if expected != 0:
        if p_adj < alpha:
            return expected
        opposite = res["p_less"] if expected > 0 else res["p_greater"]
        return -expected if opposite < alpha else 0
    if p_adj < alpha:
        return 1 if res["p_ab"] > 0.5 else -1
    return 0


def fmt_p(p: Optional[float]) -> str:
    if p is None:
        return "—"
    return "<0.0001" if p < 1e-4 else f"{p:.4f}"


def main(argv: Optional[list[str]] = None) -> int:
    """Write chain_values.csv for already-analysed runs from their records.concat.csv, without
    re-running `analyze` (which recomputes every checkpoint):

        python -m harness.ranktest results/<run_id>/analysis [...]
    """
    import argparse
    import csv
    import os

    from . import analyze

    ap = argparse.ArgumentParser(description=main.__doc__.strip().splitlines()[0])
    ap.add_argument("analysis_dirs", nargs="+")
    args = ap.parse_args(argv)
    for d in args.analysis_dirs:
        src = os.path.join(d, "records.concat.csv")
        if not os.path.isfile(src):
            print(f"  skip {d}: no records.concat.csv")
            continue
        with open(src) as fh:
            rows = list(csv.DictReader(fh))
        print(f"  wrote {analyze.write_chain_values(rows, d)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
