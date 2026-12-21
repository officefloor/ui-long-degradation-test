"""Analysis: read a run's committed capture off the evolve branches, RE-SCORE it, and
emit the headline numbers + summary.md + plots.

Capture-not-derive (DESIGN.md §5, §8): the run persists only raw capture. The per-checkpoint
correctness row is rebuilt here from the raw `{test_id: passed}` map in each cpNN.json via
correctness.score_results / outcome_row — so a scoring change (or, later, a structural metric)
can be computed over OLD runs without re-invoking the agent.

Headline: the degradation slope m = OLS slope of a metric on checkpoint index, per condition,
with a chain-bootstrap CI; plus EvoScore and Zero-Regression Rate. recompute_rows also merges
PER-LAYER structural erosion/impact (metrics.compute_all over each checkpoint commit — front-end
TS at file-scope, backend Java at class-scope; separate series, never compared across layers).

Usage:
  python -m harness.analyze --config config.yaml [--run-id RID] [--out DIR] [--gammas 1,1.5,2]
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections import Counter, defaultdict

import numpy as np
import yaml

from . import (class_shape, conservation, correctness, cumulative_impact, doctor, metrics,
               parser_selftest, ranktest,
               stack_label, stack_layer_options, stack_layers, stack_repo)
from .run_experiment import CSV_FIELDS, phase_for

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    HAVE_MPL = True
except Exception:
    HAVE_MPL = False

# evolve/<run_id>/<condition>/chain<n>  (UI arm: no per-arm segment)
_BRANCH_RE = re.compile(r"^evolve/([^/]+)/([^/]+)/chain(\d+)$")
MIN_EVENTS = 5
LEVEL_MATERIAL_REL = 0.10   # a between-condition LEVEL gap below this fraction of the larger
                            # magnitude is not a direction (mirrors overview.MATERIAL_REL) — without
                            # it any nonzero gap flags a counter-signal (e.g. cost_usd by two cents).


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return math.nan


def _i0(x) -> int:
    """Integer count, treating missing/blank/NaN as 0 — for columns added after a run was
    archived, so an older records.csv still sums instead of raising."""
    v = _f(x)
    return 0 if math.isnan(v) else int(v)


def _b(x):
    return str(x).strip().lower() in ("true", "1", "yes")


def git_out(repo: str, args: list[str]) -> str:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True).stdout


# ---------------------------------------------------------------------------
# Capture reading + re-derivation (from the checkpoint COMMITS + raw capture).
# ---------------------------------------------------------------------------


def _evolve_branches(repo: str, run_id: str | None = None):
    """Yield (branch, condition, chain) for evolve branches in the single app repo."""
    out = []
    refs = git_out(repo, ["for-each-ref", "--format=%(refname:short)", "refs/heads/evolve"])
    for br in (r.strip() for r in refs.splitlines() if r.strip()):
        m = _BRANCH_RE.match(br)
        if not m:
            continue
        rid, condition, chain = m.groups()
        if run_id and rid != run_id:
            continue
        out.append((br, condition, int(chain)))
    return out


def _latest_run_id(repo: str) -> str | None:
    ids = {_BRANCH_RE.match(br).group(1) for br, *_ in _evolve_branches(repo)}
    return max(ids) if ids else None


def _read_json_blob(repo: str, ref: str, path: str) -> dict | None:
    p = subprocess.run(["git", "-C", repo, "show", f"{ref}:{path}"],
                       capture_output=True, text=True)
    if p.returncode != 0:
        return None
    try:
        return json.loads(p.stdout)
    except json.JSONDecodeError:
        return None


def _read_captures(repo: str, branch: str) -> dict[int, dict]:
    """checkpoint -> capture record, from evolve-results/capture/cpNN.json on the branch."""
    caps: dict[int, dict] = {}
    ls = git_out(repo, ["ls-tree", "-r", "--name-only", branch, "evolve-results/capture/"])
    for path in ls.splitlines():
        mt = re.search(r"cp0*(\d+)\.json$", path)
        if mt:
            rec = _read_json_blob(repo, branch, path.strip())
            if rec is not None:
                caps[int(mt.group(1))] = rec
    return caps


def _read_gates(repo: str, branch: str) -> dict[int, dict]:
    """checkpoint -> test result, from evolve-results/tests/cpNN.json on the branch: the tests
    the run's test queue ran beside the loop (the checkpoint's own spec, or the full suite at
    every gate.every-th) and committed when the chain's last one was done (harness.gate_queue).
    Empty for a chain tested in the loop, or whose results have not landed."""
    gates: dict[int, dict] = {}
    ls = git_out(repo, ["ls-tree", "-r", "--name-only", branch, "evolve-results/tests/"])
    for path in ls.splitlines():
        mt = re.search(r"/cp0*(\d+)\.json$", path)
        if mt:
            rec = _read_json_blob(repo, branch, path.strip())
            if rec is not None:
                gates[int(mt.group(1))] = rec
    return gates


def _outcome_from_capture(rec: dict) -> correctness.TestOutcome:
    """Rebuild a scored TestOutcome from a checkpoint's RAW capture (results map + detail),
    re-scoring through correctness so the numbers are derived, not read back."""
    return correctness.outcome_from_record(rec.get("tests") or {}, int(rec["checkpoint"]))


def _heartbeat_val(row: dict, field: str) -> str:
    """One metric as the progress heartbeat shows it.

    `-` means the field is BLANK (the metric did not run — e.g. the Java CK/PMD block on a
    checkpoint with no backend files yet), never a real 0: "did not run" must not read as
    "found nothing". Display only; nothing is derived from this."""
    v = row.get(field, "")
    if v is None or v == "":
        return "-"
    if isinstance(v, float):
        return f"{v:.4g}"
    return str(v)


def _metrics_row(repo: str, commit_sha: str, prev_sha: str | None, app_cfg: dict,
                 tools: dict | None = None, base_commit: str | None = None) -> dict:
    """Structural erosion/impact/placement for a checkpoint: materialise its agent commit in a
    THROWAWAY worktree and run metrics.compute_all over it (front-end TS + backend Java, per layer;
    DESIGN.md §8). `tools` drives the Java-backend CK/PMD block; `base_commit` (the chain base) drives
    cumulative change-entropy. Resilient — any failure returns {} so one bad checkpoint can't abort."""
    if not commit_sha:
        return {}
    tmp = tempfile.mkdtemp(prefix="ana-metrics-")
    try:
        r = subprocess.run(["git", "-C", repo, "worktree", "add", "--detach", "-f", tmp, commit_sha],
                           capture_output=True, text=True)
        if r.returncode != 0:
            return {}
        return metrics.compute_all(tmp, app_cfg, tools or {}, base_commit or commit_sha,
                                   prev_ref=(prev_sha or None))
    except Exception as e:  # never let a metrics failure abort the run
        print(f"    [warn] metrics failed for {commit_sha[:8]}: {e}", flush=True)
        return {}
    finally:
        subprocess.run(["git", "-C", repo, "worktree", "remove", "--force", tmp],
                       capture_output=True, text=True)
        subprocess.run(["rm", "-rf", tmp], capture_output=True, text=True)


def recompute_rows(repo: str, run_id: str, app_cfg: dict | None = None,
                   tools: dict | None = None) -> list[dict]:
    """One row per (chain, checkpoint), rebuilt from capture and re-scored. prior_passing
    accumulates within a chain so regressions / normalized_change are relative to the last
    graded checkpoint (a gate-invalid checkpoint does not advance the baseline). When app_cfg
    is given, structural metrics (metrics.compute_all) are merged in from the checkpoint commit;
    `tools` drives the Java-backend CK/PMD block."""
    rows: list[dict] = []
    branches = sorted(_evolve_branches(repo, run_id))
    n_br = len(branches)
    t_all = time.time()
    print(f"recompute: {n_br} chain branch(es)"
          + ("" if app_cfg else "  (no app config — correctness only, no structural metrics)"),
          flush=True)
    for i_br, (branch, condition, chain) in enumerate(branches, 1):
        caps = _read_captures(repo, branch)
        if not caps:
            print(f"  [{i_br}/{n_br}] {branch}: no capture — skipped", flush=True)
            continue
        # A queued test's result replaces the capture's "not tested in the loop".
        gates = _read_gates(repo, branch)
        for k, g in gates.items():
            if k in caps:
                caps[k] = {**caps[k], "tests": g.get("tests") or {}}
        n_ungated = sum(1 for rec in caps.values() if (rec.get("tests") or {}).get("gated") is False)
        n = max(caps)
        ks = sorted(caps)
        n_cp = len(ks)
        print(f"  [{i_br}/{n_br}] {branch}: {n_cp} checkpoint(s)", flush=True)
        base_commit = caps[min(caps)].get("prev_sha")  # chain base (cp01's prev) — cum change-entropy
        baseline = correctness.Baseline()   # the same scoring the live run and --resume use
        n_noop = 0        # checkpoints the agent left unchanged -> no commit -> no structural row
        n_invalid = 0     # gates that aborted -> correctness is missing, not failed
        t_chain = time.time()
        for i_cp, k in enumerate(ks, 1):
            rec = caps[k]
            outcome = _outcome_from_capture(rec)
            scored_row = baseline.score(outcome, rec.get("mutates") or [],
                                        rec.get("replaced_tests") or [])
            ag = rec.get("agent") or {}
            # The STACK this row came from. results/<run_id>/ is keyed by run id alone, so
            # without this a CSV cannot be attributed to an arm — which makes a cross-arm
            # overview impossible and an archived records.csv unciteable. Taken from the
            # capture, which records it per checkpoint, so it is the stack the run actually
            # used rather than whatever --repo happens to point at now.
            stk = rec.get("stack") or {}
            row = {
                "stack": stk.get("name") or os.path.basename(repo.rstrip("/")),
                "stack_origin": stk.get("origin") or "",
                "run_id": run_id, "model": ag.get("model") or "",
                "branch": branch, "condition": condition, "chain": chain,
                "checkpoint": k, "checkpoint_id": rec.get("checkpoint_id"),
                "phase": rec.get("phase") or phase_for(k, n),
                "checkpoint_type": rec.get("type", "additive"),
                "agent_ok": ag.get("ok"), "cost_usd": ag.get("cost_usd"),
                "input_tokens": ag.get("input_tokens"), "output_tokens": ag.get("output_tokens"),
                "num_turns": ag.get("num_turns"), "duration_ms": ag.get("duration_ms"),
                "duration_api_ms": ag.get("duration_api_ms"),
                "pinned_touched": ";".join(rec.get("pinned_touched") or []),
                "acceptance_touched": ";".join(rec.get("acceptance_touched") or []),
                "notes": "",
            }
            row.update(scored_row)
            # Raw gate counts for the pass/fail figure: every test the gate ran, unscored, so a
            # failure shows on every checkpoint it persists (regressions count only its onset).
            # Blank when the gate gave no verdict (invalid gate / broken app), never zero.
            if not (outcome.gate_invalid or outcome.app_broken or outcome.ungated
                    or outcome.partial):
                res = outcome.results
                failing = sorted(t for t, ok in res.items() if not ok)
                row.update({"tests_passed": len(res) - len(failing),
                            "tests_failed": len(failing), "failing_tests": ";".join(failing)})
            # Comprehension probe (cold reader), present only at the Act-boundary checkpoints.
            pr = rec.get("probe") or {}
            if pr:
                _recall = pr.get("probe_recall")
                row.update({
                    "probe_recall": ("" if _recall is None else round(_recall, 3)),
                    "probe_cost_usd": pr.get("probe_cost_usd"),
                    "probe_input_tokens": pr.get("probe_input_tokens"),
                    "probe_cache_read_tokens": pr.get("probe_cache_read_tokens"),
                })
            # Structural erosion/impact/placement (per layer) from the checkpoint commit (§8).
            if app_cfg:
                row.update(_metrics_row(repo, rec.get("commit_sha") or "",
                                        rec.get("prev_sha"), app_cfg, tools, base_commit))
            if outcome.gate_invalid:
                n_invalid += 1
            if not (rec.get("commit_sha") or ""):
                n_noop += 1
            rows.append(row)

            # Heartbeat, one line per CHECKPOINT (the unit that takes the time: a throwaway
            # worktree plus lizard/PMD/CK over it). Deliberately not per-metric — nearly all of
            # a checkpoint is the external tool launches, so a per-metric line would be ~20x the
            # volume while idling on exactly the steps that take the time.
            el = time.time() - t_chain
            eta = (el / i_cp) * (n_cp - i_cp)
            flags = ("  NO-OP" if not (rec.get("commit_sha") or "") else "") + \
                    ("  INVALID-GATE" if outcome.gate_invalid else "") + \
                    ("  APP-BROKEN" if outcome.app_broken else "")
            print(f"      cp{k:02d} {i_cp:>3}/{n_cp}  {el / i_cp:5.1f}s/cp  eta {eta / 60:5.1f}m"
                  f"  fe[er={_heartbeat_val(row, 'frontend_erosion')}"
                  f" sloc={_heartbeat_val(row, 'frontend_sloc')}]"
                  f"  be[er={_heartbeat_val(row, 'backend_erosion')}"
                  f" sloc={_heartbeat_val(row, 'backend_sloc')}]"
                  f"  regr={_heartbeat_val(row, 'regressions')}" + flags, flush=True)
        print(f"  recomputed {branch}: {n_cp} checkpoint(s)"
              + (f" ({n_noop} no-op)" if n_noop else "")
              + (f"  ! {n_invalid} INVALID GATE(S) — correctness excluded" if n_invalid else "")
              + (f"  ({len(gates)} queued test result(s); {n_ungated} checkpoint(s) untested)"
                 if gates or n_ungated else "")
              + f"  [{(time.time() - t_chain) / 60:.1f}m]", flush=True)
    print(f"recompute done: {len(rows)} rows from {n_br} branch(es) "
          f"in {(time.time() - t_all) / 60:.1f}m", flush=True)
    return rows


