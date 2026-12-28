"""Late-chain trajectory test: does concentration grow, and does the AI pay for it later in the chain?

EXPLORATORY, not pre-registered (written 2026-12-22, after Runs A/B were read). The question:
Spring concentrates change and OfficeFloor disperses it (the placement verdicts in results/overview),
yet over the whole chain neither arm's correctness or cost differs. If concentration erosion is a
slow build-up, its cost should show as a TREND: the concentrating arm's outcomes getting worse late
in the chain faster than the dispersing arm's, and, within an arm, chains that concentrated more
paying more.

The chain is the unit (docs/PLAN.md §3.2: "cross-stack claims use the chain-level rank test ...
never per-checkpoint slopes"). Each chain gives ONE number per metric and statistic:

    early, late   the chain's mean over its `early` / `late` phase checkpoints
    delta         late - early: how much worse (or better) the end of the chain is than its start
    slope_late    OLS slope over the late phase, per 100 checkpoints: still rising at the end?

Every arm runs the same feature schedule (the same checkpoint ids in the same order), so a feature's
size or difficulty moves every arm's numbers at the same checkpoint alike, and a difference between
arms' deltas is not a schedule effect.

Metrics:
  outcomes, every checkpoint     cost_usd, num_turns, output_tokens, own_spec_fail (1 - iso_pass:
                                 the checkpoint's own spec failed at the gate)
  outcomes, full-suite gates     true_regressions, tests_failed (every 10th checkpoint in these
                                 runs; analyze.scored decides which rows carry a verdict)
  concentration, per layer       hot_share, cum_change_hhi, cum_change_top1 (git-derived), and
                                 ccdist_file_hhi, wmcdist_class_hhi (parser-derived: for Java,
                                 stale in any analysis made before the 2026-12-22 record fix)
  concentration, size-normalised a raw HHI falls as the code base grows over more files even when
                                 change is no more even, so each chain's raw trend is mostly growth.
                                 These take the file count out:
                                   cum_change_hhi_xn   cum_change_hhi x cum_change_files (1 = every
                                                       file changed equally; N = all in one file)
                                   cum_change_uneven   1 - cum_change_entropy_norm (0 = even)
                                   ccdist_file_hhi_xn  ccdist_file_hhi x ccdist_file_n (parser)

Tests (harness.ranktest's exact Mann-Whitney; an exact Wilcoxon signed-rank here):
  1. Growth within each arm: is the chains' delta above zero? (signed-rank, two-sided)
  2. Between the arms of each declared contrast: do the chains' delta and slope_late differ?
     (rank test, two-sided, Holm within each table). The contrast's layer is the one the injected
     difference sits in: `backend` -> backend concentration, `framework` -> frontend, `control` ->
     both; the outcomes are whole-app and go in every table.
  3. Coupling within each arm: across its chains, does a chain's late concentration rank with its
     outcome deltas? (Spearman's rho, permutation p with a fixed seed, so the report reproduces)

    python tools/trajectory/trajectory.py [--results results] [--condition just-solve] \
        [--out-dir results/trajectory] <run_id> [...]

writes <out-dir>/chains.csv (one row per stack, chain, metric) and <out-dir>/report.md.
"""
from __future__ import annotations

import argparse
import csv
import os
import random
import sys
from collections import defaultdict

sys.dont_write_bytecode = True
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)
from harness import ranktest as RT  # noqa: E402
from harness.analyze import scored  # noqa: E402
from harness.overview import CONTRASTS, CONTRAST_SPEC  # noqa: E402

OUTCOMES_ALL = ["cost_usd", "num_turns", "output_tokens", "own_spec_fail"]
OUTCOMES_GATE = ["true_regressions", "tests_failed"]
OUTCOMES = OUTCOMES_ALL + OUTCOMES_GATE
CONC_GIT = ["hot_share", "cum_change_hhi", "cum_change_top1"]
CONC_PARSER = ["ccdist_file_hhi", "wmcdist_class_hhi"]
CONC_NORM = ["cum_change_hhi_xn", "cum_change_uneven"]
CONC_NORM_PARSER = ["ccdist_file_hhi_xn"]
DERIVED = {   # metric suffix -> (function of the row's layer-prefixed columns)
    "cum_change_hhi_xn": lambda g: _mul(g("cum_change_hhi"), g("cum_change_files")),
    "cum_change_uneven": lambda g: None if g("cum_change_entropy_norm") is None else 1 - g("cum_change_entropy_norm"),
    "ccdist_file_hhi_xn": lambda g: _mul(g("ccdist_file_hhi"), g("ccdist_file_n")),
}


