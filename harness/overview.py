"""Cross-arm overview: every analysed run on one set of graphs.

`analyze` answers one run at a time and writes results/<run_id>/analysis. This reads every
such directory back, groups the rows, and plots the arms against each other — which is the
only way to see whether an architecture difference is larger than the spread between runs
of the SAME architecture.

Grouping. A row carries its own identity (`stack`, `model`, `run_id`, `condition`, `chain`), so
the series label is built from the data rather than from directory names:

  * one series per (stack, model, condition) — the comparison that means something, since a
    condition change alters the prompt as well as the gate, and a model change swaps the agent;
  * when the same (stack, condition) appears under MORE THAN ONE model (a second agent) or
    run_id, that identifier joins the label instead of being averaged away. A second model, or a
    repeat run, is a separate measurement, and collapsing them would hide the very spread this
    view exists to show. Comparisons (`pairs`) hold the model constant on both sides;
  * chains within a series ARE averaged per checkpoint, exactly as `analyze` does.

Contrasts compare ONE run per arm. A declared contrast (and a gate pair) is keyed by (stack,
model, condition), and an arm can hold several runs of that key: a pilot, a repeat, a run of a
different length. Their rows must not be pooled into one arm. A level over a pooled arm mixes
horizons and harness versions, and the chain spread would merge each run's "chain 1" into one
chain, since chains are numbered per run. Each arm is therefore represented by one run,
`contrast_runs`: the one with the most chains, then the most checkpoints, then the newest run id.
`--arm-run` overrides that choice. The overview prints which run stands for each arm and which
runs were left out of the contrasts. Every run still appears as its own series in the tables and
graphs.

Nothing is recomputed: this is a pure read of the CSVs `analyze` already wrote, so it costs
seconds and can be re-run after any single run is re-analysed.

Run:  .venv/bin/python -m harness.overview [--results results] [--out results/overview]
"""
from __future__ import annotations

import argparse
import csv
import glob
import math
import os
from collections import defaultdict

from . import conservation, metric_tiers, ranktest

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    HAVE_MPL = True
except Exception:                                        # noqa: BLE001 - optional
    HAVE_MPL = False

# The headline series. Deliberately short: an overview that plots 34 metrics is not an
# overview. Correctness first, then the structural claims, then the cost of making them.
FIELDS = [
    ("strict_pass", "Strict pass (per checkpoint)"),
    ("true_regressions", "True regressions"),
    ("frontend_erosion", "Front-end erosion (whole-layer, location-blind)"),
    ("frontend_impact_composite", "Front-end blast-radius impact"),
    ("frontend_impact_mutation", "Front-end impact: MUTATION"),
    ("frontend_impact_addition", "Front-end impact: ADDITION"),
    ("frontend_wmc_max", "Front-end worst-file WMC"),
    ("frontend_wmc_handler", "Front-end entry-surface WMC"),
    ("frontend_hot_share", "Front-end churn in its 3 hottest files"),
    ("frontend_dup_density", "Front-end duplicated lines (share of LOC)"),
    ("backend_erosion", "Backend erosion (whole-layer, location-blind)"),
    ("backend_impact_composite", "Backend blast-radius impact"),
    ("backend_impact_new_files", "Backend: new files per checkpoint"),
    ("backend_reedit_lines_rate", "Backend: settled lines re-edited"),
    ("backend_cum_change_hhi", "Backend: change concentration (cumulative HHI)"),
    ("cost_usd", "Agent cost per checkpoint (USD)"),
]


# The correctness columns are written as "True"/"False", not 1/0. float() rejects those, so a
# bare numeric coercion silently dropped strict_pass — the headline correctness series — from
# the overview entirely: 12 graphs where 13 were asked for, and no error to say which.
_TRUE = {"true", "yes", "1"}
_FALSE = {"false", "no", "0"}


def _f(x):
    if isinstance(x, str):
        t = x.strip().lower()
        if t in _TRUE:
            return 1.0
        if t in _FALSE:
            return 0.0
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) else v


def load(results_dir: str) -> list[dict]:
    """Every analysed row under results/*/analysis/records.concat.csv."""
    rows: list[dict] = []
    for path in sorted(glob.glob(os.path.join(results_dir, "*", "analysis",
                                               "records.concat.csv"))):
        run_from_path = os.path.basename(os.path.dirname(os.path.dirname(path)))
        with open(path) as fh:
            for r in csv.DictReader(fh):
                # Pre-`stack` CSVs exist; fall back to the directory so an old run still
                # appears, labelled honestly as unknown rather than silently dropped.
                r.setdefault("stack", "")
                if not (r.get("stack") or "").strip():
                    r["stack"] = "(unknown stack)"
                r.setdefault("run_id", run_from_path)
                rows.append(r)
    return rows