# ---------------------------------------------------------------------------
# Pure statistics (lifted from the REST arm's analyze.py; condition-keyed).
# ---------------------------------------------------------------------------


def group_key(r: dict) -> str:
    return r["condition"]


def series_by_chain(rows: list[dict], field: str) -> dict[int, list[tuple[int, float]]]:
    out: dict[int, list[tuple[int, float]]] = defaultdict(list)
    for r in rows:
        v = _f(r.get(field))
        if not math.isnan(v):
            out[int(r["chain"])].append((int(r["checkpoint"]), v))
    for c in out:
        out[c].sort()
    return out


def ols_slope(xs: np.ndarray, ys: np.ndarray) -> float:
    if len(xs) < 2:
        return math.nan
    return float(np.polyfit(xs, ys, 1)[0])


def _bucket_by_checkpoint(chain_series, sample=None) -> dict[int, list[float]]:
    keys = list(chain_series) if sample is None else sample
    acc: dict[int, list[float]] = defaultdict(list)
    for c in keys:
        for k, v in chain_series[c]:
            acc[k].append(v)
    return acc


def _mean_curve_slope(chain_series, sample) -> float:
    acc = _bucket_by_checkpoint(chain_series, sample)
    ks = sorted(acc)
    if len(ks) < 2:
        return math.nan
    return ols_slope(np.array(ks, dtype=float), np.array([np.mean(acc[k]) for k in ks]))


def bootstrap_slope(chain_series, n_boot: int = 2000, seed: int = 0):
    chains = list(chain_series.keys())
    if not chains:
        return (math.nan, math.nan, math.nan)
    point = _mean_curve_slope(chain_series, chains)
    if len(chains) < 2:
        # One chain resamples to itself every time → a zero-width CI that would falsely "exclude 0".
        return (point, math.nan, math.nan)
    rng = np.random.default_rng(seed)
    slopes = []
    for _ in range(n_boot):
        s = _mean_curve_slope(chain_series, list(rng.choice(chains, len(chains), replace=True)))
        if not math.isnan(s):
            slopes.append(s)
    if not slopes:
        return (point, math.nan, math.nan)
    lo, hi = np.percentile(slopes, [2.5, 97.5])
    return (point, float(lo), float(hi))


def bootstrap_diff_slope(rows_a: list[dict], rows_b: list[dict], field: str,
                         n_boot: int = 2000, seed: int = 0):
    """Bootstrap CI for slope(A) - slope(B): the paired between-condition test."""
    sa, sb = series_by_chain(rows_a, field), series_by_chain(rows_b, field)
    if not sa or not sb:
        return (math.nan, math.nan, math.nan)
    ka, kb = list(sa), list(sb)
    point = _mean_curve_slope(sa, ka) - _mean_curve_slope(sb, kb)
    if len(ka) < 2 or len(kb) < 2:
        # A side with one chain resamples to itself → degenerate CI; report the point, CI n/a.
        return (point, math.nan, math.nan)
    rng = np.random.default_rng(seed)
    diffs = []
    for _ in range(n_boot):
        da = _mean_curve_slope(sa, list(rng.choice(ka, len(ka), replace=True)))
        db = _mean_curve_slope(sb, list(rng.choice(kb, len(kb), replace=True)))
        if not (math.isnan(da) or math.isnan(db)):
            diffs.append(da - db)
    if not diffs:
        return (point, math.nan, math.nan)
    lo, hi = np.percentile(diffs, [2.5, 97.5])
    return (point, float(lo), float(hi))


def _rankdata(a: np.ndarray) -> np.ndarray:
    a = np.asarray(a, dtype=float)
    order = a.argsort()
    ranks = np.empty(len(a), dtype=float)
    ranks[order] = np.arange(1, len(a) + 1)
    _, inv, cnt = np.unique(a, return_inverse=True, return_counts=True)
    sums = np.zeros(len(cnt))
    np.add.at(sums, inv, ranks)
    return (sums / cnt)[inv]


def _spearman(x: np.ndarray, y: np.ndarray) -> float:
    if len(x) < 3:
        return math.nan
    rx, ry = _rankdata(x), _rankdata(y)
    if rx.std() == 0 or ry.std() == 0:
        return math.nan
    return float(np.corrcoef(rx, ry)[0, 1])


def _informative(vals: list[float]) -> int:
    if not vals:
        return 0
    counts = Counter(vals)
    return len(vals) - counts.most_common(1)[0][1]


def spearman_ci(rows: list[dict], xf: str, yf: str, n_boot: int = 1000, seed: int = 0):
    by_chain: dict[int, list[tuple[float, float]]] = defaultdict(list)
    for r in rows:
        xv, yv = _f(r.get(xf, "")), _f(r.get(yf, ""))
        if not (math.isnan(xv) or math.isnan(yv)):
            by_chain[int(r["chain"])].append((xv, yv))
    chains = [c for c in by_chain if by_chain[c]]
    pts = [p for c in chains for p in by_chain[c]]
    n = len(pts)
    k = _informative([p[1] for p in pts])
    if n < 5 or k < MIN_EVENTS:
        return (math.nan, math.nan, math.nan, n, k)
    rho = _spearman(np.array([p[0] for p in pts]), np.array([p[1] for p in pts]))
    rng = np.random.default_rng(seed)
    boots = []
    for _ in range(n_boot):
        sample = rng.choice(chains, len(chains), replace=True)
        pp = [p for c in sample for p in by_chain[c]]
        if len(pp) >= 5:
            b = _spearman(np.array([p[0] for p in pp]), np.array([p[1] for p in pp]))
            if not math.isnan(b):
                boots.append(b)
    if not boots:
        return (rho, math.nan, math.nan, n, k)
    lo, hi = np.percentile(boots, [2.5, 97.5])
    return (rho, float(lo), float(hi), n, k)


def phase_means(rows: list[dict], field: str):
    order = ["early", "mid", "late"]
    acc = defaultdict(list)
    for r in rows:
        v = _f(r.get(field))
        if not math.isnan(v):
            acc[str(r.get("phase", "")).lower()].append(v)
    return order, [float(np.mean(acc[p])) if acc[p] else math.nan for p in order]


def scored(rows: list[dict]) -> list[dict]:
    """Rows whose gate returned a verdict on the WHOLE suite. A checkpoint with no test, or only
    its own spec (the full suite runs at every gate.every-th), or a gate-invalid one carries no
    regression figures; one whose app was broken (no build, never ready, died on both attempts) is
    counted on its own (regression_summary's app_broken), never as regressions."""
    return [r for r in rows if not _b(r.get("gate_invalid")) and not _b(r.get("app_broken"))
            and not _ungated(r) and not _checkpoint_only(r)]


def _ungated(r: dict) -> bool:
    """No test ran at this checkpoint (rows from before the field existed were all gated)."""
    return str(r.get("gated", "")).strip().lower() in ("false", "0", "no")


def _checkpoint_only(r: dict) -> bool:
    """Only the checkpoint's own spec ran here, not the full suite."""
    return str(r.get("gated", "")).strip().lower() == "checkpoint"


def own_spec_pass(rows: list[dict]) -> tuple[int, int]:
    """(checkpoints whose own spec passed, checkpoints whose own spec gave a verdict), from the
    checkpoint tests and the full ones alike: did the agent make each change it was asked for."""
    graded = [r for r in rows if not _b(r.get("gate_invalid")) and not _b(r.get("app_broken"))
              and not _ungated(r) and str(r.get("iso_pass", "")).strip() != ""]
    return sum(1 for r in graded if _b(r.get("iso_pass"))), len(graded)