def _mul(a, b):
    return None if a is None or b is None else a * b
LAYERS_OF = {"backend": ["backend"], "framework": ["frontend"], "control": ["backend", "frontend"]}
STATS = ["early", "late", "delta", "slope_late"]
PERMUTATIONS = 20000
SEED = 20261222


def num(x):
    if x is None:
        return None
    s = str(x).strip()
    if s.lower() in ("true", "false"):
        return 1.0 if s.lower() == "true" else 0.0
    try:
        return float(s)
    except ValueError:
        return None


def value(row: dict, metric: str):
    if metric == "own_spec_fail":
        v = num(row.get("iso_pass"))
        return None if v is None else 1.0 - v
    for suffix, fn in DERIVED.items():
        if metric.endswith("_" + suffix):
            layer = metric[: -len(suffix) - 1]
            return fn(lambda col: num(row.get(f"{layer}_{col}")))
    return num(row.get(metric))


def ols_slope(xs, ys):
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    return None if sxx == 0 else sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx


def chain_stats(rows: list[dict], metric: str) -> dict:
    """The chain's early / late / delta / slope_late for one metric (None where it has no data)."""
    pts = [(int(num(r["checkpoint"])), r.get("phase") or "", value(r, metric)) for r in rows]
    pts = sorted((c, p, v) for c, p, v in pts if v is not None)
    early = [v for _c, p, v in pts if p == "early"]
    late = [(c, v) for c, p, v in pts if p == "late"]
    out = {"early": sum(early) / len(early) if early else None,
           "late": sum(v for _c, v in late) / len(late) if late else None}
    out["delta"] = None if out["early"] is None or out["late"] is None else out["late"] - out["early"]
    s = ols_slope([c for c, _v in late], [v for _c, v in late])
    out["slope_late"] = None if s is None else 100 * s
    out["n"] = len(pts)
    return out


def signed_rank(values: list[float]) -> dict:
    """Exact Wilcoxon signed-rank against zero: zeros dropped, mid-ranks for ties, the null
    distribution of the positive-rank sum counted over every sign assignment by dynamic programming
    (doubled ranks, so they are integers). p two-sided = twice the smaller tail, capped at 1."""
    d = [v for v in values if v != 0]
    n = len(d)
    if n == 0:
        return {"n": 0, "n_pos": 0, "p": None}
    ranks = RT._midranks([abs(v) for v in d])
    w = [int(round(2 * r)) for r in ranks]
    obs = sum(wi for wi, v in zip(w, d) if v > 0)
    dist = {0: 1}
    for wi in w:
        nxt = defaultdict(int)
        for s, c in dist.items():
            nxt[s] += c
            nxt[s + wi] += c
        dist = nxt
    total = 2 ** n
    ge = sum(c for s, c in dist.items() if s >= obs) / total
    le = sum(c for s, c in dist.items() if s <= obs) / total
    return {"n": n, "n_pos": sum(v > 0 for v in d), "p": min(1.0, 2 * min(ge, le))}


def spearman(xs: list[float], ys: list[float], permutations: int = PERMUTATIONS, seed: int = SEED) -> dict:
    """Spearman's rho with a two-sided permutation p (fixed seed: reproducible)."""
    n = len(xs)
    if n < 4:
        return {"n": n, "rho": None, "p": None}
    rx, ry = RT._midranks(xs), RT._midranks(ys)

    def rho(a, b):
        ma, mb = sum(a) / n, sum(b) / n
        sa = sum((x - ma) ** 2 for x in a) ** 0.5
        sb = sum((y - mb) ** 2 for y in b) ** 0.5
        return None if sa == 0 or sb == 0 else sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (sa * sb)

    r0 = rho(rx, ry)
    if r0 is None:
        return {"n": n, "rho": None, "p": None}
    rng = random.Random(seed)
    perm = list(ry)
    hits = 0
    for _ in range(permutations):
        rng.shuffle(perm)
        r = rho(rx, perm)
        hits += r is not None and abs(r) >= abs(r0) - 1e-12
    return {"n": n, "rho": r0, "p": (hits + 1) / (permutations + 1)}