def series_labels(rows: list[dict]) -> dict[tuple, str]:
    """(stack, model, condition, run_id) -> label. The model and the run id appear ONLY when
    they are needed to tell two series of the same (stack, condition) apart, so the common case
    stays readable. The model varies when a SECOND agent is run over the same arms — those are
    separate series, never averaged together."""
    info: dict[tuple, dict] = defaultdict(lambda: {"models": set(), "runs": set()})
    for r in rows:
        sc = (r["stack"], r.get("condition") or "?")
        info[sc]["models"].add(r.get("model") or "?")
        info[sc]["runs"].add(r.get("run_id") or "?")
    out: dict[tuple, str] = {}
    for r in rows:
        stack = r["stack"]
        cond = r.get("condition") or "?"
        model = r.get("model") or "?"
        run = r.get("run_id") or "?"
        sc = info[(stack, cond)]
        lab = f"{stack.replace('officehq-', '')} / {cond}"
        if len(sc["models"]) > 1:
            lab += f" / {model}"
        if len(sc["runs"]) > 1:
            lab += f" @ {run}"
        out[(stack, model, cond, run)] = lab
    return out


def curves(rows: list[dict], field: str) -> dict[str, list[tuple[int, float]]]:
    """label -> [(checkpoint, mean across chains)], chains averaged as `analyze` does."""
    labels = series_labels(rows)
    acc: dict[str, dict[int, list[float]]] = defaultdict(lambda: defaultdict(list))
    for r in rows:
        v = _f(r.get(field))
        if v is None:
            continue
        try:
            cp = int(r["checkpoint"])
        except (KeyError, TypeError, ValueError):
            continue
        key = (r["stack"], r.get("model") or "?", r.get("condition") or "?", r.get("run_id") or "?")
        acc[labels[key]][cp].append(v)
    return {lab: [(cp, sum(vs) / len(vs)) for cp, vs in sorted(by_cp.items())]
            for lab, by_cp in acc.items() if by_cp}


def plot(rows: list[dict], field: str, title: str, out_path: str) -> bool:
    if not HAVE_MPL:
        return False
    cs = curves(rows, field)
    if not cs:
        return False
    plt.figure(figsize=(8, 4.6))
    for lab in sorted(cs):
        pts = cs[lab]
        plt.plot([p[0] for p in pts], [p[1] for p in pts], marker="", linewidth=1.5, label=lab)
    plt.title(title)
    plt.xlabel("checkpoint")
    plt.ylabel(field)
    plt.grid(alpha=0.25)
    plt.legend(fontsize=7, loc="best")
    plt.tight_layout()
    plt.savefig(out_path, dpi=120)
    plt.close()
    return True


# ── pre-declared expectations, evaluated here because the comparisons live here ───────────────
# `analyze` runs per run_id, and a run carries ONE condition, so its between-condition section
# only fires when two conditions were deliberately filed under one run id. The comparisons that
# matter across this study — gated vs ungated for one stack, and additive vs mutative for one
# condition — are between SERIES, which is what this module holds.
#
# The declarations themselves live in harness.analyze (GATE_EXPECTATION, ARCH_EXPECTATION) so
# there is one copy; see the honesty note there about which runs they can legitimately be said
# to predict.
# A level difference smaller than this fraction of the larger magnitude is not treated as a
# direction. 10% is a judgement, stated here so it can be argued with rather than buried.
MATERIAL_REL = 0.10