def evoscore(rows: list[dict], gamma: float) -> float:
    per_chain = defaultdict(list)
    for r in scored(rows):
        per_chain[int(r["chain"])].append((int(r["checkpoint"]), 1.0 if _b(r.get("strict_pass")) else 0.0))
    scores = []
    for _c, pairs in per_chain.items():
        pairs.sort()
        num = sum(gamma ** i * v for i, (_, v) in enumerate(pairs))
        den = sum(gamma ** i for i, _ in enumerate(pairs))
        if den > 0:
            scores.append(num / den)
    return float(np.mean(scores)) if scores else math.nan


def zero_regression_rate(rows: list[dict], field: str = "regressions") -> float:
    per_chain = defaultdict(int)
    seen = set()
    for r in scored(rows):
        c = int(r["chain"])
        seen.add(c)
        per_chain[c] += _i0(r.get(field))
    if not seen:
        return math.nan
    return sum(1 for c in seen if per_chain[c] == 0) / len(seen)


_SOURCE_CHANGE = ("frontend_diff_added", "frontend_diff_removed", "backend_diff_added",
                  "backend_diff_removed")


def no_change_lines(rows: list[dict]) -> list[str]:
    """Checkpoints whose own test passed although the agent changed no source line (in either
    layer's source globs): the request asked for something the app already did, so the
    checkpoint measured nothing for that chain. Read from what every run records — the gate's
    own-test result and the per-layer diff — at no extra cost. Silent when the diff columns are
    absent (a run analysed without structural metrics)."""
    known = [r for r in scored(rows)
             if all(str(r.get(f, "")) not in ("", "nan") for f in _SOURCE_CHANGE)]
    if not known:
        return []
    none = [r for r in known if _b(r.get("iso_pass")) and sum(_num(r.get(f)) for f in _SOURCE_CHANGE) == 0]
    by_chain: dict[int, list[str]] = defaultdict(list)
    for r in none:
        by_chain[int(r["chain"])].append(f"cp{int(r['checkpoint']):02d}")
    lines = [f"- own test passing with no source change: {len(none)}/{len(known)} checkpoints "
             f"(the request was already met — candidates to tighten)"]
    lines += [f"  - chain {c}: {', '.join(cps)}" for c, cps in sorted(by_chain.items())]
    return lines


def regression_summary(rows: list[dict]) -> dict:
    graded = scored(rows)
    total = sum(int(_f(r.get("regressions")) or 0) for r in graded)
    true = sum(int(_f(r.get("true_regressions")) or 0) for r in graded)
    ad = sum(int(_f(r.get("anchor_drift")) or 0) for r in graded)
    bl = sum(int(_f(r.get("behaviour_loss")) or 0) for r in graded)
    sp = sum(int(_f(r.get("seed_path")) or 0) for r in graded)
    inf = sum(_i0(r.get("infrastructure")) for r in graded)   # absent before this label existed
    n_mut = sum(1 for r in graded if str(r.get("checkpoint_type", "")).strip() == "mutative")
    unsat = sum(_i0(r.get("unsatisfied_replacement")) for r in graded)
    # intended = tests a copy retired or renamed; recorded per row from this change on (older rows
    # fall back to total - true, which also held changed copies and infrastructure)
    has_int = all(str(r.get("intended_regressions", "")) not in ("", "nan") for r in graded)
    intended = (sum(_i0(r.get("intended_regressions")) for r in graded) if has_int and graded
                else total - true)
    return {"total": total, "true": true, "intended": intended, "mutative_cps": n_mut,
            "invalid_gates": sum(1 for r in rows if _b(r.get("gate_invalid"))),
            "ungated": sum(1 for r in rows if _ungated(r)),
            "checkpoint_only": sum(1 for r in rows if _checkpoint_only(r)),
            "app_broken": sum(1 for r in rows if _b(r.get("app_broken"))),
            "unsatisfied_replacement": unsat,
            "anchor_drift": ad, "behaviour_loss": bl, "seed_path": sp, "infrastructure": inf}


PLOT_FIELDS = [
    ("strict_pass", "Strict pass (all selected specs green)"),
    ("regressions", "Regressions per checkpoint"),
    ("true_regressions", "True regressions (excl. intended mutations)"),
    ("normalized_change", "Normalized change (SWE-CI)"),
    ("cost_usd", "Agent cost per checkpoint (USD)"),
    # Structural erosion / impact, PER LAYER (DESIGN.md §8) — separate series, never compared
    # across layers (front-end is file-scope, backend is class-scope).
    ("frontend_erosion", "Front-end erosion (TS)"),
    ("backend_erosion", "Backend erosion (Java)"),
    ("frontend_impact_composite", "Front-end blast-radius impact (TS)"),
    ("backend_impact_composite", "Backend blast-radius impact (Java)"),
    # Declaration-free co-metrics (no shared_surfaces list, no parser) — the pair that compares
    # across stacks: which files the run keeps reopening, and how much settled code it destroys.
    ("frontend_hot_share", "Front-end churn in its 3 hottest files (share)"),
    ("backend_hot_share", "Backend churn in its 3 hottest files (share)"),
    ("frontend_reedit_lines_rate", "Front-end settled lines replaced (share of lines touched)"),
    ("backend_reedit_lines_rate", "Backend settled lines replaced (share of lines touched)"),
    ("frontend_reedit_age_mean", "Front-end age of replaced lines (checkpoints)"),
    ("backend_reedit_age_mean", "Backend age of replaced lines (checkpoints)"),
    # Deep metrics (harness.deep_metrics). DUPLICATION is the counter-hypothesis for an additive
    # architecture: adding a file instead of editing one is only better if the file is not a copy.
    ("frontend_dup_density", "Front-end duplicated lines (share of LOC)"),
    ("backend_dup_density", "Backend duplicated lines (share of LOC)"),
    ("frontend_dup_evolved_density", "Front-end duplication in the evolving footprint"),
    ("backend_dup_evolved_density", "Backend duplication in the evolving footprint"),
    ("frontend_dup_cross_area_pairs", "Front-end cross-feature clone pairs"),
    ("frontend_verbosity", "Front-end verbosity (clone or smell lines / LOC)"),
    ("backend_verbosity", "Backend verbosity (clone or smell lines / LOC)"),
    # Role-comparable entry surface, rather than whichever file happens to be heaviest.
    ("frontend_wmc_handler", "Front-end WMC of the entry surface"),
    ("backend_wmc_handler", "Backend WMC of the entry surface"),
    ("frontend_erosion_handler", "Front-end erosion of the entry surface"),
    ("backend_erosion_handler", "Backend erosion of the entry surface"),
    ("frontend_existing_fns_modified", "Front-end pre-existing functions disturbed"),
    ("backend_existing_fns_modified", "Backend pre-existing functions disturbed"),
    # The declared additive unit: count rising while size stays flat is the healthy shape.
    ("frontend_fnpkg_count", "Front-end additive units declared"),
    ("frontend_fnpkg_nloc_max", "Front-end largest additive unit (NLOC)"),
    # Comprehension load per wired node, and how much of it each node owns alone.
    ("backend_node_cc_median", "Backend CC reachable from one node (median)"),
    ("backend_node_exclusive_share", "Backend node-exclusive CC share"),
    # Contract check, not an erosion measure: files the STACK declares frozen (shared_surfaces).
    ("frontend_boundary", "Front-end boundary violations"),
    ("backend_boundary", "Backend boundary violations"),
]


def plot_metric(groups: dict, field: str, title: str, out_path: str) -> None:
    if not HAVE_MPL:
        return
    plt.figure(figsize=(7, 4.2))
    any_line = False
    for cond, rows in sorted(groups.items()):
        cs = series_by_chain(rows, field)
        if not cs:
            continue
        acc = _bucket_by_checkpoint(cs)
        ks = sorted(acc)
        if not ks:
            continue
        mean = [np.mean(acc[k]) for k in ks]
        sd = [np.std(acc[k]) for k in ks]
        line, = plt.plot(ks, mean, marker="o", label=cond)
        plt.fill_between(ks, np.array(mean) - np.array(sd), np.array(mean) + np.array(sd),
                         alpha=0.15, color=line.get_color())
        any_line = True
    if not any_line:
        plt.close()
        return
    plt.title(title)
    plt.xlabel("checkpoint")
    plt.ylabel(field)
    plt.legend(fontsize=8)
    plt.tight_layout()
    plt.savefig(out_path, dpi=130)
    plt.close()


# Trajectory plots ONLY — kept out of PLOT_FIELDS because that list also drives the summary's
# slope table and the between-condition comparison, and ~100 more rows there would bury the
# headline. These are the REST arm's figure set, mapped onto the per-layer columns this harness
# already records. A field a layer does not compute (CK/PMD/Halstead/MI are Java-only) yields no
# series, and plot_metric then writes no file rather than an empty frame.
_LAYER_NAME = {"frontend": "Front-end", "backend": "Backend"}
_EXTRA_PLOT_BASES = [
    # Amount — how much code and complexity exists.
    ("total_cc", "total cyclomatic complexity"),
    ("total_files", "files"),
    ("total_fns", "functions"),
    ("total_dirs", "directories"),
    ("source_loc", "source lines of code"),
    ("evolved_loc", "lines in the evolving footprint"),
    ("files_created", "files created per checkpoint"),
    ("files_modified", "files modified per checkpoint"),
    ("dirs_touched", "directories touched per checkpoint"),
    # Where the complexity sits.
    ("wmc_max", "WMC of the heaviest unit"),
    ("wmc_median", "median WMC per unit"),
    ("hotspot_cc", "CC of the hottest function"),
    ("hotspot_nloc", "NLOC of the hottest function"),
    ("entry_cc", "CC of the entry function"),
    ("over_threshold", "functions over the CC threshold"),
    ("ccdist_file_gini", "Gini of CC across files"),
    ("ccdist_file_hhi", "HHI of CC across files"),
    ("ccdist_file_hnorm", "normalised entropy of CC across files"),
    ("ccdist_file_top1", "share of CC in the heaviest file"),
    ("ccdist_file_top5", "share of CC in the heaviest 5 files"),
    ("ccdist_fn_gini", "Gini of CC across functions"),
    ("ccdist_fn_hhi", "HHI of CC across functions"),
    ("ccdist_dir_hhi", "HHI of CC across directories"),
    ("cogdist_fn_hhi", "HHI of cognitive complexity across functions"),
    ("wmcdist_class_hhi", "HHI of WMC across classes"),
    ("voldist_file_hhi", "HHI of Halstead volume across files"),
    # Where the change lands.
    ("change_entropy_norm", "normalised entropy of change (per checkpoint)"),
    ("change_top1", "share of change in one file (per checkpoint)"),
    ("cum_change_entropy_norm", "normalised entropy of cumulative change"),
    ("cum_change_files", "files ever changed"),
    ("cum_change_hhi", "HHI of cumulative change"),
    ("cum_change_top1", "share of cumulative change in one file"),
    ("cum_change_top5", "share of cumulative change in 5 files"),
    ("reedit_rate", "re-edit rate (share of changed lines that were settled)"),
    ("impact_mutation", "impact: mutation component"),
    ("impact_addition", "impact: addition component"),
    # Duplication detail.
    ("dup_cross_file_ratio", "share of clone pairs spanning files"),
    ("dup_cross_package_pairs", "clone pairs spanning packages"),
    ("dup_largest_lines", "largest clone (lines)"),
    # Chidamber-Kemerer (Java).
    ("ck_wmc_total", "CK WMC total"),
    ("ck_cbo_mean", "CK coupling between objects (mean)"),
    ("ck_cbo_max", "CK coupling between objects (max)"),
    ("ck_rfc_mean", "CK response for class (mean)"),
    ("ck_rfc_max", "CK response for class (max)"),
    ("ck_lcom_mean", "CK LCOM (mean)"),
    ("ck_lcom_max", "CK LCOM (max)"),
    ("ck_lcom_star_mean", "CK LCOM* (mean)"),
    ("ck_tcc_mean", "CK tight class cohesion (mean)"),
    ("ck_lcc_mean", "CK loose class cohesion (mean)"),
    ("ck_dit_mean", "CK depth of inheritance (mean)"),
    ("ck_fanout_mean", "CK fan-out (mean)"),
    ("ck_fanin_max", "CK fan-in (max)"),
    # PMD (Java).
    ("pmd_god_classes", "PMD god classes"),
    ("pmd_data_classes", "PMD data classes"),
    ("pmd_demeter_violations", "PMD Law of Demeter violations"),
    ("pmd_cognitive_total", "PMD cognitive complexity (total)"),
    ("pmd_cognitive_max", "PMD cognitive complexity (max)"),
    ("pmd_npath_total", "PMD NPath (total)"),
    ("pmd_npath_max", "PMD NPath (max)"),
    # Maintainability.
    ("mi_mean", "maintainability index (mean)"),
    ("mi_min", "maintainability index (min)"),
    ("halstead_volume", "Halstead volume"),
    ("halstead_effort", "Halstead effort"),
    # Front-end additive units.
    ("fnpkg_cc_max", "most complex additive unit (CC)"),
    ("fnpkg_nloc_avg", "mean additive unit size (NLOC)"),
    # Additive against mutative: existing signatures widened against functions added (Java;
    # harness/signatures.py).
    ("sig_churn_share", "signature churn: existing signatures changed, of changed + added"),
]
EXTRA_PLOT_FIELDS = (
    [(f"{layer}_{base}", f"{_LAYER_NAME[layer]} {label}")
     for layer in ("frontend", "backend") for base, label in _EXTRA_PLOT_BASES]
    + [("num_turns", "Agent turns per checkpoint"),
       ("output_tokens", "Agent output tokens per checkpoint"),
       ("duration_api_ms", "Agent API time per checkpoint (ms)")])