def load(results: str, run_ids: list[str], condition: str) -> dict:
    """stack -> chain -> {"all": rows, "gated": scored rows}."""
    out: dict = defaultdict(dict)
    for run in run_ids:
        path = os.path.join(results, run, "analysis", "records.concat.csv")
        if not os.path.isfile(path):
            print(f"  skip {run}: no {path}", file=sys.stderr)
            continue
        with open(path) as fh:
            rows = [r for r in csv.DictReader(fh) if r.get("condition") == condition]
        by_chain = defaultdict(list)
        for r in rows:
            by_chain[r["chain"]].append(r)
        for ch, rs in by_chain.items():
            stack = (rs[0].get("stack") or run).replace("officehq-", "")
            out[stack][ch] = {"all": rs, "gated": scored(rs), "run_id": run}
    return out


def metrics_for(layers) -> list[tuple[str, str]]:
    """(column, family) in report order."""
    m = [(o, "outcome") for o in OUTCOMES]
    for lyr in layers:
        m += [(f"{lyr}_{c}", "concentration") for c in CONC_GIT]
        m += [(f"{lyr}_{c}", "concentration (parser)") for c in CONC_PARSER]
        m += [(f"{lyr}_{c}", "concentration, size-normalised") for c in CONC_NORM]
        m += [(f"{lyr}_{c}", "concentration, size-normalised (parser)") for c in CONC_NORM_PARSER]
    return m


def per_chain(data: dict) -> dict:
    """(stack, metric) -> {chain: stats}."""
    out: dict = {}
    for stack, chains in data.items():
        for metric, _fam in metrics_for(["backend", "frontend"]):
            src = "gated" if metric in OUTCOMES_GATE else "all"
            out[(stack, metric)] = {ch: chain_stats(d[src], metric) for ch, d in chains.items()}
    return out


def fmt(v, digits=4):
    if v is None:
        return "—"
    return f"{v:.3g}" if abs(v) >= 1000 or abs(v) < 0.001 and v != 0 else f"{v:.{digits}g}"


def vals(pc, stack, metric, stat):
    return [s[stat] for s in pc.get((stack, metric), {}).values() if s.get(stat) is not None]


def growth_table(pc, stacks) -> list[str]:
    md = ["## 1. Does it grow? Late minus early, per arm", "",
          "Cell: median chain delta (late − early) and, in brackets, chains rising / chains, exact signed-rank p "
          "(two-sided). † marks parser-derived concentration: architecture-conditional (harness.metric_tiers), "
          "so compare it within an arm, not across arms.", "",
          "| metric | " + " | ".join(stacks) + " |", "|---|" + "---|" * len(stacks)]
    for metric, fam in metrics_for(["backend", "frontend"]):
        cells = []
        for s in stacks:
            d = vals(pc, s, metric, "delta")
            if not d:
                cells.append("—")
                continue
            sr = signed_rank(d)
            cells.append(f"{fmt(RT._median(d))} ({sr['n_pos']}/{len(d)}, p {RT.fmt_p(sr['p'])})")
        mark = " †" if fam.endswith("(parser)") else ""
        md.append(f"| `{metric}`{mark} | " + " | ".join(cells) + " |")
    return md + [""]


def contrast_tables(pc, stacks) -> list[str]:
    md = ["## 2. Between arms: does the less additive arm (B) get worse faster?", "",
          "Per declared contrast (A the more additive arm). Each chain's delta and late slope (per 100 checkpoints); "
          "exact rank test, two-sided, Holm across the table. P(A>B) < 0.5 means B's chains rise more.", ""]
    for kind, a, b in CONTRASTS:
        if (kind, a, b) not in CONTRAST_SPEC or a not in stacks or b not in stacks or kind not in LAYERS_OF:
            continue
        rows, ps = [], []
        for metric, fam in metrics_for(LAYERS_OF[kind]):
            for stat in ("delta", "slope_late"):
                va, vb = vals(pc, a, metric, stat), vals(pc, b, metric, stat)
                if not va or not vb:
                    continue
                x = RT.mann_whitney(va, vb)
                ok = min(x["n_a"], x["n_b"]) >= RT.MIN_CHAINS
                rows.append((metric, fam, stat, x))
                ps.append(x["p_two"] if ok else None)
        adj = RT.holm(ps)
        md += [f"### {kind}: {a} (A) vs {b} (B)", "",
               "| metric | family | statistic | A median | B median | P(A>B) | p | p Holm |",
               "|---|---|---|---:|---:|---:|---:|---:|"]
        for (metric, fam, stat, x), pa in zip(rows, adj):
            star = " **" if pa is not None and pa < RT.ALPHA else ""
            md.append(f"| `{metric}` | {fam} | {stat} | {fmt(x['median_a'])} | {fmt(x['median_b'])} | "
                      f"{x['p_ab']:.2f} | {RT.fmt_p(x['p_two'])} | {RT.fmt_p(pa)}{star} |")
        md.append("")
    return md