# ── Pre-registered cross-arm contrasts ────────────────────────────────────────────────────────
# With 8 arms, most stack pairs vary MORE THAN ONE thing (framework AND backend, say) and could
# attribute a difference to neither — so the valid comparisons are declared here rather than
# derived from the stack names. Each isolates ONE dimension by holding everything else constant,
# and A is oriented as the treatment / more-additive side so a declared sign reads as A − B:
#   architecture : additive vs mutative FRONT END, same framework + backend — the paper's thesis
#   framework    : React vs Angular, same backend
#   paradigm     : SPA vs server-rendered hypermedia (htmx), same backend
#   backend      : OfficeFloor (or the method-split mix) vs plain Spring, same front end
#   control      : a stack of runs A/B vs Svelte/Javalin (Run C): both layers differ, but along the
#                  ONE axis — injected or additive against neither (PLAN §2.2, CONTROL_EXPECTATION)
# `architecture` carries a directional expectation (ARCH_EXPECTATION, a set of FRONT-END metrics),
# and so do Run B's four crossed contrasts (CONTRAST_SPEC below): OfficeFloor vs Spring and
# TanStack vs Angular. The rest (paradigm, and the `mixed` backend) have no pre-declared per-metric
# direction and are reported descriptively — marking one would manufacture a signal the study
# never predicted.
# Stacks match by canonical short name (the "officehq-" prefix optional); a contrast whose two arms
# are not both present in the data is simply skipped.
CONTRASTS = [
    ("architecture", "tanstack-officefloor", "react-officefloor"),
    ("framework",    "tanstack-officefloor", "angular-officefloor"),
    ("framework",    "tanstack-spring",      "angular-spring"),
    ("paradigm",     "tanstack-officefloor", "htmx-officefloor"),
    ("paradigm",     "tanstack-spring",      "htmx-spring"),
    ("backend",      "tanstack-officefloor", "tanstack-spring"),
    ("backend",      "angular-officefloor",  "angular-spring"),
    ("backend",      "htmx-officefloor",     "htmx-spring"),
    ("backend",      "tanstack-officefloor", "tanstack-mixed"),
    ("backend",      "tanstack-spring",      "tanstack-mixed"),
    # Run C: each stack of runs A and B against the no-injection control (PLAN §2.2), the stack
    # being the more additive side on both layers.
    ("control",      "angular-spring",       "svelte-javalin"),
    ("control",      "tanstack-officefloor", "svelte-javalin"),
    ("control",      "angular-officefloor",  "svelte-javalin"),
    ("control",      "tanstack-spring",      "svelte-javalin"),
]

# Which declared contrasts carry a direction, by (kind, A, B). A contrast absent here is
# descriptive. Named per pair, not per kind, because a kind is not one claim: `backend` also
# holds the `mixed` pairs, for which nothing was predicted.
CONTRAST_SPEC = {
    ("backend",   "tanstack-officefloor", "tanstack-spring"): "BACKEND_INJECTION_EXPECTATION",
    ("backend",   "angular-officefloor",  "angular-spring"):  "BACKEND_INJECTION_EXPECTATION",
    ("framework", "tanstack-officefloor", "angular-officefloor"): "FRAMEWORK_INJECTION_EXPECTATION",
    ("framework", "tanstack-spring",      "angular-spring"):  "FRAMEWORK_INJECTION_EXPECTATION",
    ("control",   "angular-spring",       "svelte-javalin"):  "CONTROL_EXPECTATION",
    ("control",   "tanstack-officefloor", "svelte-javalin"):  "CONTROL_EXPECTATION",
    ("control",   "angular-officefloor",  "svelte-javalin"):  "CONTROL_EXPECTATION",
    ("control",   "tanstack-spring",      "svelte-javalin"):  "CONTROL_EXPECTATION",
}


def _short(stack: str) -> str:
    return stack.replace("officehq-", "")


def _cell(r: dict) -> tuple:
    return (r["stack"], r.get("model") or "?", r.get("condition") or "?")


def contrast_runs(rows: list[dict], overrides: dict | None = None) -> dict[tuple, dict]:
    """(stack, model, condition) -> {"run": the run_id that represents the arm in the contrasts,
    "why": how it was chosen, "others": the cell's other run ids, left out of the contrasts}.

    Default: most chains, then most checkpoints, then newest run id, so a ten-chain run outranks a
    one-chain pilot and the longer of two runs wins. `overrides` maps a short stack ("angular-spring")
    or "stack/condition" to a run id. An override naming a run the cell does not hold raises
    SystemExit; silently falling back would contrast the wrong run."""
    overrides = overrides or {}
    stats: dict[tuple, dict] = defaultdict(lambda: defaultdict(lambda: {"chains": set(), "cps": set()}))
    for r in rows:
        s = stats[_cell(r)][r.get("run_id") or "?"]
        s["chains"].add(r.get("chain"))
        s["cps"].add(r.get("checkpoint"))
    out: dict[tuple, dict] = {}
    for cell, runs in stats.items():
        short = _short(cell[0])
        forced = overrides.get(f"{short}/{cell[2]}") or overrides.get(short)
        if forced is not None:
            if forced not in runs:
                raise SystemExit(f"--arm-run {short}: run {forced} is not analysed for {short}/{cell[2]} "
                                 f"(have: {', '.join(sorted(runs))})")
            run, why = forced, "--arm-run"
        else:
            run = max(runs, key=lambda k: (len(runs[k]["chains"]), len(runs[k]["cps"]), k))
            why = "only run" if len(runs) == 1 else "most chains, then checkpoints, then newest"
        out[cell] = {"run": run, "why": why, "chains": len(runs[run]["chains"]),
                     "checkpoints": len(runs[run]["cps"]), "others": sorted(k for k in runs if k != run)}
    return out