# Tip values per chain, one panel per field (see plot_chain_strip).
STRIP_FIELDS = ["backend_ccdist_file_top5", "backend_cum_change_top5", "backend_wmc_handler",
                "frontend_ccdist_file_top5", "frontend_cum_change_top5", "frontend_wmc_handler"]


def _mean_series(rows: list[dict], field: str):
    acc = _bucket_by_checkpoint(series_by_chain(rows, field))
    ks = sorted(acc)
    return ks, [float(np.mean(acc[k])) for k in ks]


def _cond_colors(groups: dict) -> dict:
    # The default colour cycle in condition order, so a condition keeps the colour plot_metric
    # gives it.
    cyc = plt.rcParams["axes.prop_cycle"].by_key()["color"]
    return {c: cyc[i % len(cyc)] for i, c in enumerate(sorted(groups))}


def _despine(ax) -> None:
    ax.grid(True, alpha=0.18, linewidth=0.6)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)


def plot_conservation(groups: dict, layer: str, out_path: str) -> None:
    """Amount against placement for one layer: is complexity conserved while its placement
    diverges? Two stacked panels sharing x, never a dual axis — the quantities have different
    units, and two y-scales on one frame invite the eye to read a relationship from scaling."""
    if not HAVE_MPL:
        return
    top_choices = [(f"{layer}_total_cc", "AMOUNT — total cyclomatic complexity"),
                   (f"{layer}_source_loc", "AMOUNT — source lines (fallback: total_cc absent)")]
    bottom_choices = [(f"{layer}_ccdist_file_top5",
                       "PLACEMENT — share of all CC in the heaviest 5 files"),
                      (f"{layer}_cum_change_top5", "PLACEMENT — share of all change in 5 files")]

    def _pick(choices):
        for field, label in choices:
            if any(series_by_chain(r, field) for r in groups.values()):
                return field, label
        return None, None
    top, top_label = _pick(top_choices)
    bottom, bottom_label = _pick(bottom_choices)
    if not top or not bottom:
        return
    colors = _cond_colors(groups)
    fig, axes = plt.subplots(2, 1, figsize=(7.2, 6.4), sharex=True)
    for ax, field, label in ((axes[0], top, top_label), (axes[1], bottom, bottom_label)):
        for cond, rows in sorted(groups.items()):
            ks, mean = _mean_series(rows, field)
            if not ks:
                continue
            ax.plot(ks, mean, linewidth=2, color=colors[cond], label=cond)
            if len(ks) > 1:
                ax.annotate(f"{mean[-1]:.4g}", (ks[-1], mean[-1]), textcoords="offset points",
                            xytext=(4, 0), fontsize=8, color="#52514e", va="center")
        ax.set_title(label, fontsize=10, loc="left")
        ax.set_ylabel(field, fontsize=9)
        _despine(ax)
    axes[1].set_xlabel("checkpoint")
    axes[0].legend(fontsize=8, frameon=False)
    fig.suptitle(f"{_LAYER_NAME[layer]}: complexity amount vs placement", fontsize=12)
    fig.tight_layout()
    fig.savefig(out_path, dpi=130)
    plt.close(fig)


def plot_lorenz(groups: dict, layer: str, out_path: str) -> None:
    """Lorenz curve of CC across files at the chain tips — how to SHOW a Gini. Each
    condition's curve is the mean of its chains' tip curves; the diagonal is equality."""
    if not HAVE_MPL:
        return
    field = f"{layer}_ccdist_file_lorenz"
    colors = _cond_colors(groups)
    fig, ax = plt.subplots(figsize=(6.2, 5.2))
    drew = False
    for cond, rows in sorted(groups.items()):
        tips: dict[int, dict] = {}
        for r in rows:
            if r.get(field):
                c, k = int(r["chain"]), int(r["checkpoint"])
                if c not in tips or k > int(tips[c]["checkpoint"]):
                    tips[c] = r
        curves, nfiles = [], []
        for tip in tips.values():
            try:
                curves.append([float(x) for x in tip[field].split(",")])
            except (ValueError, AttributeError):
                continue
            nf = _f(tip.get(f"{layer}_total_files"))
            if not math.isnan(nf):
                nfiles.append(nf)
        if not curves:
            continue
        width = min(len(c) for c in curves)
        mean = [float(np.mean([c[i] for c in curves])) for i in range(width)]
        xs = [i / (width - 1) for i in range(width)]
        lbl = cond + (f" ({np.mean(nfiles):.0f} files)" if nfiles else "")
        ax.plot(xs, mean, linewidth=2, marker="o", markersize=4, color=colors[cond], label=lbl)
        drew = True
    if not drew:
        plt.close(fig)
        return
    ax.plot([0, 1], [0, 1], linewidth=1, linestyle="--", color="#9b9a93",
            label="perfect equality")
    ax.set_xlabel("cumulative share of files (least complex first)")
    ax.set_ylabel("cumulative share of total cyclomatic complexity")
    ax.set_title(f"{_LAYER_NAME[layer]}: Lorenz curve of CC across files (chain tips)",
                 fontsize=11)
    _despine(ax)
    ax.legend(fontsize=8, frameon=False, loc="upper left")
    fig.tight_layout()
    fig.savefig(out_path, dpi=130)
    plt.close(fig)


def plot_chain_strip(groups: dict, fields: list[str], out_path: str) -> None:
    """One dot per chain at its tip, bar = condition mean. A mean curve hides the spread
    between chains, and with ten chains from one prompt the spread is itself a finding."""
    if not HAVE_MPL:
        return
    fields = [f for f in fields if any(series_by_chain(r, f) for r in groups.values())]
    if not fields:
        return
    colors = _cond_colors(groups)
    fig, axes = plt.subplots(1, len(fields), figsize=(2.6 * len(fields) + 1.4, 4.0))
    if len(fields) == 1:
        axes = [axes]
    for ax, field in zip(axes, fields):
        labels = []
        for i, (cond, rows) in enumerate(sorted(groups.items())):
            tips = [pts[-1][1] for pts in series_by_chain(rows, field).values() if pts]
            if not tips:
                continue
            jitter = (np.random.default_rng(0).random(len(tips)) - 0.5) * 0.18
            ax.scatter([i + j for j in jitter], tips, s=34, alpha=0.85, color=colors[cond],
                       edgecolors="#fcfcfb", linewidths=0.8)
            ax.hlines(float(np.mean(tips)), i - 0.28, i + 0.28, color=colors[cond],
                      linewidth=2)
            labels.append((i, cond))
        ax.set_xticks([i for i, _ in labels])
        ax.set_xticklabels([c for _, c in labels], fontsize=8, rotation=20)
        ax.set_title(field, fontsize=9)
        ax.grid(True, axis="y", alpha=0.18, linewidth=0.6)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
    fig.suptitle("Per-chain values at the chain tip (bar = condition mean)", fontsize=11)
    fig.tight_layout()
    fig.savefig(out_path, dpi=130)
    plt.close(fig)


_PASS, _FAIL, _SURFACE, _MUTED = "#0ca30c", "#d03b3b", "#fcfcfb", "#6b6b68"
# Failing specs, most failures first; a fifth and later spec folds into "other" rather than
# taking a generated colour.
_FAIL_SHADES = ["#d03b3b", "#e8807a", "#a32a2a", "#f2b3ae"]
_FAIL_OTHER = "#9b9a93"