def coupling_tables(pc, stacks) -> list[str]:
    md = ["## 3. Within an arm: do the chains that concentrated more pay more?", "",
          f"Spearman's rho across an arm's chains between its LATE concentration and its outcome delta; "
          f"two-sided permutation p ({PERMUTATIONS:,} permutations, seed {SEED}). Git-derived concentration only. "
          "Ten chains a side: only a strong relation can show. Uncorrected: with 60 cells per arm about 3 fall "
          "below 0.05 by chance, so read a consistent sign across arms, not a single cell.", ""]
    for s in stacks:
        md += [f"### {s}", "", "| concentration | " + " | ".join(f"Δ `{o}`" for o in OUTCOMES) + " |",
               "|---|" + "---|" * len(OUTCOMES)]
        for lyr in ("backend", "frontend"):
            for c in CONC_GIT + CONC_NORM:
                metric = f"{lyr}_{c}"
                conc = {ch: st["late"] for ch, st in pc.get((s, metric), {}).items() if st["late"] is not None}
                cells = []
                for o in OUTCOMES:
                    out = {ch: st["delta"] for ch, st in pc.get((s, o), {}).items() if st["delta"] is not None}
                    common = sorted(set(conc) & set(out), key=lambda k: int(k))
                    r = spearman([conc[k] for k in common], [out[k] for k in common])
                    cells.append("—" if r["rho"] is None else f"{r['rho']:+.2f} (p {RT.fmt_p(r['p'])})")
                md.append(f"| `{metric}` late | " + " | ".join(cells) + " |")
        md.append("")
    return md


def write_chains(pc, path):
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, ["stack", "chain", "metric", "n", *STATS])
        w.writeheader()
        for (stack, metric), chains in sorted(pc.items()):
            for ch, st in sorted(chains.items(), key=lambda kv: int(kv[0])):
                w.writerow({"stack": stack, "chain": ch, "metric": metric, "n": st["n"],
                            **{k: ("" if st[k] is None else round(st[k], 6)) for k in STATS}})


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--results", default=os.path.join(ROOT, "results"))
    ap.add_argument("--condition", default="just-solve")
    ap.add_argument("--out-dir", default=os.path.join(ROOT, "results", "trajectory"))
    ap.add_argument("run_ids", nargs="+")
    args = ap.parse_args(argv)
    data = load(args.results, args.run_ids, args.condition)
    order = ["tanstack-officefloor", "tanstack-spring", "angular-officefloor", "angular-spring", "svelte-javalin"]
    stacks = sorted(data, key=lambda s: (order.index(s) if s in order else 99, s))
    pc = per_chain(data)
    os.makedirs(args.out_dir, exist_ok=True)
    write_chains(pc, os.path.join(args.out_dir, "chains.csv"))
    md = [f"# Late-chain trajectory  (condition `{args.condition}`; EXPLORATORY, not pre-registered)", "",
          "Runs: " + ", ".join(f"{s} `{next(iter(data[s].values()))['run_id']}` ({len(data[s])} chains)" for s in stacks),
          "", "Method and definitions: tools/trajectory/trajectory.py. One value per chain per statistic; "
          "`early`/`late` are the analysis's phases (first and last third of the chain).", ""]
    md += growth_table(pc, stacks) + contrast_tables(pc, stacks) + coupling_tables(pc, stacks)
    with open(os.path.join(args.out_dir, "report.md"), "w") as fh:
        fh.write("\n".join(md) + "\n")
    print(f"wrote {args.out_dir}/report.md and chains.csv", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