def contrast_rows(rows: list[dict], chosen: dict[tuple, dict]) -> list[dict]:
    """The rows of each arm's representative run only: what every contrast is computed from."""
    return [r for r in rows if (r.get("run_id") or "?") == chosen[_cell(r)]["run"]]


def contrast_runs_markdown(chosen: dict[tuple, dict]) -> list[str]:
    L = ["## Runs standing for each arm in the contrasts", "",
         "A contrast compares one run per arm (see the module docstring): pooling an arm's runs would",
         "mix horizons and merge their chains. Left-out runs are still shown as their own series above.", "",
         "| stack | model | condition | run_id | chains | checkpoints | chosen by | left out of contrasts |",
         "|---|---|---|---|---:|---:|---|---|"]
    for (stack, model, cond), c in sorted(chosen.items()):
        L.append(f"| {_short(stack)} | {model} | {cond} | {c['run']} | {c['chains']} | {c['checkpoints']} "
                 f"| {c['why']} | {', '.join(c['others']) or '—'} |")
    return L + [""]


def pairs(rows: list[dict]):
    """The comparisons worth judging: the pre-registered CONTRASTS, plus the `gate` control
    (same stack, gated vs just-solve). Both sides of every pair share the agent MODEL — a
    comparison that also varied the model would confound it, and cross-model is the separate
    second-agent question — so a comparison is keyed (stack, model, condition).

    Only declared contrasts and gate pairs are returned: with 8 arms most stack pairs vary more
    than one dimension and could attribute a difference to neither, so they are not formed."""
    combos: dict[str, set] = defaultdict(set)   # short stack -> {(model, condition)} present
    full_of: dict[str, str] = {}                # short stack -> full stack name as it appears
    for r in rows:
        short = _short(r["stack"])
        full_of[short] = r["stack"]
        combos[short].add((r.get("model") or "?", r.get("condition") or "?"))

    out = []
    # gate control: same stack + model, gated vs just-solve.
    conds_of: dict[tuple, set] = defaultdict(set)
    for short, mcs in combos.items():
        for (m, c) in mcs:
            conds_of[(short, m)].add(c)
    for (short, m), conds in sorted(conds_of.items()):
        if {"gated", "just-solve"} <= conds:
            full = full_of[short]
            out.append(("gate", (full, m, "gated"), (full, m, "just-solve")))

    # pre-registered cross-arm contrasts: emit once per (model, condition) present in BOTH arms.
    for kind, a_short, b_short in CONTRASTS:
        if a_short not in combos or b_short not in combos:
            continue
        for (m, c) in sorted(combos[a_short] & combos[b_short]):
            out.append((kind, (full_of[a_short], m, c), (full_of[b_short], m, c)))
    return out