def plot_tests_pass_fail(groups: dict, out_path: str) -> None:
    """Tests passing vs failing at each checkpoint, two panels per condition sharing x: the
    stacked pass/fail total, then the failing count alone split by the spec that fails. The
    second panel is its own chart, not a second y-scale — a handful of failures among hundreds
    of tests is a hairline on the stacked total. Values are means over a condition's chains."""
    if not HAVE_MPL:
        return
    conds = [c for c in sorted(groups) if series_by_chain(groups[c], "tests_passed")]
    if not conds:
        return
    fig, axes = plt.subplots(2 * len(conds), 1, figsize=(12, 8 * len(conds)), sharex=True,
                             squeeze=False, facecolor=_SURFACE,
                             gridspec_kw={"height_ratios": [3, 2] * len(conds), "hspace": 0.18})
    axes = axes[:, 0]
    k_max = 1
    for i, cond in enumerate(conds):
        rows = groups[cond]
        top, bottom = axes[2 * i], axes[2 * i + 1]
        n_chains = len(series_by_chain(rows, "tests_passed"))
        acc_p = _bucket_by_checkpoint(series_by_chain(rows, "tests_passed"))
        acc_f = _bucket_by_checkpoint(series_by_chain(rows, "tests_failed"))
        ks = sorted(acc_p)
        k_max = max(k_max, ks[-1])
        passed = [float(np.mean(acc_p[k])) for k in ks]
        failed = [float(np.mean(acc_f[k])) for k in ks]
        # failing tests per spec, summed over chains then divided by the chains graded there
        per_spec: dict[str, dict[int, float]] = defaultdict(lambda: defaultdict(float))
        for r in rows:
            if _f(r.get("tests_failed")) > 0:
                k = int(r["checkpoint"])
                for t in (r.get("failing_tests") or "").split(";"):
                    if t:
                        per_spec[t.split(".spec")[0].split("::")[0]][k] += 1 / len(acc_p[k])
        ranked = sorted(per_spec, key=lambda s: (-sum(per_spec[s].values()), s))
        shown, rest = ranked[:len(_FAIL_SHADES)], ranked[len(_FAIL_SHADES):]
        layers = [(s, c, [per_spec[s].get(k, 0.0) for k in ks]) for s, c in zip(shown, _FAIL_SHADES)]
        if rest:
            layers.append((f"other ({len(rest)} specs)", _FAIL_OTHER,
                           [sum(per_spec[s].get(k, 0.0) for s in rest) for k in ks]))

        for ax in (top, bottom):
            ax.set_facecolor(_SURFACE)
            ax.grid(axis="y", color="#e6e6e3", linewidth=0.8)
            ax.set_axisbelow(True)
            for side in ("top", "right"):
                ax.spines[side].set_visible(False)
        first_fail = next((k for k, f in zip(ks, failed) if f > 0), None)
        if first_fail is not None:
            for ax in (top, bottom):
                ax.axvline(first_fail, color=_MUTED, linewidth=1, linestyle=(0, (3, 3)))
            top.text(first_fail - 2, max(passed) * 0.04, f"cp{first_fail}: first failure",
                     color=_MUTED, fontsize=9, ha="right")

        top.stackplot(ks, passed, failed, colors=[_PASS, _FAIL], alpha=0.85, edgecolor=_SURFACE,
                      linewidth=0.5, labels=["passing", "failing"])
        top.set_ylim(0, max(p + f for p, f in zip(passed, failed)) * 1.08)
        top.set_ylabel("tests (stacked)")
        top.legend(loc="upper left", frameon=False)
        top.text(ks[-1], passed[-1] + failed[-1], f" {passed[-1]:.4g} pass\n {failed[-1]:.4g} fail",
                 va="center", fontsize=9)
        r0 = rows[0]
        chains = "" if n_chains == 1 else f" · mean of {n_chains} chains"
        top.set_title(f"{r0.get('stack', '')} · run {r0.get('run_id', '')} · {cond}{chains} · "
                      "tests passing vs failing per checkpoint", loc="left", fontsize=12)

        base = [0.0] * len(ks)
        for label, color, vals in layers:
            bottom.bar(ks, vals, bottom=base, width=1.0, color=color, edgecolor=_SURFACE,
                       linewidth=0.3, label=label)
            base = [b + v for b, v in zip(base, vals)]
        f_max = max(failed) if failed else 0
        bottom.set_ylim(0, f_max + 1)
        if f_max <= 10:
            bottom.set_yticks(range(0, int(math.ceil(f_max)) + 2))
        bottom.set_ylabel("failing tests")
        if layers:
            bottom.legend(loc="upper left", frameon=False, fontsize=9, title="failing spec",
                          title_fontsize=9)
    axes[-1].set_xlabel("checkpoint")
    axes[-1].set_xlim(1, k_max)
    fig.savefig(out_path, dpi=130, bbox_inches="tight", facecolor=_SURFACE)
    plt.close(fig)


def write_plots(by_cond: dict, out_dir: str) -> list[str]:
    """Every figure for a run; returns the names of the PNGs actually written."""
    if not HAVE_MPL:
        return []
    fields = PLOT_FIELDS + EXTRA_PLOT_FIELDS
    print(f"plotting {len(fields)} metric(s) + purpose-built figures", flush=True)
    for i_pf, (field, label) in enumerate(fields, 1):
        print(f"  [{i_pf}/{len(fields)}] {field}", flush=True)
        plot_metric(by_cond, field, label, os.path.join(out_dir, f"{field}.png"))
    # Purpose-built figures are best-effort: one failing must not lose the rest of the analysis.
    custom = [(f"{layer}_{name}", lambda p, fn=fn, layer=layer: fn(by_cond, layer, p))
              for layer in ("frontend", "backend")
              for name, fn in (("conservation", plot_conservation), ("lorenz", plot_lorenz))]
    custom.append(("chain_strip", lambda p: plot_chain_strip(by_cond, STRIP_FIELDS, p)))
    custom.append(("tests_pass_fail", lambda p: plot_tests_pass_fail(by_cond, p)))
    for name, draw in custom:
        try:
            draw(os.path.join(out_dir, f"{name}.png"))
        except Exception as exc:                   # noqa: BLE001 - reported, not raised
            print(f"  ({name} figure failed: {exc})", flush=True)
    names = [f for f, _ in fields] + [n for n, _ in custom]
    return [n for n in names if os.path.isfile(os.path.join(out_dir, f"{n}.png"))]


# ---------------------------------------------------------------------------


def _fmt_ci(t) -> str:
    p, lo, hi = t
    if any(math.isnan(x) for x in (p, lo, hi)):
        return f"{p:+.4f} (CI n/a)" if not math.isnan(p) else "n/a"
    excl = "excludes 0" if (lo > 0 or hi < 0) else "includes 0"
    return f"{p:+.4f} [{lo:+.4f}, {hi:+.4f}] ({excl})"


# ── Pre-declared expectations ─────────────────────────────────────────────────────────────────
# What each metric is PREDICTED to do, declared in code so a run marks its own disconfirmations.
# Without this, any result can be narrated after the fact: a metric that moves the right way is
# evidence, one that does not gets explained away. Ported from the REST arm, which puts it
# plainly — "declaring these BEFORE reading the run is what makes the counter-signal section
# meaningful".
#
# HONESTY NOTE, which matters more than the mechanism: the four runs already recorded here
# (react and tanstack x gated and just-solve) were read BEFORE these entries were written, so for
# those runs the marks are DESCRIPTIVE, not confirmatory. The first genuine test of these
# declarations is the next run — tanstack-spring, tanstack-mixed, htmx-*, angular-*. Saying so is
# the point; a pre-registration backdated over data it was derived from is worse than none.
#
# Each entry is (expected sign, dimension) for the BETWEEN-CONDITION comparison that analyze
# computes, oriented `gated - just-solve`:
#     +1  gated is HIGHER       -1  gated is LOWER       0  no difference predicted
#     "slope"  the trajectory claim   "level"  the end-state claim   "both"  both
# The dimension is not decoration: testing a level claim as a slope is a category error that
# manufactures a false counter-signal.
GATE_EXPECTATION = {
    # The gate's OWN target. impact_gate.cognitive_max is a declared bound, so gated runs must
    # sit below it and ungated runs are free to exceed it.
    "backend_pmd_cognitive_max": (-1, "level"),
    "backend_pmd_cognitive_mean": (-1, "level"),
    "frontend_pmd_cognitive_max": (-1, "level"),
    # Consequences of bounding per-method complexity: fewer paths, flatter peaks, and no single
    # class becoming the dump. NPath is the sharpest — it is super-linear in nesting.
    "backend_pmd_npath_max": (-1, "level"),
    "backend_pmd_cyclo_max": (-1, "level"),
    "backend_pmd_god_classes": (-1, "level"),
    "backend_wmcdist_class_gini": (-1, "level"),
    "backend_wmc_max": (-1, "level"),
    # AMOUNT is conserved: a complexity control redistributes work, it does not delete the
    # feature's inherent complexity. Predicting NO difference here is what makes the claim
    # falsifiable — a gate that lowered the TOTAL would be suspicious, not impressive.
    "backend_pmd_cognitive_total": (0, "level"),
    "backend_pmd_cyclo_total": (0, "level"),
    "backend_ck_wmc_total": (0, "level"),
    # Cost: the gate fires rarely, so no material price is predicted.
    "cost_usd": (0, "both"),
    # Downstream correctness: NOT predicted to improve. The control is about comprehensibility,
    # and claiming a regression benefit it has not shown would be exactly the overreach this
    # table exists to prevent.
    "true_regressions": (0, "both"),
    "strict_pass": (0, "both"),
}

# The ARCHITECTURE claim, for the cross-arm overview, oriented `additive - mutative`
# (e.g. tanstack - react). This is the paper's thesis, stated per metric.
ARCH_EXPECTATION = {
    "frontend_impact_mutation": (-1, "both"),     # additive changes rewrite less
    "frontend_impact_addition": (0, "both"),      # and ADD about as much: the work is the same
    "frontend_erosion": (-1, "both"),
    "frontend_wmc_max": (-1, "level"),
    "frontend_wmc_handler": (-1, "both"),         # the entry surface stops growing
    "frontend_hot_share": (-1, "level"),          # churn is not concentrated in a few files
    "frontend_existing_fns_modified": (-1, "both"),
    "true_regressions": (-1, "level"),
    # The counter-hypothesis, declared as a RISK rather than a win: adding files instead of
    # editing them creates the opportunity to copy. Predicting HIGHER duplication for the
    # additive arm is what stops a duplication finding being dismissed later as noise.
    "frontend_dup_density": (+1, "level"),
    "frontend_dup_cross_area_pairs": (+1, "level"),
    "frontend_source_loc": (+1, "level"),         # more, smaller units means more lines
    "cost_usd": (+1, "level"),                    # more units means more agent work
}

# ── Run B's contrasts (docs/PLAN.md §2.2), declared 2026-11-23 ─────────────────────────────────
# Run B crosses Run A's pairing (Angular/OfficeFloor beside TanStack/Spring), which forms four
# one-dimension contrasts: two `backend` (OfficeFloor vs Spring under one front end) and two
# `framework` (TanStack vs Angular over one back end). Until now both kinds were descriptive,
# so the run designed to test the hypothesis would have tested nothing. The directions are taken
# from the PLAN §1 hypothesis: the additive side keeps complexity spread where the mutative side
# concentrates it, while the AMOUNT is conserved (the predecessor's result). Revised 2026-11-23,
# still before any of Run B was read: the three sinew entries (tramp data, shortcut uptake,
# dependency surplus) were withdrawn with the data-flow measures, the mechanism being the
# placement-gravity study's question (DESIGN.md §8); signature churn was added.
#
# The names say INJECTION for the comparison they key; the claim they carry is additive against
# mutative.
#
# HONESTY NOTE: declared after Run A (202610271) was analysed and BEFORE any of Run B was read.
# Run A forms none of these contrasts, but its levels hinted at some of them. The entries follow
# the hypothesis, not Run A, and where a Run A hint ran against the hypothesis the hypothesis'
# direction is declared anyway, so that a repeat in Run B shows up as a counter-signal.
#
# What is NOT declared, and why (NOT_JUDGED below): correctness, and whole-layer erosion.