def judge(rows: list[dict]) -> list[str]:
    """Every declared expectation, checked against every comparison the data supports.

    `rows` must hold ONE run per (stack, model, condition) (`contrast_rows`): the levels here are
    keyed by that cell, so two runs of one arm would be averaged together."""
    from .analyze import ARCH_EXPECTATION, GATE_EXPECTATION, NOT_JUDGED, expectation_mark, judged

    from .analyze import POOLED_RATIOS
    pooled = {f: (n, d) for f, n, d in POOLED_RATIOS}

    by_key: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        by_key[(r["stack"], r.get("model") or "?", r.get("condition") or "?")].append(r)

    def level(key, field):
        vals = [_f(r.get(field)) for r in by_key[key]]
        vals = [v for v in vals if v is not None]
        return (sum(vals) / len(vals)) if vals else None

    def rank(a, b, field):
        """The chain-level rank test of arm A against arm B on `field` (harness.ranktest)."""
        va = ranktest.chain_values(by_key[a], field, pooled)
        vb = ranktest.chain_values(by_key[b], field, pooled)
        return ranktest.mann_whitney(list(va.values()), list(vb.values()))

    def family(a, b, fields, spec_map):
        """field -> (rank result, raw p, Holm-adjusted p) for fields judged together. The family
        is what one verdict table counts, so the correction is over exactly those fields."""
        res = {f: rank(a, b, f) for f in fields}
        raw = [ranktest.test_p(res[f], spec_map[f][0]) for f in fields]
        return {f: (res[f], p, q) for f, p, q in zip(fields, raw, ranktest.holm(raw))}

    _HEAD = ["| metric | predicted | A | B | A − B | rel | A chain median | B chain median | P(A>B) "
             "| p | p Holm | by | verdict |",
             "|---|:--:|---:|---:|---:|---:|---:|---:|---:|---:|---:|:--:|:--:|"]

    def _rank_cells(res, p, q) -> str:
        pab = "—" if res["p_ab"] is None else f"{res['p_ab']:.2f}"
        return (f"{_fmt(res['median_a'])} | {_fmt(res['median_b'])} | {pab} | "
                f"{ranktest.fmt_p(p)} | {ranktest.fmt_p(q)}")

    def _judge_field(a, b, field, spec, ranked):
        """One table row for a field, or None when a side carries no value (blank != 0).

        The verdict rests on the chain-level rank test (docs/PLAN.md §3.2) whenever both arms have
        ranktest.MIN_CHAINS chains: `ranked` = (result, raw p, Holm-adjusted p), and the direction
        is observed only when the adjusted p clears ranktest.ALPHA. With fewer chains the verdict
        falls back to the LEVEL, as it was before the test existed, and the row says `level`."""
        la, lb = level(a, field), level(b, field)
        if la is None or lb is None:
            return None
        d = la - lb
        res, p, q = ranked
        obs = ranktest.observed(res, spec[0], q)
        by = "rank"
        if obs is None:
            # LEVEL fallback: too few chains for a rank verdict. A level gap has no significance
            # test, so it needs a MATERIALITY band: on a continuous metric an exact 0 never occurs,
            # and every `no difference` prediction would be flagged (it was: cost_usd by two
            # cents). A gap below MATERIAL_REL of the larger magnitude is no direction at all.
            by = "level"
            scale = max(abs(la), abs(lb))
            material = scale > 0 and abs(d) / scale >= MATERIAL_REL
            obs = 0 if (d == 0 or not material) else (1 if d > 0 else -1)
        mark = expectation_mark(spec, obs)
        pred = {1: "higher", -1: "lower", 0: "no difference"}[spec[0]]
        scale = max(abs(la), abs(lb))
        rel = f"{(abs(d) / scale * 100):.0f}%" if scale else "—"
        cell = (f"| {field} | {pred} | {_fmt(la)} | {_fmt(lb)} | {_fmt(d)} | {rel} | "
                f"{_rank_cells(res, p, q)} | {by} | "
                f"{'match' if not mark else ('CONTRADICTS' if mark == '!' else 'no diff')} |")
        # The p a counter-signal is reported with is the one for what was OBSERVED: for the
        # opposite of a predicted direction, the uncorrected one-sided p of that opposite
        # direction; for a missing difference, the Holm p of the predicted one; for a predicted
        # `no difference` that was contradicted, the Holm-adjusted two-sided p.
        shown = None
        if by == "rank":
            if mark == "!" and spec[0] != 0:
                shown = (res["p_less"] if spec[0] > 0 else res["p_greater"], "one-sided, opposite")
            else:
                shown = (q, "Holm")
        return (cell, mark, pred, d, shown)

    # `gate`, `architecture` and the pairs in CONTRAST_SPEC carry a pre-declared per-metric
    # direction; the other cross-arm contrasts are reported descriptively (levels only, no marks).
    from . import analyze as _an
    KIND_SPEC = {"gate": GATE_EXPECTATION, "architecture": ARCH_EXPECTATION}

    def _spec(kind, a, b):
        named = CONTRAST_SPEC.get((kind, _short(a[0]), _short(b[0])))
        return getattr(_an, named) if named else KIND_SPEC.get(kind)

    _HEAD_NJ = ["| metric | why not judged | A | B | A − B | rel | A chain median | B chain median "
                "| P(A>B) | p two-sided |",
                "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"]

    def _not_judged(a, b):
        """The NOT_JUDGED fields as levels beside a marked contrast: shown, never marked."""
        out = []
        for field, why in NOT_JUDGED.items():
            r = _desc_row(a, b, field)
            if r is not None:
                cells = r.split(" | ")
                cells[1] = why          # the tier column becomes the reason
                out.append(" | ".join(cells))
        return (["Not judged (NOT_JUDGED): shown as levels, never marked.", ""] + _HEAD_NJ + out + [""]
                if out else [])
    _HEAD_DESC = ["| metric | tier | A | B | A − B | rel | A chain median | B chain median | P(A>B) "
                  "| p two-sided |",
                  "|---|:--:|---:|---:|---:|---:|---:|---:|---:|---:|"]

    def _desc_row(a, b, field):
        """A row with no expectation (a contrast with no pre-declared direction, or a NOT_JUDGED
        field): the levels and the two-sided rank test, never a verdict."""
        la, lb = level(a, field), level(b, field)
        if la is None or lb is None:
            return None
        d = la - lb
        scale = max(abs(la), abs(lb))
        rel = f"{(abs(d) / scale * 100):.0f}%" if scale else "—"
        tg = "univ" if metric_tiers.is_universal(field) else "cond"
        res = rank(a, b, field)
        pab = "—" if res["p_ab"] is None else f"{res['p_ab']:.2f}"
        return (f"| {field} | {tg} | {_fmt(la)} | {_fmt(lb)} | {_fmt(d)} | {rel} | "
                f"{_fmt(res['median_a'])} | {_fmt(res['median_b'])} | {pab} | {ranktest.fmt_p(res['p_two'])} |")

    L: list[str] = []
    counter: list[tuple] = []
    for kind, a, b in pairs(rows):
        label = (f"{_short(a[0])}/{a[2]} − {_short(b[0])}/{b[2]}  [{a[1]}]")
        spec_map = _spec(kind, a, b)
        if kind == "gate":
            # Same stack, same architecture: every metric is the SAME construct, so there is no
            # cross-arm tiering to apply — one table, every row counted.
            body = []
            fields = sorted(judged(spec_map))
            fam = family(a, b, fields, spec_map)
            for field in fields:
                r = _judge_field(a, b, field, spec_map[field], fam[field])
                if r is None:
                    continue
                cell, mark, _pred, _d, _q = r
                body.append(cell)
                if mark:
                    counter.append((kind, label, field, _pred, _d, mark, _q))
            if body:
                L += [f"### {kind}: {label}", ""] + _HEAD + body + [""] + _not_judged(a, b)
        elif spec_map is not None:
            # `architecture` and the CONTRAST_SPEC pairs: UNIVERSAL metrics headline the
            # verdict and are the ONLY ones counted as cross-arm (dis)confirmations; CONDITIONAL
            # metrics are shown as diagnostics (anchored to a per-arm unit or needing a parser some
            # arms lack), never a global ranking — the Option A policy (harness.metric_tiers).
            # Holm is applied per table: the universal metrics are one family (they are what the
            # verdict counts), the conditional diagnostics another.
            uni, cond = [], []
            fields = sorted(judged(spec_map))
            fam = {**family(a, b, [f for f in fields if metric_tiers.is_universal(f)], spec_map),
                   **family(a, b, [f for f in fields if not metric_tiers.is_universal(f)], spec_map)}
            for field in fields:
                r = _judge_field(a, b, field, spec_map[field], fam[field])
                if r is None:
                    continue
                cell, mark, _pred, _d, _q = r
                if metric_tiers.is_universal(field):
                    uni.append(cell)
                    if mark:
                        counter.append((kind, label, field, _pred, _d, mark, _q))
                else:
                    cond.append(cell)
            if uni:
                L += [f"### {kind}: {label} — cross-arm verdict (universal metrics)", ""] + _HEAD + uni + [""]
            if cond:
                L += [f"#### {kind}: {label} — architecture-conditional (diagnostic only, NOT ranked across arms)",
                      "",
                      "Anchored to a per-arm unit or needing a parser some arms lack, so a cross-arm gap",
                      "here is not apples-to-apples: read within an arm, and only across arms that share",
                      "the construct. Not counted as a cross-arm (dis)confirmation.", ""] + _HEAD + cond + [""]
            if uni or cond:
                L += _not_judged(a, b)
        else:
            # paradigm / mixed backend: no per-metric direction was pre-declared, so report
            # levels only — never marked against an expectation (that would be a manufactured
            # signal). Tier-tagged so a reader still knows which gaps are cross-arm comparable.
            rows_u = [x for x in (_desc_row(a, b, f) for f, _ in FIELDS if metric_tiers.is_universal(f)) if x]
            rows_c = [x for x in (_desc_row(a, b, f) for f, _ in FIELDS if not metric_tiers.is_universal(f)) if x]
            if rows_u or rows_c:
                L += [f"### {kind}: {label} — descriptive (no direction pre-declared for a {kind} contrast)",
                      "",
                      f"A {kind} change has no pre-declared per-metric direction here, so these are levels",
                      "only, not matched against an expectation. `univ` metrics are cross-arm comparable;",
                      "`cond` ones are per-arm diagnostics — read with care (blank sides are dropped).", ""]
                L += _HEAD_DESC + rows_u + rows_c + [""]
    if not L:
        return []
    head = ["## Declared expectations",
            "",
            "The comparisons are PRE-REGISTERED (harness.overview CONTRASTS) so each isolates ONE",
            "dimension; a pair that would vary two things at once is not formed. `gate` holds the",
            "stack and varies the condition (GATE_EXPECTATION); `architecture` holds framework and",
            "backend and varies the additive-vs-mutative FRONT END (ARCH_EXPECTATION). Run B's",
            "crossed contrasts, OfficeFloor − Spring under one front end",
            "(BACKEND_INJECTION_EXPECTATION) and TanStack − Angular over one back end",
            "(FRAMEWORK_INJECTION_EXPECTATION), were declared 2026-11-23, after Run A and before",
            "Run B was read. Run C's `control` contrasts, each stack of A and B − Svelte/Javalin",
            "(CONTROL_EXPECTATION: the two together, both layers moving along the one axis), were",
            "declared 2026-12-11, before Run C ran. These carry a pre-declared per-metric direction, so the harness marks",
            "its own disconfirmations. The other contrasts (`paradigm`, the `mixed` backend) have NO",
            "pre-declared direction and are reported descriptively (levels only) — marking one",
            "would manufacture a signal the study never predicted.",
            "",
            "Two kinds of field are never marked, whatever a declaration says (analyze.NOT_JUDGED):",
            "correctness, because a regression is a mistake and mistakes are effectively random, so",
            "a count of them shows a trend toward riskier and no more; and whole-layer erosion,",
            "which is location-blind and reads an additive arm's spread-out leaf algorithms as",
            "worse (Sagenschneider 2026, §5). Both are shown as levels beside each contrast.",
            "",
            "Each arm is ONE run (the table above names it); an arm's other runs are not pooled in.",
            "",
            "THE VERDICT RESTS ON THE CHAIN-LEVEL RANK TEST (docs/PLAN.md §3.2; harness.ranktest):",
            "each chain contributes one value, its mean over the final phase (a re-edit rate is",
            "pooled over it), and the arms are compared by the exact Mann-Whitney U, one-sided in",
            "the predicted direction (two-sided for a predicted `no difference`), Holm-adjusted",
            "within each table. A direction is observed when the adjusted p is below",
            f"{ranktest.ALPHA}; the opposite direction when its own one-sided p is, uncorrected, so",
            "the correction that guards a claim cannot hide a result against it. `P(A>B)` is the",
            "chance a chain of A beats a chain of B (0.5: no separation). A and B are LEVELS, means",
            "over every checkpoint of every chain, shown for scale; the chain medians are the",
            "final-phase values the test ranks. Where an arm has fewer than",
            f"{ranktest.MIN_CHAINS} chains no rank verdict is possible, so the row is judged by its",
            f"level (`by` = level) and a gap below {int(MATERIAL_REL * 100)}% of the larger",
            "magnitude is not a direction.",
            "",
            "Cross-arm metrics are TIERED (harness.metric_tiers): a verdict ranks only on UNIVERSAL",
            "metrics — correctness, cost, the probe, and git-only structural measures (hot_*,",
            "reedit_*, file-level impact, dup_*) that mean the same thing in every technology.",
            "CONDITIONAL metrics (parser erosion/wmc/impact-fns, per-arm entry-surface / additive-unit",
            "anchors, wired-node and boundary columns) are diagnostics only, never a cross-arm ranking.",
            ""]
    if counter:
        head_c = ["### counter-signals", "",
                  "Results against what was declared. Listed so the cost of a claim travels with it.",
                  "", "| comparison | metric | predicted | observed | A − B | p (of what was observed) |",
                  "|---|---|:--:|:--:|---:|---:|"]
        for kind, label, field, pred, d, mark, shown in counter:
            seen = "no difference" if mark == "~" else "the opposite"
            pcell = "level, no test" if shown is None else f"{ranktest.fmt_p(shown[0])} ({shown[1]})"
            head_c.append(f"| {kind}: {label} | {field} | {pred} | {seen} | {_fmt(d)} | {pcell} |")
        head_c.append("")
        return head + L + head_c
    return head + L + ["### counter-signals", "", "None: every declared expectation was met.", ""]


def _fmt(v, nd=4):
    return "—" if v is None else f"{v:.{nd}g}"


def summarise(rows: list[dict]) -> list[str]:
    """A table per field: each series' mean, its final value, and how many rows it rests on."""
    labels = series_labels(rows)
    order = sorted(set(labels.values()))
    L = ["# Cross-arm overview", "",
         f"- series: {len(order)}", f"- rows: {len(rows)}", ""]
    L += ["| series | stack | model | condition | run_id | chains | checkpoints |",
          "|---|---|---|---|---|---:|---:|"]
    seen: dict[str, dict] = defaultdict(lambda: {"chains": set(), "cps": set()})
    meta: dict[str, tuple] = {}
    for r in rows:
        key = (r["stack"], r.get("model") or "?", r.get("condition") or "?", r.get("run_id") or "?")
        lab = labels[key]
        meta[lab] = key
        seen[lab]["chains"].add(r.get("chain"))
        seen[lab]["cps"].add(r.get("checkpoint"))
    for lab in order:
        stack, model, cond, run = meta[lab]
        L.append(f"| {lab} | {stack} | {model} | {cond} | {run} | {len(seen[lab]['chains'])} "
                 f"| {len(seen[lab]['cps'])} |")
    L.append("")
    L += ["> Mean is over every checkpoint of every chain in the series; final is the last",
          "> checkpoint's chain-mean. A blank means the series carries no value for that",
          "> field — for a server-rendered arm the parser-derived front-end columns are blank",
          "> by construction, which is not the same as zero.",
          ">",
          "> Each field is tagged `[universal]` (cross-arm comparable) or `[architecture-conditional]`",
          "> (per-arm unit / parser some arms lack — compare within an arm, not as a ranking); see",
          "> harness.metric_tiers.", ""]
    for field, title in FIELDS:
        cs = curves(rows, field)
        if not cs:
            continue
        tg = "universal" if metric_tiers.is_universal(field) else "architecture-conditional"
        L += [f"## {title}  (`{field}`) — [{tg}]", "",
              "| series | mean | final | points |", "|---|---:|---:|---:|"]
        for lab in order:
            pts = cs.get(lab)
            if not pts:
                L.append(f"| {lab} | — | — | 0 |")
                continue
            vals = [v for _cp, v in pts]
            L.append(f"| {lab} | {_fmt(sum(vals) / len(vals))} | {_fmt(vals[-1])} "
                     f"| {len(pts)} |")
        L.append("")
    return L


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--results", default="results",
                    help="directory holding <run_id>/analysis/records.concat.csv (default: results)")
    ap.add_argument("--out", default=None,
                    help="output directory (default: <results>/overview)")
    ap.add_argument("--arm-run", action="append", default=[], metavar="STACK[/CONDITION]=RUN_ID",
                    help="the run that stands for an arm in the contrasts, overriding the default "
                         "(most chains, then checkpoints, then newest); repeatable")
    args = ap.parse_args()
    overrides = {}
    for spec in args.arm_run:
        key, sep, run = spec.partition("=")
        if not sep or not key or not run:
            ap.error(f"--arm-run wants STACK[/CONDITION]=RUN_ID, got {spec!r}")
        overrides[key.replace("officehq-", "")] = run

    rows = load(args.results)
    if not rows:
        print(f"no analysed runs under {args.results}/*/analysis/ — run harness.analyze first")
        return 1
    out_dir = args.out or os.path.join(args.results, "overview")
    os.makedirs(out_dir, exist_ok=True)

    labels = series_labels(rows)
    print(f"overview: {len(rows)} rows, {len(set(labels.values()))} series")
    for lab in sorted(set(labels.values())):
        print(f"  {lab}")

    # One CSV with every row, so the combined view is reproducible without re-reading
    # each run. `stack` leads, so a reader can always tell the arms apart.
    all_csv = os.path.join(out_dir, "records.all.csv")
    fields: list[str] = []
    for r in rows:
        for k in r:
            if k not in fields:
                fields.append(k)
    lead = [f for f in ("stack", "stack_origin", "model", "run_id", "condition", "chain",
                        "checkpoint") if f in fields]
    fields = lead + [f for f in fields if f not in lead]
    with open(all_csv, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)

    n_plots = 0
    if not HAVE_MPL:
        print("  (matplotlib missing: graphs skipped)")
    for field, title in FIELDS:
        if plot(rows, field, title, os.path.join(out_dir, f"{field}.png")):
            n_plots += 1

    chosen = contrast_runs(rows, overrides)
    crow = contrast_rows(rows, chosen)
    for (stack, _m, cond), c in sorted(chosen.items()):
        if c["others"]:
            print(f"  contrasts use {_short(stack)}/{cond} @ {c['run']} ({c['why']}); "
                  f"not pooled: {', '.join(c['others'])}")
    summary = os.path.join(out_dir, "overview.md")
    with open(summary, "w") as fh:
        fh.write("\n".join(summarise(rows) + contrast_runs_markdown(chosen) + judge(crow)
                            + conservation.overview_markdown(rows, labels, pairs(crow), cell_rows=crow))
                 + "\n")
    print(f"wrote {summary}")
    print(f"wrote {all_csv}")
    print(f"wrote {n_plots} graph(s) to {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