# `backend` contrast, oriented `officefloor − spring` with the front end held.
BACKEND_INJECTION_EXPECTATION = {
    # UNIVERSAL, counted in the verdict.
    "backend_hot_share": (-1, "level"),           # churn not concentrated in a few files
    "backend_reedit_lines_rate": (-1, "level"),   # settled code is rewritten less
    "backend_impact_new_files": (+1, "level"),    # changes arrive as new units
    "backend_dup_density": (+1, "level"),         # the declared RISK of adding instead of editing
    "cost_usd": (+1, "level"),                    # more units means more agent work
    # CONDITIONAL, shown as diagnostics, not ranked across arms.
    "backend_sig_churn_share": (-1, "level"),     # rules arrive as new functions, not wider signatures
    # Placement: where the complexity sits (the predecessor's placement family).
    "backend_wmc_max": (-1, "level"),
    "backend_ccdist_file_gini": (-1, "level"),
    "backend_ccdist_file_top1": (-1, "level"),
    "backend_ccdist_file_hhi": (-1, "level"),
    "backend_wmcdist_class_hhi": (-1, "level"),
    "backend_cum_change_hhi": (-1, "level"),
    # Amount is conserved: the architecture moves complexity, it does not remove the work.
    "backend_total_cc": (0, "level"),
    "backend_pmd_cognitive_total": (0, "level"),
    "backend_ck_wmc_total": (0, "level"),
}

# `framework` contrast, oriented `tanstack − angular` with the back end held. TanStack is the
# additive front end and Angular the dependency-injected one (PLAN §2.1), so this is the
# architecture thesis on the screen: ARCH_EXPECTATION, derived from it so the two cannot drift,
# plus the front end's placement family, which ARCH_EXPECTATION predates.
FRAMEWORK_INJECTION_EXPECTATION = {
    **ARCH_EXPECTATION,
    "frontend_ccdist_file_top1": (-1, "level"),
    "frontend_ccdist_file_hhi": (-1, "level"),
    "frontend_cum_change_hhi": (-1, "level"),
}

# ── Run C's contrasts (docs/PLAN.md §2.2–2.3), declared 2026-12-11 ─────────────────────────────
# Run C is the control: Svelte over Javalin, a screen and a server with neither injection nor
# additive composition (every datum is passed, or becomes a shared static). PLAN §1 places it past
# the halfway (injected) stacks on the additive-against-mutative axis: "a stack with neither
# injection nor additive composition is expected to concentrate furthest". Each of the four stacks
# of runs A and B is therefore contrasted with it, `stack − svelte-javalin`, the stack being the
# more additive side on BOTH layers (halfway or additive against none). Because both layers differ,
# and in the same direction along the one axis, the declaration is the two single-layer
# declarations together: BACKEND_INJECTION_EXPECTATION for the server and
# FRAMEWORK_INJECTION_EXPECTATION for the screen, derived from them so they cannot drift. The pairing
# confound these two-layer contrasts cannot exclude is what Run B tested.
#
# The front-end caveat: Svelte is read by the Svelte compiler plus TypeScript (harness/tsparse.py),
# TSX and Angular by TypeScript alone. The Svelte reading counts the template toward a component
# function as TSX's JSX counts toward its component, so the layer is measured on the same model, but
# it is a different file format, as TSX against Angular's .ts already was.
#
# HONESTY NOTE: declared after runs A and B had run, and before any of Run C existed. The entries
# follow the PLAN §1 hypothesis, not the levels of A or B.
CONTROL_EXPECTATION = {
    **BACKEND_INJECTION_EXPECTATION,
    **FRAMEWORK_INJECTION_EXPECTATION,
}

# ── Never judged against a direction, whatever a declaration above says ──────────────────────
# Fields listed here are reported DESCRIPTIVELY wherever expectations are marked (analyze's
# between-condition table, every overview contrast), even where an older declaration carries
# them; the declarations are left as written, as the record of what was once claimed.
#
# Correctness: a regression or a failed spec is a mistake. A non-deterministic agent, like a
# person, makes mistakes, and while a structure can raise the RISK of one, which mistake is
# made is effectively random. A count of errors can show a trend toward riskier, as a level
# beside the others; it cannot confirm or refute a structural claim.
#
# Whole-layer erosion (SlopCodeBench's Eq. 3): location-blind by construction. It cannot tell a
# CC of nineteen in a god method from the same nineteen in an isolated function, so an additive
# arm that spreads its irreducible leaf algorithms over more units scores WORSE on it. The
# predecessor (Sagenschneider 2026, §5 "A location-blind measure does not point this way")
# showed it reading the wrong way and dropped it; placement metrics carry that claim.
NOT_JUDGED = {
    "strict_pass": "correctness: errors, descriptive only",
    "iso_pass": "correctness: errors, descriptive only",
    "regressions": "correctness: errors, descriptive only",
    "true_regressions": "correctness: errors, descriptive only",
    "frontend_erosion": "location-blind: reads placement the wrong way",
    "backend_erosion": "location-blind: reads placement the wrong way",
}


def judged(spec_map: dict) -> dict:
    """The declaration minus what is never judged (NOT_JUDGED)."""
    return {f: s for f, s in spec_map.items() if f not in NOT_JUDGED}


def _level_mean(rows: list[dict], field: str):
    """The field's mean over every row of a group — the END-STATE half of a claim."""
    vals = [_f(r.get(field)) for r in rows]
    vals = [v for v in vals if v is not None and not math.isnan(v)]
    return (sum(vals) / len(vals)) if vals else None


def _g(v) -> str:
    return "—" if v is None or (isinstance(v, float) and math.isnan(v)) else f"{v:.4g}"


def expectation_mark(spec, observed: int) -> str:
    """"" matches | "!" contradicts | "~" predicted a difference, found none."""
    if spec is None:
        return ""
    exp, _dim = spec
    if exp == 0 and observed != 0:
        return "!"
    if exp != 0 and observed == -exp:
        return "!"
    if exp != 0 and observed == 0:
        return "~"
    return ""


# Ratio metrics, as (label, numerator field, denominator field). A ratio must be POOLED over the
# run (sum of numerators / sum of denominators), never averaged over checkpoints: per-checkpoint
# ratios are dominated by the checkpoints with a tiny denominator — a checkpoint that touched 2
# lines of existing code and replaced 1 of them contributes 0.5, the same weight as a checkpoint
# that touched 300. On the first two arms that artifact INVERTED the comparison, so the slope rows
# below (OLS on the per-checkpoint ratio, which the plots show) are not the number to quote for a
# level — this block is.
POOLED_RATIOS = [
    (f"{lyr}_reedit_lines_rate", f"{lyr}_reedit_lines_settled", f"{lyr}_reedit_lines_touched")
    for lyr in metrics.LAYERS
] + [
    (f"{lyr}_reedit_rate", f"{lyr}_reedit_prior_lines", f"{lyr}_reedit_body_lines")
    for lyr in metrics.LAYERS
]


def _num(x) -> float:
    """`_f` yields NaN for a blank/absent field, and NaN poisons a sum (and is truthy, so
    `_f(x) or 0` does NOT guard it). Treat it as 0 for accumulation."""
    v = _f(x)
    return 0.0 if math.isnan(v) else v


def pooled_ratio(rows: list[dict], num_field: str, den_field: str):
    """Sum/sum over the given rows. None when no row carried the denominator — a missing
    denominator must read BLANK, never as a zero that drags the pooled value down."""
    num = den = 0.0
    seen = False
    for r in rows:
        d = _f(r.get(den_field))
        if math.isnan(d):
            continue
        seen = True
        den += d
        num += _num(r.get(num_field))
    if not seen or den == 0:
        return None
    return num / den


def _vocabulary(exts: tuple, declared=None):
    """(classifier, categories) for a layer.

    `unit_vocabulary` from stack.yaml wins — either a built-in NAME or an inline definition, so a
    stack bringing an idiom the harness has never seen does not need a Python contribution
    (harness.class_shape.compile_vocabulary). Once two stacks share a LANGUAGE the extension stops
    being able to tell their idioms apart: Angular and React are both `.ts`.

    With nothing declared, fall back to the extension, which still separates server-rendered
    markup from a JavaScript UI from Java.
    """
    fn, cats = class_shape.compile_vocabulary(declared)
    if fn is not None:
        return fn, cats
    if any(e in (".html", ".htm") for e in exts):
        return class_shape.BUILTIN_VOCABULARIES["template"]
    if any(e in (".ts", ".tsx", ".js", ".jsx") for e in exts):
        return class_shape.BUILTIN_VOCABULARIES["react"]
    return class_shape.BUILTIN_VOCABULARIES["java"]


def _classifier_for(exts: tuple, declared: str | None = None):
    return _vocabulary(exts, declared)[0]


def _categories_for(exts: tuple, declared: str | None = None) -> list[str]:
    return _vocabulary(exts, declared)[1]


def analysis_preflight(tools: dict, layers: dict) -> list[str]:
    """Report what will and will not be computed, and REFUSE on a misconfiguration.

    The prerequisite table lives in harness.doctor (one source of truth; see preflight there).
    The POLICY is this module's: a tool left UNSET is a deliberate choice and its columns are
    blank by design, but a tool CONFIGURED and not found is a mistake — and continuing produces
    an analysis whose blanks look like findings, which is exactly how 34 duplication columns once
    read as "this stack has no duplication".

    Returns the summary.md lines, so an archived summary states what it lacked.
    """
    # FAIL CLOSED on a blind parser, as run_experiment does before a run. analyze is where every
    # structural number is actually computed, and it once ran on a .venv still holding lizard
    # 1.24.1 (blind to @Entity/@Table classes) weeks after requirements.txt pinned 1.23.0,
    # because nothing here probed it. Both runs of 202610271 were analysed that way.
    try:
        parser_selftest.require({}, gated=False)
    except parser_selftest.ParserBlind as e:
        print(f"\nFATAL: {e}", flush=True)
        raise SystemExit(2)
    print(f"  parser ok   lizard {parser_selftest._lizard_version()} (Java: "
          f"{parser_selftest.tsparse.JAVA_PARSE}), "
          f"typescript {parser_selftest.tsparse.typescript_version()} (TS/TSX), "
          f"svelte {parser_selftest.tsparse.svelte_version()} (Svelte)", flush=True)

    findings = [f for f in doctor.check_environment({"tools": tools}) if f.group == "analysis"]
    for f in findings:
        if f.status == doctor.OK:
            print(f"  tool ok     {f.name:<17} -> {f.consequence}", flush=True)
        elif f.status == doctor.BROKEN:
            print(f"  tool BROKEN {f.name:<17} -> {f.detail}", flush=True)
        else:
            print(f"  tool ABSENT {f.name:<17} -> {f.consequence}  ({f.detail})", flush=True)

    # jscpd needs a per-layer language, declared by the stack. Without it the duplication
    # metrics are skipped for that layer even though jscpd itself is present.
    extra = []
    for lyr, o in (layers or {}).items():
        if not (o or {}).get("jscpd_format"):
            extra.append(f"| `jscpd_format[{lyr}]` | **absent** — not declared in stack.yaml | "
                         f"**BLANK: dup_* and verbosity for the {lyr} layer** |")
            print(f"  tool ABSENT jscpd_format[{lyr}]  -> BLANK: dup_* and verbosity for the "
                  f"{lyr} layer  (no jscpd_format in stack.yaml)", flush=True)

    if [f for f in findings if f.status == doctor.BROKEN]:
        print("\nFATAL: a configured analysis tool cannot be found. Continuing would produce an "
              "analysis whose blank columns are indistinguishable from real zeros. Fix the paths "
              "in config.yaml (they are resolved against the harness root), or unset them to "
              "accept the blanks deliberately.", flush=True)
        raise SystemExit(2)

    lines = doctor.markdown(findings)
    if extra and lines:
        lines = lines[:-1] + extra + [""]
    return lines


def branch_audits(repo: str, run_id: str, app_cfg: dict, verbose: bool = True) -> list[str]:
    """Run the two BRANCH-level audits (base -> chain tip, one diff per chain) and return their
    summary.md sections.

    These answer what the per-checkpoint series cannot. `class_shape` asks what KIND of unit the
    run created to hold each new rule — for the front end, whether the architecture was actually
    used as designed (route / slot-contribution / query-module) or quietly bypassed (one more
    component). `cumulative_impact` collapses intermediate churn and measures only the SURVIVING
    change over every changed file, including the files `source_globs` deliberately does not
    reach (wiring YAML, SQL, config), so work pushed outside the measured scope still shows up.

    Keyed `<condition>/<layer>` so each vocabulary renders as its own column set.
    """
    globs = app_cfg.get("source_globs") or {}
    layers = app_cfg.get("layers") or {}
    shape: dict[str, list[dict]] = defaultdict(list)
    cumul: dict[str, list[dict]] = defaultdict(list)
    branches = sorted(_evolve_branches(repo, run_id))
    if verbose:
        print(f"branch audits: class-shape + cumulative-impact over {len(branches)} chain(s)",
              flush=True)
    for branch, condition, chain in branches:
        caps = _read_captures(repo, branch)
        if not caps:
            continue
        base = caps[min(caps)].get("prev_sha")   # the chain base, as recompute_rows derives it
        if not base:
            continue
        for lyr in metrics.LAYERS:
            opts = layers.get(lyr) or {}
            root = opts.get("root")
            if not root:
                continue
            key = f"{condition}/{lyr}"
            exts = tuple("." + str(e).lstrip(".") for e in (opts.get("ext") or []))
            # Dispatch on the layer's DECLARED extensions, not its name: "frontend" is .tsx in the
            # React arms and .html in the server-rendered one, and they need different
            # vocabularies. A stack says what its layers are made of (stack.yaml); this follows it.
            classify = _classifier_for(exts, opts.get("unit_vocabulary"))
            try:
                counts = class_shape.audit_branch(repo, base, branch, root, exts, classify)
                shape[key].append({"chain": chain, "total": sum(counts.values()), **dict(counts)})
            except Exception as e:                      # never let an audit abort the analysis
                print(f"    [warn] class-shape {key} chain{chain}: {e}", flush=True)
        # ONCE per chain, over the union of both layers' globs. This audit is deliberately
        # UNSCOPED — its question is what the scoped metrics cannot see — so running it per
        # layer produced two identical columns differing only in the in-scope row.
        try:
            all_globs = [g for lyr in metrics.LAYERS for g in (globs.get(lyr) or [])]
            r = cumulative_impact.audit_branch(repo, base, branch, all_globs)
            r.update(arm=condition, strategy=condition, chain=chain, branch=branch)
            cumul[condition].append(r)
        except Exception as e:
            print(f"    [warn] cumulative-impact {condition} chain{chain}: {e}", flush=True)
        if verbose:
            print(f"  {condition}/chain{chain}: audited", flush=True)

    out: list[str] = []
    for lyr, title in (
        ("frontend", "## Unit shape, front end (what kind of unit holds a new rule)"),
        ("backend", "## Class shape, backend (what kind of class holds a new rule)"),
    ):
        sub = {k: v for k, v in shape.items() if k.endswith("/" + lyr)}
        if sub:
            lopts = layers.get(lyr) or {}
            exts = tuple("." + str(e).lstrip(".") for e in (lopts.get("ext") or []))
            out += class_shape.markdown_section(
                sub, _categories_for(exts, lopts.get("unit_vocabulary")), title)
    if cumul:
        out += cumulative_impact.markdown_section(dict(cumul))
    return out


def write_summary(rows: list[dict], run_id: str, gammas: list[float], out_dir: str,
                  extra_sections: list[str] | None = None) -> str:
    by_cond: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_cond[group_key(r)].append(r)

    L = [f"# ui-long-degradation-test — run `{run_id}`", "",
         f"- conditions: {', '.join(sorted(by_cond))}",
         f"- chains: {sorted({int(r['chain']) for r in rows})}",
         f"- checkpoints: {sorted({int(r['checkpoint']) for r in rows})}",
         f"- rows: {len(rows)}  (gate-invalid: {sum(1 for r in rows if _b(r.get('gate_invalid')))}; "
         f"own spec only: {sum(1 for r in rows if _checkpoint_only(r))}; "
         f"untested: {sum(1 for r in rows if _ungated(r))})",
         "", "> Correctness headline + per-layer structural erosion/impact (front-end TS at "
         "file-scope, backend Java at class-scope) — separate series, never compared across "
         "layers (DESIGN.md §8).", ""]

    for cond in sorted(by_cond):
        cr = by_cond[cond]
        graded = scored(cr)
        L += [f"## condition `{cond}`", "",
              f"- checkpoints graded: {len(graded)} / {len(cr)}",
              f"- strict-pass: {sum(1 for r in graded if _b(r.get('strict_pass')))}/{len(graded)}",
              f"- Zero-Regression Rate: {zero_regression_rate(cr):.3f}",
              "- EvoScore: " + ", ".join(f"γ={g}: {evoscore(cr, g):.3f}" for g in gammas)]
        rs = regression_summary(cr)
        own_ok, own_n = own_spec_pass(cr)
        if own_n:
            L += [f"- own spec passing: {own_ok}/{own_n} checkpoints (the change each asked for); "
                  f"regression figures below come from the {len(scored(cr))} full-suite gates"]
        L += [f"- regressions: total={rs['total']} true={rs['true']} intended={rs['intended']} "
              f"(mutative checkpoints={rs['mutative_cps']}, invalid gates={rs['invalid_gates']})",
              f"- broken app: {rs['app_broken']} checkpoint(s) whose code gave no working app (no "
              f"build, never ready, or died on both attempts) — not scored as regressions",
              f"- regression reasons: anchor_drift={rs['anchor_drift']} "
              f"behaviour_loss={rs['behaviour_loss']} seed_path={rs['seed_path']} "
              f"infrastructure={rs['infrastructure']}",
              f"- unsatisfied replacements: {rs['unsatisfied_replacement']} (updated prior "
              f"specs a mutative checkpoint shipped and never satisfied — invisible to "
              f"`regressions`, which needs a test to have passed first)"]
        L += no_change_lines(cr)
        L += ["", "degradation slopes (OLS on checkpoint index; chain-bootstrap 95% CI):"]
        for field, _label in PLOT_FIELDS:
            L.append(f"  - {field}: {_fmt_ci(bootstrap_slope(series_by_chain(cr, field)))}")
        L += ["", "pooled ratios (sum numerator / sum denominator over the run — quote THESE "
              "for a level, not the per-checkpoint slopes above):"]
        chains = sorted({int(r["chain"]) for r in cr})
        for field, num_f, den_f in POOLED_RATIOS:
            overall = pooled_ratio(cr, num_f, den_f)
            if overall is None:
                L.append(f"  - {field}: — (no data)")
                continue
            per = []
            for ch in chains:
                v = pooled_ratio([r for r in cr if int(r["chain"]) == ch], num_f, den_f)
                per.append("—" if v is None else f"{v:.4f}")
            tot_n = sum(_num(r.get(num_f)) for r in cr)
            tot_d = sum(_num(r.get(den_f)) for r in cr)
            L.append(f"  - {field}: {overall:.4f}  (per chain: {' / '.join(per)};"
                     f" {tot_n:.0f} of {tot_d:.0f} lines)")

        L += ["", "cost/effort:",
              f"  - total agent cost: ${sum(_num(r.get('cost_usd')) for r in cr):.4f}",
              f"  - total turns: {int(sum(_num(r.get('num_turns')) for r in cr))}", ""]

    conds = sorted(by_cond)
    if len(conds) >= 2:
        a, b = conds[0], conds[1]
        # Orient the comparison `gated - just-solve` when both are present, so the sign matches
        # GATE_EXPECTATION regardless of alphabetical order.
        if {"gated", "just-solve"} <= set(conds):
            a, b = "gated", "just-solve"
        L += [f"## between-condition: {a} − {b}  (paired chain-bootstrap + chain rank test)", "",
              "`exp` is the PRE-DECLARED expected direction (GATE_EXPECTATION); `!` marks a result",
              "that contradicts it and `~` one where a predicted difference did not appear. Both are",
              "collected below. A slope direction only counts when its CI excludes 0 — an unresolved",
              "difference is not a contradiction. A LEVEL direction rests on the chain-level rank",
              "test (harness.ranktest: each chain's final-phase value, exact Mann-Whitney, one-sided",
              "in the predicted direction, Holm-adjusted over the level-judged rows) when both",
              f"conditions have {ranktest.MIN_CHAINS}+ chains, and on the materiality-gated level gap",
              "otherwise (`by`). Correctness and whole-layer erosion carry no `exp` (NOT_JUDGED):",
              "errors are descriptive only, and erosion cannot see placement.", "",
              "| metric | slope diff | CI low | CI high | excl 0 | level diff | P(A>B) | p two-sided "
              "| p Holm | by | exp |",
              "|---|---:|---:|---:|:--:|---:|---:|---:|---:|:--:|:--:|"]
        counter = []
        fields_bc = [f for f, _ in PLOT_FIELDS] + [f for f in sorted(GATE_EXPECTATION)
                                                   if f not in {x for x, _ in PLOT_FIELDS}]
        ranked = {f: chain_rank(by_cond[a], by_cond[b], f) for f in fields_bc}
        level_judged = [f for f in fields_bc if f not in NOT_JUDGED and f in GATE_EXPECTATION
                        and GATE_EXPECTATION[f][1] != "slope"]
        holm_p = dict(zip(level_judged, ranktest.holm(
            [ranktest.test_p(ranked[f], GATE_EXPECTATION[f][0]) for f in level_judged])))
        for field in fields_bc:
            m, lo, hi = bootstrap_diff_slope(by_cond[a], by_cond[b], field)
            la, lb = _level_mean(by_cond[a], field), _level_mean(by_cond[b], field)
            ldiff = (la - lb) if (la is not None and lb is not None) else None
            if math.isnan(m) and ldiff is None:
                continue
            excl = "yes" if (not math.isnan(lo) and (lo > 0 or hi < 0)) else "no"
            spec = None if field in NOT_JUDGED else GATE_EXPECTATION.get(field)
            res = ranked[field]
            by = ""
            # The declared dimension decides WHICH observation is judged; judging a level claim
            # by its slope is a category error that manufactures false counter-signals.
            if spec is None:
                mark = ""
            else:
                dim = spec[1]
                # LEVEL observation: by the chain rank test when both conditions have enough
                # chains; otherwise materiality-gated, since a gap below LEVEL_MATERIAL_REL of the
                # larger magnitude, with no test behind it, is not a direction.
                lvl = ranktest.observed(res, spec[0], holm_p.get(field)) if dim != "slope" else None
                by = "rank" if lvl is not None else ("level" if dim != "slope" else "slope")
                if lvl is None:
                    lvl = 0
                    if ldiff and la is not None and lb is not None:
                        scale = max(abs(la), abs(lb))
                        if scale > 0 and abs(ldiff) / scale >= LEVEL_MATERIAL_REL:
                            lvl = 1 if ldiff > 0 else -1
                if dim == "slope":
                    obs = 0 if (excl != "yes" or m == 0) else (1 if m > 0 else -1)
                elif dim == "level":
                    obs = lvl
                else:
                    o1 = 0 if (excl != "yes" or m == 0) else (1 if m > 0 else -1)
                    obs = o1 if o1 == lvl else (o1 or lvl)
                mark = expectation_mark(spec, obs)
                if mark:
                    counter.append((field, spec, m, ldiff, mark))
            exp_cell = "" if spec is None else f"{'+' if spec[0] > 0 else ('-' if spec[0] < 0 else '0')}{mark}"
            pab = "—" if res["p_ab"] is None else f"{res['p_ab']:.2f}"
            L.append(f"| {field} | {_g(m)} | {_g(lo)} | {_g(hi)} | {excl} "
                     f"| {_g(ldiff)} | {pab} | {ranktest.fmt_p(res['p_two'])} "
                     f"| {ranktest.fmt_p(holm_p.get(field))} | {by} | {exp_cell} |")
        L.append("")
        if counter:
            L += ["### counter-signals (results against the declared expectation)", "",
                  "These are the rows the harness itself flags as not matching what was predicted.",
                  "They are listed here so the cost of a claim is reported with it rather than",
                  "left for a reader to find.", "",
                  "| metric | predicted | observed | slope diff | level diff |",
                  "|---|:--:|:--:|---:|---:|"]
            for field, spec, m, ldiff, mark in counter:
                pred = {1: "higher", -1: "lower", 0: "no difference"}[spec[0]]
                seen = "no difference" if mark == "~" else "the opposite"
                L.append(f"| {field} | {pred} ({spec[1]}) | {seen} | {_g(m)} | {_g(ldiff)} |")
            L.append("")

    L += (extra_sections or [])
    out = os.path.join(out_dir, "summary.md")
    with open(out, "w") as fh:
        fh.write("\n".join(L) + "\n")
    return out


def chain_rank(rows_a: list[dict], rows_b: list[dict], field: str) -> dict:
    """The chain-level rank test of group A against group B (harness.ranktest), ratio fields
    pooled per chain as POOLED_RATIOS says."""
    pooled = {f: (n, d) for f, n, d in POOLED_RATIOS}
    va = ranktest.chain_values(rows_a, field, pooled)
    vb = ranktest.chain_values(rows_b, field, pooled)
    return ranktest.mann_whitney(list(va.values()), list(vb.values()))


def rank_fields() -> list[str]:
    """Every field a declared expectation names, plus the plotted headline fields: the values the
    overview's chain rank test compares, written per chain by write_chain_values."""
    declared = set()
    for spec in (GATE_EXPECTATION, ARCH_EXPECTATION, BACKEND_INJECTION_EXPECTATION,
                 FRAMEWORK_INJECTION_EXPECTATION, CONTROL_EXPECTATION):
        declared |= set(spec)
    return sorted(declared | {f for f, _ in PLOT_FIELDS})


def write_chain_values(rows: list[dict], out_dir: str) -> str:
    """chain_values.csv: one row per (condition, chain), one column per rank field, each the
    chain's final-phase value (ratio fields pooled). This is the unit of the chain rank test
    (docs/PLAN.md §3.2), so a reader can re-run any cross-arm test from two runs' files."""
    pooled = {f: (n, d) for f, n, d in POOLED_RATIOS}
    fields = rank_fields()
    by_cond: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_cond[group_key(r)].append(r)
    path = os.path.join(out_dir, "chain_values.csv")
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["condition", "chain"] + fields)
        for cond in sorted(by_cond):
            vals = {f: ranktest.chain_values(by_cond[cond], f, pooled) for f in fields}
            chains = sorted({k for v in vals.values() for k in v}, key=lambda k: int(_f(k[1]) or 0))
            for key in chains:
                w.writerow([cond, key[1]] + ["" if key not in vals[f] else f"{vals[f][key]:.6g}"
                                             for f in fields])
    return path


def write_csv(rows: list[dict], out_dir: str) -> str:
    path = os.path.join(out_dir, "records.concat.csv")
    # base correctness fields first, then any structural-metric columns present (sorted).
    extra = sorted({k for r in rows for k in r} - set(CSV_FIELDS))
    fieldnames = CSV_FIELDS + extra
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--repo", required=True,
                    help="the STACK repo whose evolve/<run_id>/... branches to analyse "
                         "(~/officehq-<frontend>-<backend>); never configured, see run_experiment")
    ap.add_argument("--run-id", help="which run to analyze (default: latest on the branches)")
    ap.add_argument("--out", help="output dir (default: results/<run_id>/analysis under the harness)")
    ap.add_argument("--gammas", default="1,1.5,2")
    args = ap.parse_args()

    with open(args.config) as fh:
        cfg = yaml.safe_load(fh)
    if (cfg.get("app") or {}).get("repo"):
        raise SystemExit(
            f"config {args.config}: app.repo must NOT be set — pass the stack repo with --repo.")
    repo, origin = stack_repo(args.repo)
    print("stack:", stack_label(repo, origin, (cfg.get("app") or {}).get("base_ref", "")),
          flush=True)
    # The layer source roots come from the STACK (stack.yaml at base_ref), not this config, so one
    # harness reports honestly on stacks whose layers live elsewhere or are a different language.
    cfg["app"]["source_globs"], _prov = stack_layers(
        repo, cfg["app"]["base_ref"], (cfg["app"].get("source_globs") or None),
        expected=metrics.LAYERS)
    # The stack also declares each layer's deep-metric anchors (jscpd language, entry surface,
    # additive unit, wiring) — see harness.stack_layer_options.
    cfg["app"]["layers"] = stack_layer_options(repo, cfg["app"]["base_ref"])
    print("layers:", _prov, cfg["app"]["source_globs"], flush=True)

    run_id = args.run_id or _latest_run_id(repo)
    if not run_id:
        print("no evolve/<run_id>/... branches found in", repo, flush=True)
        return 1
    print(f"analyzing run {run_id} in {repo}", flush=True)

    # Expand ${VARS}/~ in the metrics tool paths (pmd/ck/java) so a config path like
    # ${HOME}/.../pmd resolves — otherwise the CK/PMD blocks silently produce blank columns.
    _hroot = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    # Tool paths in config.yaml are written relative to the HARNESS root ("tools/node_modules/...",
    # "pmd-rules/..."), but every tool is launched with cwd set to the checkpoint WORKTREE, where a
    # relative path does not resolve — jscpd/ast-grep then raise FileNotFoundError and their metrics
    # come back blank, which looks exactly like "this stack has no duplication". Absolutise them.
    def _tool(v):
        if not isinstance(v, str) or not v:
            return v
        v = os.path.expanduser(os.path.expandvars(v))
        # A BARE command name (java, jscpd, sg) must be left alone so PATH lookup still works:
        # absolutising it against the harness root produces <harness>/java, which does not exist,
        # and the tool then silently does not run. Only a value carrying a path separator is a
        # path to anchor.
        if os.sep not in v and (os.altsep is None or os.altsep not in v):
            return v
        return v if os.path.isabs(v) else os.path.join(_hroot, v)

    tools = {k: _tool(v) for k, v in (cfg.get("tools") or {}).items()}
    tool_lines = analysis_preflight(tools, cfg["app"].get("layers") or {})
    rows = recompute_rows(repo, run_id, cfg["app"], tools)
    if not rows:
        print("no capture found for run", run_id, flush=True)
        return 1

    harness_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out_dir = args.out or os.path.join(harness_root, "results", run_id, "analysis")
    os.makedirs(out_dir, exist_ok=True)
    gammas = [float(g) for g in args.gammas.split(",") if g.strip()]

    print(f"writing csv -> {out_dir}", flush=True)
    csv_path = write_csv(rows, out_dir)
    chain_csv = write_chain_values(rows, out_dir)
    audits = tool_lines + branch_audits(repo, run_id, cfg["app"])
    by_cond: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_cond[group_key(r)].append(r)
    # Conserved amount, negotiable placement: the predecessor's families, chain spread per
    # condition, and its intervention spread S when the run holds several conditions.
    audits += conservation.run_markdown(by_cond)
    print("writing summary (slopes + chain-bootstrap CIs) ...", flush=True)
    summary_path = write_summary(rows, run_id, gammas, out_dir, extra_sections=audits)
    if not HAVE_MPL:
        print("matplotlib missing: plots skipped", flush=True)
    written = write_plots(by_cond, out_dir)
    if written:
        with open(summary_path, "a") as fh:
            fh.write(f"\n## Plots ({len(written)})\n\n"
                     + "\n".join(f"- `{n}.png`" for n in written) + "\n")

    print(f"wrote {summary_path}", flush=True)
    print(f"wrote {csv_path}", flush=True)
    print(f"wrote {chain_csv}  (per-chain final-phase values: the chain rank test's unit)", flush=True)
    print("\n" + open(summary_path).read())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
