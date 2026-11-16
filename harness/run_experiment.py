"""Driver for the UI long-degradation experiment (the OfficeHQ change loop, made
deterministic). Structurally parallel to the REST arm's run_experiment.py, rewired to a
SINGLE evolving app and the build+serve+Playwright gate in correctness.py.

For a (condition, chain) it worktrees the ONE app repo at base_ref and walks the ordered
checkpoints, growing the app from empty. At each checkpoint k:
  0. mirror the worktree into a history-less sandbox; install ONLY this checkpoint's own
     spec there, neutralised of cpNN hints (blind view — the agent never sees prior specs).
  1. run a FRESH headless agent (harness.agent.run_agent) with the plain-English request;
     it authors the full-stack change and may run bin/e2e; optionally Landlock-confined.
  2. mirror the sandbox back (excluding e2e/specs); commit the pure agent delta (COMMIT 1).
  3. write raw capture; normalise pins; reset commit (COMMIT 2). Two-commit boundary.
  4. QUEUE a test of the agent commit in the run's test queue (harness.gate_queue), which runs
     beside the loop, never in it (the agent never sees a result): its OWN spec at every
     checkpoint, and at every gate.every-th and the last the FULL cp01..cpK suite instead
     (mutative priors win by basename). Each restores pinned files and builds, serves and runs
     Playwright in runs/<run_id>/testing; the chain's results are committed to the branch
     (evolve-results/tests/) when its last test is done.

The condition defaults to config `active_condition` (`just-solve`, the experiment's); pass
--condition gated for the ImpactGate loop. Usage:
  python -m harness.run_experiment --config config.yaml --repo <stack> --chain 1
  python -m harness.run_experiment --config config.yaml --to 1        # cp01 only
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime

import yaml

from . import (agent, capture, correctness, doctor, expand_path, fixtures, gate_queue, impact_gate,
               landlock, metrics, parser_selftest, quality_gate, runlog, stack_label,
               stack_layer_options, stack_layers, stack_repo)

HARNESS_DIR = os.path.dirname(os.path.abspath(__file__))
HARNESS_ROOT = os.path.dirname(HARNESS_DIR)   # the ui-long-degradation-test repo root

CSV_FIELDS = [
    # `stack` first: a records CSV that cannot be attributed to an arm is unciteable, and
    # results/<run_id>/ is keyed by run id alone.
    "stack", "stack_origin",
    "run_id", "model", "branch", "condition", "chain", "checkpoint", "checkpoint_id", "phase",
    "checkpoint_type", "agent_ok", "cost_usd", "input_tokens", "output_tokens",
    "num_turns", "duration_ms", "duration_api_ms", "build_ok", "gated", "gate_invalid", "app_broken",
    "total_selected", "strict_pass", "iso_pass", "core_pass", "core_p", "core_t",
    "error_p", "error_t", "func_p", "func_t", "regr_p", "regr_t",
    "normalized_change", "regressions", "true_regressions", "intended_regressions",
    "unsatisfied_replacement",
    "seed_contract_failures",
    "anchor_drift", "behaviour_loss", "seed_path", "infrastructure",
    "probe_recall", "probe_cost_usd", "probe_input_tokens", "probe_cache_read_tokens",
    "pinned_touched", "acceptance_touched", "notes",
]

NEUTRAL_SPEC = "acceptance.spec.ts"   # the single agent-visible spec, name carries no cpNN hint
_CP_TOKEN = fixtures.CP_TOKEN   # a real sequence token is cp01..cp250 (2+ digits,
                                # word-boundaried); checkpoint_lint refuses the same tokens.

OAUTH_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"


def preflight(cfg: dict, condition: str, allow_degraded: bool = False) -> None:
    """Refuse to start unless everything the RUN needs is present.

    A run is hours of wall clock and real money, so every blocker is reported TOGETHER — one
    list to fix, not one failure per attempt. The checks themselves live in harness.doctor, the
    single prerequisite table that setup.sh, verify-stack.sh and analyze also consult: three
    hand-maintained lists had already drifted, and for a harness handed to strangers that drift
    is the bug (setup.sh says all-ok, then the run refuses).

    Policy here, in two tiers:

      * BLOCKING          the run cannot physically complete -> fatal, always.
      * bad + integrity   the run WOULD complete and produce numbers that measure the wrong
                          thing (doctor.Finding.corrupting) -> fatal too.
      * anything else     a warning: a missing metrics tool blanks a column that `analyze`
                          can fill in later from the commits, so nothing is lost.

    The integrity tier exists because the old policy warned and continued. A run is days of
    wall clock and, at 10 chains, four figures of agent spend; discovering afterwards that an
    unpinned bin/e2e let the agent weaken its own seed check, or that a mis-rooted
    handler_pattern measured the other layer the whole time, is not recoverable by re-running
    `analyze`. A line of scrollback at hour zero is not an adequate guard for that, so the run
    now refuses. `--allow-degraded` overrides it for a deliberate smoke test, and says so
    loudly in the log so the resulting records are never mistaken for experiment data.
    """
    findings = doctor.check_environment(cfg, condition)
    repo = (cfg.get("app") or {}).get("repo")
    if repo:
        findings += doctor.check_stack(
            repo, (cfg.get("app") or {}).get("base_ref") or "base-empty",
            (cfg.get("isolation") or {}).get("pin_files") or [])

    corrupting = [f for f in findings if f.corrupting and not f.fatal]
    for f in findings:
        if f.bad and not f.fatal and f not in corrupting:
            print(f"  [warn] {f.name}: {f.consequence}"
                  + (f" ({f.detail})" if f.detail else "")
                  + (f" -> {f.remedy}" if f.remedy else ""), flush=True)

    fatal = [f for f in findings if f.fatal]
    stop = fatal + ([] if allow_degraded else corrupting)
    if stop:
        print("\nFATAL: the run cannot start — fix all of these:", flush=True)
        for f in stop:
            tag = "" if f.fatal else "  [would CORRUPT the results]"
            print(f"  - {f.name}: {f.consequence}"
                  + (f" ({f.detail})" if f.detail else "") + tag, flush=True)
            if f.remedy:
                print(f"      {f.remedy}", flush=True)
        if corrupting and not fatal:
            print("\nThese do not stop the run from completing — they stop it from MEANING\n"
                  "anything. Fix them, or pass --allow-degraded for a throwaway smoke test.",
                  flush=True)
        raise SystemExit(2)
    if corrupting and allow_degraded:
        print("\n  !! --allow-degraded: starting with " + str(len(corrupting)) +
              " integrity problem(s) ACCEPTED. These records are NOT experiment data:",
              flush=True)
        for f in corrupting:
            print(f"       {f.name}: {f.consequence}", flush=True)
    print("  preflight: ok", flush=True)


def require_long_lived_token() -> None:
    """Abort unless a long-lived Claude token is in the environment.

    A run spawns a FRESH `claude -p` per checkpoint over many hours; an interactive login
    would expire mid-run. Require CLAUDE_CODE_OAUTH_TOKEN (from `claude setup-token`), which
    agent.run_agent passes through to each child. Exit 2 with instructions if missing/blank."""
    if (os.environ.get(OAUTH_TOKEN_ENV) or "").strip():
        return
    print(
        f"FATAL: {OAUTH_TOKEN_ENV} is not set.\n"
        f"A run launches a fresh agent per checkpoint over many hours and needs a long-lived\n"
        f"token, not an interactive login that would expire mid-run. Create one and export it:\n"
        f"    export {OAUTH_TOKEN_ENV}=$(claude setup-token)\n"
        f"then re-run. (Bypass for a local smoke test only with --allow-short-token.)",
        file=sys.stderr, flush=True)
    raise SystemExit(2)


def git(args: list[str], check: bool = True) -> str:
    p = subprocess.run(["git", *args], capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {p.stderr.strip()}")
    return p.stdout.strip()


def phase_for(idx: int, n: int) -> str:
    if idx <= n / 3:
        return "early"
    if idx <= 2 * n / 3:
        return "mid"
    return "late"


# --- copy/sync + worktree (generic; adapted from the REST arm) ----------------


def _branch_exists(repo: str, branch: str) -> bool:
    return subprocess.run(["git", "-C", repo, "rev-parse", "--verify", "--quiet", branch],
                          capture_output=True, text=True).returncode == 0


def make_worktree(app_cfg: dict, work_root: str, condition: str, chain: int,
                  run_id: str, resume: bool = False) -> tuple[str, str]:
    """git worktree add evolve/<run_id>/<condition>/chain<n> from app.repo @ base_ref.

    `resume` instead ATTACHES to an existing chain branch at its tip and destroys nothing, so a
    chain that died hours in can continue from its last committed checkpoint. Without it the
    branch is deleted and recreated at base_ref — which is why --from cannot resume: it would
    start from the empty base and skip the checkpoints whose features the later ones build on."""
    repo, base_ref = app_cfg["repo"], app_cfg["base_ref"]
    branch = f"evolve/{run_id}/{condition}/chain{chain}"
    if branch == base_ref or not branch.startswith("evolve/"):
        raise RuntimeError(f"refusing to write to non-evolve branch {branch!r}")
    wt = os.path.join(work_root, "runs", run_id, f"{condition}-chain{chain}")
    if resume:
        if not _branch_exists(repo, branch):
            raise RuntimeError(
                f"--resume: no branch {branch!r} in {repo} — nothing to resume. Drop --resume to "
                f"start this chain (that CREATES the branch at {base_ref!r}).")
        if os.path.isdir(wt):
            on = git(["-C", wt, "rev-parse", "--abbrev-ref", "HEAD"])
            if on != branch:
                raise RuntimeError(f"--resume: worktree {wt} is on {on!r}, not {branch!r}")
        else:
            os.makedirs(os.path.dirname(wt), exist_ok=True)
            git(["-C", repo, "worktree", "add", wt, branch])
        # Reset to the last COMPLETED checkpoint boundary (its 'cpNN reset' commit), not HEAD —
        # a crash between COMMIT 1 (cpNN agent) and COMMIT 2 (cpNN reset) leaves HEAD on an orphan
        # agent/refactor commit, and keeping it would make the redo's base that orphan. The chain's
        # own records (harness:, manifest:, results:, tests:) are kept: a finished chain resumes at
        # its tests: commit, untouched. Falls back to base_ref when the branch holds neither.
        # Discards the orphan + any staged/half-mirror.
        reset_to = _resume_point(wt) or app_cfg["base_ref"]
        git(["-C", wt, "reset", "--hard", reset_to])
        subprocess.run(["git", "-C", wt, "clean", "-fd"], capture_output=True, text=True)
        return wt, branch
    if os.path.isdir(wt):
        subprocess.run(["git", "-C", repo, "worktree", "remove", "--force", wt],
                       capture_output=True, text=True)
        shutil.rmtree(wt, ignore_errors=True)
    if _branch_exists(repo, branch):
        subprocess.run(["git", "-C", repo, "branch", "-D", branch], capture_output=True, text=True)
    os.makedirs(os.path.dirname(wt), exist_ok=True)
    git(["-C", repo, "worktree", "add", "-b", branch, wt, base_ref])
    return wt, branch


_RESET_COMMIT = re.compile(r"^cp(\d+) reset ")


def completed_checkpoints(wt: str) -> int:
    """Highest cpNN whose RESET commit is on the branch. The loop commits agent-then-reset per
    checkpoint (the two-commit boundary), so a reset commit means that checkpoint finished its
    gate and had its capture committed; anything after it is incomplete and gets redone."""
    done = [int(m.group(1)) for m in
            (_RESET_COMMIT.match(line) for line in git(["-C", wt, "log", "--format=%s"]).splitlines())
            if m]
    return max(done) if done else 0


# Commits the loop writes outside a checkpoint: harness files and the manifest when a chain starts,
# the raw capture when it ends (commit_chain_results), the test results after its last test
# (gate_queue.run_finalise_job). They are the chain's record, never an orphan to redo.
_RECORD_COMMIT = re.compile(r"^(harness|manifest|results|tests): ")


def _resume_point(wt: str) -> str | None:
    """SHA a resumed chain continues from: the newest 'cpNN reset' (a fully-completed checkpoint
    boundary) or record commit, or None if the branch has neither. Everything above it is an orphan
    'cpNN agent'/refactor commit a crash left between COMMIT 1 and COMMIT 2, and is discarded —
    otherwise the redo would rebuild the next checkpoint on top of its own already-implemented code
    and record a near-empty, corrupt delta. A finished chain's HEAD is its tests: (or results:)
    commit, so it resumes exactly where it is."""
    for line in git(["-C", wt, "log", "--format=%H %s"]).splitlines():
        sha, _, subj = line.partition(" ")
        if _RESET_COMMIT.match(subj) or _RECORD_COMMIT.match(subj):
            return sha
    return None


def baseline_from_capture(wt: str, k: int) -> correctness.Baseline:
    """Replay the captures committed up to cpK through correctness.Baseline, so a resumed chain
    scores against exactly the baseline the aborted run would have had: the last scored
    checkpoint, plus the `mutates` and changed copies of any unscored ones since."""
    cap_dir = os.path.join(wt, "evolve-results", "capture")
    base = correctness.Baseline()
    for i in range(1, k + 1):
        path = os.path.join(cap_dir, f"cp{i:02d}.json")
        if not os.path.isfile(path):
            continue
        with open(path) as fh:
            rec = json.load(fh)
        tests = rec.get("tests") or {}
        outcome = correctness.TestOutcome(
            build_ok=bool(tests.get("build_ok", True)), gate_invalid=bool(tests.get("gate_invalid")),
            app_broken=bool(tests.get("app_broken")))
        outcome.results = tests.get("results") or {}
        outcome.passing = {t for t, ok in outcome.results.items() if ok}
        base.score(outcome, rec.get("mutates") or [], rec.get("replaced_tests") or [])
    return base


def prior_state_from_capture(wt: str, k: int) -> tuple[set[str], set[str] | None]:
    """The baseline's (passing, selected) sets (see baseline_from_capture)."""
    base = baseline_from_capture(wt, k)
    return base.passing, base.selected


def prior_passing_from_capture(wt: str, k: int) -> set[str]:
    """Back-compat wrapper: the passing set alone."""
    return prior_state_from_capture(wt, k)[0]


def verify_resume_stack(wt: str, app_cfg: dict) -> None:
    """Refuse to resume a chain with a DIFFERENT stack than the one that started it.

    The manifest is written once, at chain creation, so a resumed chain keeps the stack identity
    it began with. Continuing it against another repo would splice two stacks into one branch and
    one capture — every per-checkpoint `stack` block would still read as the original. Compared on
    the repo path and on the `origin` remote, either of which is enough to catch the mistake."""
    prov_path = os.path.join(wt, "evolve-results", "provenance.json")
    if not os.path.isfile(prov_path):
        raise SystemExit(
            "FATAL: --resume but the chain branch has no evolve-results/provenance.json, so the\n"
            "stack, model and condition it was started with CANNOT be verified. Continuing would\n"
            "silently splice checkpoints from a different experiment onto this chain, and nothing\n"
            "downstream could separate them again. Start a fresh --run-id instead.")
    with open(prov_path) as fh:
        prov = json.load(fh)
    for key, now in (("app_repo", app_cfg["repo"]), ("app_origin", app_cfg.get("origin"))):
        was = prov.get(key)
        if was is None:          # manifest predates this field — nothing to compare
            continue
        if was != now:
            raise RuntimeError(
                f"--resume: this chain was started against {key}={was!r}, but --repo resolves to "
                f"{now!r}. Resuming would mix two stacks into one branch. Re-run with the original "
                f"stack, or start a new run_id for this one.")


def _stage_capture_file(src: str, dst: str, cap_bytes: int = 2_000_000) -> None:
    """Copy a capture artifact into the committed tree, capping a large .jsonl stream so a
    250-checkpoint x many-chain run of uncapped agent streams does not bloat the branch
    indefinitely. Whole leading lines are kept within the byte budget (each retained line stays
    valid JSON) and a final marker records the truncation; non-stream and small files copy
    verbatim, so cpNN.json (the scored capture) is never touched."""
    try:
        oversized = src.endswith(".jsonl") and os.path.getsize(src) > cap_bytes
    except OSError:
        oversized = False
    if not oversized:
        shutil.copy2(src, dst)
        return
    kept, used = [], 0
    with open(src, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            b = len(line.encode("utf-8", "replace"))
            if used + b > cap_bytes:
                break
            kept.append(line)
            used += b
    with open(dst, "w", encoding="utf-8") as out:
        out.writelines(kept)
        out.write('{"_truncated": true, "kept_lines": %d, "orig_bytes": %d}\n'
                  % (len(kept), os.path.getsize(src)))


def mirror_source(src: str, dst: str, extra_excludes: tuple = ()) -> None:
    """rsync -a --delete of source files only (no .git / build output / results), so the
    agent sandbox is a history-less exact copy and copy-back propagates deletions."""
    os.makedirs(dst, exist_ok=True)
    ex = ["--exclude=.git", "--exclude=/target/", "--exclude=/node_modules/",
          "--exclude=/src/main/frontend/node_modules/", "--exclude=/src/main/frontend/node/",
          "--exclude=/e2e/node_modules/", "--exclude=/.run/",
          "--exclude=/src/main/resources/static/", "--exclude=/evolve-results/",
          # stack.yaml is harness-only metric configuration, read from base_ref — never exposed to
          # the agent sandbox (and the exclude protects the worktree copy from --delete on copy-back).
          "--exclude=/stack.yaml",
          "--exclude=/results/",
          # git bookkeeping files: the sandbox is an ordinary project folder, with no sign of git
          # (excluded both ways, so copy-back's --delete keeps the worktree's own).
          "--exclude=.gitignore", "--exclude=.gitkeep", "--exclude=.gitattributes"] \
        + [f"--exclude={e}" for e in extra_excludes]
    subprocess.run(["rsync", "-a", "--delete", *ex, src.rstrip("/") + "/", dst.rstrip("/") + "/"],
                   check=True, capture_output=True, text=True)


# --- spec install (blind view + full gate suite; honours mutative overrides) --


def _own_spec(cp: dict) -> str:
    """The checkpoint's OWN spec (the only one the agent may see)."""
    return fixtures.own_spec(cp)


def _spec_entries(cp: dict, root: str = HARNESS_ROOT) -> list[str]:
    """Repo-root-relative spec paths a checkpoint installs (see fixtures.spec_entries)."""
    return fixtures.spec_entries(cp, root)


def _authored_specs(checkpoints: list[dict], k: int, root: str = HARNESS_ROOT) -> dict[str, str]:
    """{installed basename -> repo-root-relative source path} as of checkpoint k, walking
    in order so a later (mutative) entry for the same basename wins."""
    authored: dict[str, str] = {}
    for cp in checkpoints:
        if cp["n"] > k:
            break
        for entry in _spec_entries(cp, root):
            authored[os.path.basename(entry)] = entry
    return authored


def _specs_dest(wt: str, cfg: dict) -> str:
    return os.path.join(wt, cfg["acceptance"]["dest_subpath"])


def _clear_specs(dest: str) -> None:
    if os.path.isdir(dest):
        for fn in os.listdir(dest):
            if fn.endswith(".spec.ts"):
                os.remove(os.path.join(dest, fn))


def install_measurement_suite(wt: str, cfg: dict, checkpoints: list[dict], k: int,
                              root: str = HARNESS_ROOT) -> None:
    """Install the FULL authored cp01..cpK suite (mutative priors winning) into the
    worktree e2e/specs for the gate — the priors the agent never saw. `root` is the harness tree
    the specs come from: this checkout, or the gate queue's snapshot of the commit a job names."""
    dest = _specs_dest(wt, cfg)
    os.makedirs(dest, exist_ok=True)
    _clear_specs(dest)
    for entry in _authored_specs(checkpoints, k, root).values():
        src = os.path.join(root, entry)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(dest, os.path.basename(entry)))


def _neutralize_spec(text: str) -> str:
    """Strip any cpNN token so the agent's one visible spec carries no sequence hint; a
    leak guard raises if one survives (the specs are authored cpNN-free in content). It also
    refuses a spec that describes the harness's process — hidden replacement copies, mutates
    lists — which the agent cannot see and would go looking for."""
    if _CP_TOKEN.search(text):
        # our specs contain no cpNN in content; if one appears, fail loudly rather than leak.
        raise RuntimeError("spec content leaks a cpNN token; neutralise it before install")
    leaks = fixtures.process_leaks(text)
    if leaks:
        raise RuntimeError(f"spec content describes the hidden suite ({', '.join(leaks)}); "
                           "describe the behaviour only")
    return text


# --- harness-owned files (AGENTS.md, the agent service's shim, the shared screen helpers) ------
# One copy, maintained here and installed into every stack at every checkpoint, so all stacks get
# the same working rules and testing contract and a stack repo never carries its own (drifting)
# version, nor anything specific to the AI service.
# The agent may not change them: edits are flagged like pinned files and never copied back.

def harness_files(cfg: dict, root: str = HARNESS_ROOT) -> dict[str, str]:
    """{path in the app -> absolute source in the harness}: acceptance.harness_files plus the agent
    service's agent.instruction_files (how that service finds AGENTS.md)."""
    declared = {**((cfg.get("acceptance") or {}).get("harness_files") or {}),
                **((cfg.get("agent") or {}).get("instruction_files") or {})}
    return {dst: os.path.join(root, src) for dst, src in declared.items()}


def harness_files_provenance(cfg: dict) -> dict:
    """What was installed: per file its harness source and sha256 (for provenance.json)."""
    return {dst: {"source": os.path.relpath(src, HARNESS_ROOT), "sha256": capture._sha256(src)}
            for dst, src in harness_files(cfg).items()}


def install_harness_files(dst_root: str, cfg: dict, cp: dict | None = None,
                          root: str = HARNESS_ROOT) -> None:
    """Copy the harness-owned files into an app tree (from `root`, see install_measurement_suite)."""
    for dst, src in harness_files(cfg, root).items():
        out = os.path.join(dst_root, dst)
        os.makedirs(os.path.dirname(out) or dst_root, exist_ok=True)
        shutil.copyfile(src, out)


def harness_files_touched(tree: str, cfg: dict) -> list[str]:
    """Harness-owned files the agent changed in its sandbox (flagged with the pinned files)."""
    out = []
    for dst, src in harness_files(cfg).items():
        p = os.path.join(tree, dst)
        if not os.path.isfile(p) or open(p, "rb").read() != open(src, "rb").read():
            out.append(dst)
    return out


def copy_back_excludes(cfg: dict) -> tuple:
    """Paths never copied from the sandbox back to the worktree: the installed specs and the
    harness-owned files (so an agent edit to either cannot reach the gate or the branch)."""
    return (cfg["acceptance"]["dest_subpath"].rstrip("/") + "/",
            *(f"/{d}" for d in harness_files(cfg)))


def verify_resume_harness_files(wt: str, cfg: dict) -> None:
    """Refuse to resume under a different AGENTS.md / shim / screen helper than the chain started with:
    later checkpoints would be held to a different contract than earlier ones."""
    with open(os.path.join(wt, "evolve-results", "provenance.json")) as fh:
        was = json.load(fh).get("harness_files")
    if was is None:                       # manifest predates harness-owned files
        return
    now = harness_files_provenance(cfg)
    changed = sorted(d for d in set(was) | set(now)
                     if (was.get(d) or {}).get("sha256") != (now.get(d) or {}).get("sha256"))
    if changed:
        raise RuntimeError(
            f"--resume: the harness-owned file(s) {changed} differ from the versions this chain was "
            f"started with (provenance.json harness_files). Resuming would test later checkpoints "
            f"against a different contract. Restore them, or start a new run_id.")


def install_agent_view(sandbox: str, cfg: dict, cp: dict) -> None:
    """Sandbox e2e/specs holds EXACTLY the current checkpoint's own spec, neutralised to
    acceptance.spec.ts (no prior specs, no cpNN hint) — the blind view — plus the harness-owned
    files."""
    install_harness_files(sandbox, cfg, cp)
    dest = _specs_dest(sandbox, cfg)
    os.makedirs(dest, exist_ok=True)
    _clear_specs(dest)
    src = os.path.join(HARNESS_ROOT, _own_spec(cp))
    with open(os.path.join(dest, NEUTRAL_SPEC), "w") as fh:
        fh.write(_neutralize_spec(open(src).read()))


# --- pinned files -------------------------------------------------------------


def _restore_pins_to_base(wt: str, app_cfg: dict, cfg: dict) -> None:
    """Restore pinned scaffolding in the worktree to its base_ref version (agent edits to
    bin/* or DESIGN.md must not sway the gate or accumulate)."""
    for pf in cfg.get("isolation", {}).get("pin_files", []):
        r = subprocess.run(["git", "-C", wt, "checkout", app_cfg["base_ref"], "--", pf],
                           capture_output=True, text=True)
        if r.returncode != 0:  # agent-created (absent in base) -> drop it
            fp = os.path.join(wt, pf)
            if os.path.exists(fp):
                os.remove(fp)


def _pins_touched(wt: str, cfg: dict) -> list[str]:
    touched = []
    for pf in cfg.get("isolation", {}).get("pin_files", []):
        if git(["-C", wt, "status", "--porcelain", "--", pf], check=False):
            touched.append(pf)
    return touched


# --- prompt + agent turn ------------------------------------------------------

PROMPT_TEMPLATE = """You are implementing ONE change to this application.

FIRST read AGENTS.md — it states the working rules and how the app is tested, and sends you to
DESIGN.md for the app's stack and conventions. Follow both.

THE CHANGE REQUEST:
{request}

Your work is verified by an automated Playwright UI test already installed under e2e/specs/.
Read that spec: it declares the exact data-testid anchors, values, test data and any audit
records it expects — match them. Run `bin/e2e` to build the app, start it, and run the test as
you work; iterate until it passes. Change whatever the request needs across the app — its stored
data, its server and its front end. Do NOT edit bin/build, bin/start, bin/stop, bin/e2e,
AGENTS.md, CLAUDE.md, DESIGN.md, e2e/support/ or the test spec.
"""


REFACTOR_TEMPLATE = """The codebase has grown hard to change: a recent change concentrated a lot
of complexity in a few places. Refactor those places to be simpler and more cohesive so the NEXT
change lands cleanly, WITHOUT changing what the application does — all existing tests must still
pass. Do not add the new feature yet; only restructure.

The upcoming change this should make easier:
{request}

Where complexity concentrated (simplify/restructure these; do not just move code around or copy it):
{flagged}

Read AGENTS.md and DESIGN.md for the conventions. Do not edit bin/*, AGENTS.md, CLAUDE.md,
DESIGN.md, e2e/support/ or the test spec. You can run `bin/e2e` to confirm behaviour is preserved.
"""

REVIEW_TEMPLATE = """Your refactor introduced code-quality problems that must be fixed (they defeat
the point of refactoring). Fix each — consolidate duplication, remove the wasteful patterns —
without changing behaviour:

{findings}
"""


def _layer_src_dirs(cfg: dict) -> list[str]:
    """The source directory of each layer (the prefix of its source_globs), for jscpd/ast-grep
    and the git-diff scope of the quality gate."""
    dirs: list[str] = []
    for globs in (cfg["app"].get("source_globs") or {}).values():
        for g in globs:
            d = impact_gate._glob_prefix(g)[:-3].rstrip("/")   # strip trailing /**
            if d and d not in dirs:
                dirs.append(d)
    return dirs


def per_run_dirs(cfg: dict, run_id: str) -> None:
    """Everything a run WRITES lives under ONE directory named after the run, one subdirectory
    per purpose, so two runs on one machine can never overwrite each other and anything left
    behind says which run left it and what it was for:

        work_root/runs/<run_id>/<condition>-chainN            the chain worktree (the app's git checkout)
        work_root/runs/<run_id>/<condition>-chainN-capture    its staged capture, before it is committed
        work_root/runs/<run_id>/sandbox/<stack>               the agent's working directory (cwd), named
                                                         after the stack repo it mirrors
        work_root/runs/<run_id>/tmp                           the run's temp directory, in place of /tmp
        work_root/runs/<run_id>/queued-tests                  the run's test queue, its results and
                                                         the suite snapshots (harness.gate_queue)
        work_root/runs/<run_id>/testing                       the checkout each queued test runs in
        work_root/runs/<run_id>/run.log, test.log             what the run and its tests print
                                                         (harness.runlog)

    The queued tests run no agent and use the normal /tmp, never the run's tmp: Playwright caches
    the compiled specs under TMPDIR, and the run's tmp is on the agent's allowlist.

    The agent's Landlock allowlist holds ONLY the sandbox and tmp subtrees: work_root, the run
    directory and the worktree beside them are unlisted and verified denied before every turn
    (_confine_config's sentinels), so the agent cannot reach the checkout's .git history or the
    full spec suite the gate installs there.

    The temp directory is handed to every process of the run — the gate's build, app and
    Playwright, and the agent's turn and everything it spawns — as TMPDIR/TMP/TEMP (node,
    Playwright, Chromium, python) and as java.io.tmpdir through JAVA_TOOL_OPTIONS (the JVM
    ignores TMPDIR, and Spring Boot's Tomcat unpacks under java.io.tmpdir). It is the ONLY temp
    directory on the allowlist: /tmp is withheld and verified denied too, so nothing the agent
    writes to scratch is shared with another run or readable by a later one. Sets
    paths.run_dir, paths.sandbox and paths.tmp on cfg."""
    paths = cfg["paths"]
    root = paths.get("work_root")
    if not root or os.path.abspath(root) in ("/", os.path.expanduser("~"), "/tmp"):
        raise RuntimeError(f"paths.work_root must be a dedicated directory, not {root!r}")
    stack = os.path.basename(os.path.normpath(cfg["app"]["repo"]))
    paths["run_dir"] = os.path.join(root, "runs", run_id)
    paths["sandbox"] = os.path.join(paths["run_dir"], "sandbox", stack)
    paths["tmp"] = os.path.join(paths["run_dir"], "tmp")
    os.makedirs(paths["tmp"], exist_ok=True)
    for var in ("TMPDIR", "TMP", "TEMP"):
        os.environ[var] = paths["tmp"]
    tempfile.tempdir = paths["tmp"]            # tempfile caches its first choice; make it this one
    jto = f"-Djava.io.tmpdir={paths['tmp']}"
    if jto not in os.environ.get("JAVA_TOOL_OPTIONS", ""):
        os.environ["JAVA_TOOL_OPTIONS"] = (os.environ.get("JAVA_TOOL_OPTIONS", "") + " " + jto).strip()


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("", port))
            return True
        except OSError:
            return False


def claim_port(cfg: dict, run_id: str) -> int:
    """The run's app port, held by a lock file work_root/ports/<port>.lock whose content is the
    run id. A run that finds a lock file naming it (a resume, a later chain) uses that port; a
    new run walks up from app.port (3000) to the first port with no lock file that is also free
    to bind right now, and claims it by creating the lock atomically (O_EXCL), so two runs
    starting at once cannot both take it. One file per port and nothing else to keep in step.
    To start the numbering again, delete work_root/ports/*.lock (a run that is still going keeps
    its port only as long as its lock file exists, so do that between runs)."""
    ports_dir = os.path.join(cfg["paths"]["work_root"], "ports")
    os.makedirs(ports_dir, exist_ok=True)
    for name in sorted(os.listdir(ports_dir)):
        if name.endswith(".lock"):
            with open(os.path.join(ports_dir, name)) as fh:
                if fh.read().strip() == run_id:
                    return int(name[:-len(".lock")])
    base = int(cfg["app"].get("port") or 3000)
    for port in range(base, base + 500):
        lock = os.path.join(ports_dir, f"{port}.lock")
        if os.path.exists(lock) or not _port_free(port):
            continue
        try:
            fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            continue
        with os.fdopen(fd, "w") as fh:
            fh.write(run_id + "\n")
        return port
    raise RuntimeError(f"no free port in {base}..{base + 499}: every one has a lock file in "
                       f"{ports_dir} or is in use. Delete stale *.lock files there.")


def _confine_config(cfg: dict, sandbox: str) -> dict | None:
    """Landlock confine dict for the agent turn, or None to run unconfined.

    FAILS CLOSED: if confinement is enabled but Landlock is unavailable, this RAISES rather than
    running unconfined — the sandbox mirror hides prior specs INSIDE the sandbox but does NOT stop
    an unconfined agent reading the withheld acceptance specs / checkpoints.yaml / other chains'
    history by absolute path, so an unconfined run silently breaks blindness. The only way to run
    unconfined is the explicit HARNESS_NO_CONFINE escape, which now warns loudly."""
    if os.environ.get("HARNESS_NO_CONFINE"):
        print("    [warn] HARNESS_NO_CONFINE set — agent turn runs UNCONFINED. Blindness then "
              "relies on the sandbox mirror ONLY; absolute-path reads of withheld specs/history "
              "are NOT blocked. Unset it for a real run.", flush=True)
        return None  # explicit debug escape
    iso = (cfg.get("isolation") or {}).get("agent_confinement") or {}
    if not iso.get("enabled"):
        return None
    if landlock.abi_version() < 1:
        raise RuntimeError(
            "isolation.agent_confinement.enabled, but Landlock is unavailable (abi<1): refusing "
            "to run UNCONFINED — the sandbox mirror does not block an agent reading withheld "
            "acceptance specs/checkpoints.yaml/other-chain history by absolute path, so an "
            "unconfined turn would silently break the blind-agent guarantee. Run on a "
            "Landlock-capable kernel (Linux 5.13+), or set HARNESS_NO_CONFINE to explicitly "
            "accept an unconfined run.")
    # toolchain the agent needs to build+serve+test: JRE/node/opt under /usr,/opt (in the
    # default allowlist); add caches + maven/npm/playwright dirs writable.
    home = os.path.expanduser("~")
    rw = [os.path.join(home, d) for d in (".m2", ".cache", ".npm", ".config")] + [cfg["paths"]["tmp"]]
    ro = ["/usr", "/opt", "/etc"]
    # Sentinels the confined agent MUST NOT be able to read — verify_denied refuses to run the
    # turn if any is reachable (fail-closed blind guarantee, §15): the harness repo holds the
    # FUTURE specs + checkpoints.yaml (and the stream's design and reference model, which describe
    # every later rule), and work_root holds other checkpoints' worktrees (.git history of the
    # sequence). Neither is in the allowlist, so both should already be denied.
    sentinels = [os.path.join(HARNESS_ROOT, "acceptance", "specs"),
                 os.path.join(HARNESS_ROOT, "acceptance", "reference"),
                 os.path.join(HARNESS_ROOT, "docs", "STREAM.md"),
                 os.path.join(HARNESS_ROOT, "harness", "oracle"),
                 os.path.join(HARNESS_ROOT, "checkpoints.yaml"),
                 "/tmp"]      # the machine's shared scratch: the run has its own (per_run_dirs)
    for key in ("work_root", "run_dir"):   # the worktrees; this run's own directory beside the sandbox
        if (cfg.get("paths") or {}).get(key):
            sentinels.append(cfg["paths"][key])
    sents = [s for s in sentinels if os.path.exists(s)]
    if not sents:
        # verify_denied only runs when there is something to check; an empty set would skip the
        # fail-closed self-check silently. If NONE of the withheld sentinels resolve, HARNESS_ROOT
        # is wrong (or the specs moved) — refuse rather than confine against bad assumptions.
        raise RuntimeError(
            "confinement enabled but no blind-guarantee sentinels resolved "
            f"(checked: {sentinels}) — refusing to run; verify_denied would have nothing to check. "
            "Check HARNESS_ROOT / paths.work_root.")
    return {"enabled": True,
            "ro": ro + list(iso.get("extra_ro_binds", [])),
            "rw": rw + list(iso.get("extra_rw_binds", [])),
            "sentinels": sents}


def _free_agent_port(cfg: dict, when: str) -> None:
    """Kill whatever still listens on the run's agent port. An agent that starts the app by hand
    (bin/start, or bin/e2e cut short) can leave a JVM serving $PORT; the next agent's bin/e2e then
    tests that stale app and sees every spec fail, or spends its turn hunting for a free port.
    The calibration run showed both. Logged when something was there."""
    port = int(cfg["app"]["port"])
    try:
        r = subprocess.run(["fuser", "-k", f"{port}/tcp"], capture_output=True, text=True)
    except FileNotFoundError:
        return
    pids = r.stdout.strip()
    if pids:
        print(f"    port   : killed pid(s) {pids} still serving {port} {when}", flush=True)


def _run_agent_turn(cfg: dict, wt: str, sandbox: str, cp: dict, model: str, prompt: str,
                    cap_dir: str, stream_file: str) -> tuple[object, list[dict]]:
    """One agent turn in the fresh, history-less sandbox (rebuilt each attempt). Retries on
    a token-limit / transient failure, and a timeout once (limits.max_timeout_retries); a turn
    that times out again is returned, so its partial work is gated. Returns (AgentResult,
    attempt_log)."""
    limits = cfg.get("limits") or {}
    attempts = transient = timeouts = 0
    log: list[dict] = []
    while True:
        mirror_source(wt, sandbox)
        install_agent_view(sandbox, cfg, cp)
        _free_agent_port(cfg, "before the agent turn")
        ar = agent.run_agent(prompt, cwd=sandbox, model=model,
                             timeout=cfg.get("agent_timeout", 3600),
                             capture_path=os.path.join(cap_dir, stream_file),
                             confine=_confine_config(cfg, sandbox), tmp_dir=cfg["paths"]["tmp"])
        _free_agent_port(cfg, "after the agent turn")
        log.append({"ok": ar.ok, "limit_reached": ar.limit_reached, "retryable": ar.retryable,
                    "timed_out": ar.timed_out, "cost_usd": ar.cost_usd, "num_turns": ar.num_turns,
                    "duration_ms": ar.duration_ms, "duration_api_ms": ar.duration_api_ms,
                    "error": (ar.error or "")[:500]})
        if ar.timed_out:
            if timeouts >= limits.get("max_timeout_retries", 1):
                return ar, log
            timeouts += 1
            print(f"    [retry] timeout — retrying once", flush=True)
            continue
        if not (ar.limit_reached or ar.retryable):
            return ar, log
        # A usage limit, a rejected/expired token, an API error or a lost connection is never the
        # agent's outcome: keep polling the SAME checkpoint until it works again, for as long as
        # that takes (the run is monitored; a token that never comes back needs a person). Set
        # limits.max_attempts / max_transient_attempts only to make a run give up instead.
        attempts += 1
        if limits.get("max_attempts") and attempts > limits["max_attempts"]:
            raise RuntimeError("exceeded max retry attempts")
        if ar.retryable:
            transient += 1
            if limits.get("max_transient_attempts") and transient > limits["max_transient_attempts"]:
                raise RuntimeError("too many consecutive transient failures")
            wait = min(60 * (2 ** (transient - 1)), limits.get("retry_backoff_max", 900))
        else:
            transient = 0
            wait = limits.get("poll_seconds", 1800)
        print(f"    [retry {attempts}] {'limit' if ar.limit_reached else 'transient'} — "
              f"waiting {wait}s ({datetime.now():%Y-%m-%d %H:%M}): {(ar.error or '')[:200]}",
              flush=True)
        time.sleep(wait)


# Hosts the gate's build needs (Maven Central, the npm registry). An unreachable one means the
# gate cannot say anything about the code, so the gate waits for it rather than being voided.
_GATE_HOSTS = (("repo.maven.apache.org", 443), ("registry.npmjs.org", 443))


def _online(hosts=_GATE_HOSTS, timeout: float = 10.0) -> bool:
    import socket
    for host, port in hosts:
        try:
            socket.create_connection((host, port), timeout=timeout).close()
        except OSError:
            return False
    return True


def _run_gate(wt: str, k: int, cfg: dict):
    """correctness.run_tests, re-run when it could not score the code (gate_invalid). While the
    build's registries are unreachable it polls until they are back, however long that takes;
    with the network up it retries limits.gate_infra_retries times with a backoff, then the
    checkpoint is recorded unscored (an infrastructure failure the code itself may cause, so it
    cannot be polled forever)."""
    limits = cfg.get("limits") or {}
    retries = polls = 0
    while True:
        outcome = correctness.run_tests(wt, k, cfg)
        if not outcome.gate_invalid:
            return outcome
        print(f"    [gate] could not score: {(outcome.error or '')[:200]}", flush=True)
        if not _online():
            polls += 1
            wait = limits.get("offline_poll_seconds", 300)
            print(f"    [gate] build registries unreachable — waiting {wait}s for the network "
                  f"(poll {polls}, {datetime.now():%Y-%m-%d %H:%M})", flush=True)
            while not _online():
                time.sleep(wait)
            continue
        if retries >= limits.get("gate_infra_retries", 3):
            return outcome
        retries += 1
        wait = min(60 * (5 ** (retries - 1)), 1800)
        print(f"    [gate] network is up — retry {retries} in {wait}s", flush=True)
        time.sleep(wait)


# --- gated condition: implement -> score(both layers) -> refactor -> re-score ---


def _impact_gated_turn(cfg: dict, wt: str, sandbox: str, cp: dict, model: str, template: str,
                       cap_dir: str, stream_file: str, base_for_cp: str,
                       checkpoints: list[dict]) -> tuple[object, list[dict], dict, str]:
    """The `gated` implement->score->refactor loop for one checkpoint (record-and-continue).

    Each iteration the agent implements the change (NEUTRAL prompt — Design B, no formula), the
    production result is mirrored + staged on wt, and impact-gate scores that staged delta PER
    LAYER (front-end TS + backend Java, §8). If NEITHER layer is over block_percentile the
    implementation is ACCEPTED (left staged on wt). Otherwise it is DISCARDED (wt reset to the
    clean base) and a refactor turn runs on that clean base, seeded with the flagged files +
    cost-driver classes from the blocked layers; the refactor's own added lines must pass the
    quality gate (jscpd clones + ast-grep smells, both layers), with up to max_review_turns review
    turns; the refactor is committed and the next implement builds on it. After max_refactors, the
    change is ACCEPTED regardless (advisory: the chain must reach the last checkpoint; the grades
    are measured, not enforced).

    Returns (ar, attempt_log, gate_hist, base_for_cp) with the accepted change mirrored + `git
    add -A` staged on wt, ready for the caller's COMMIT 1. base_for_cp is advanced to the last
    refactor commit (so the COMMIT-1 diff is just the final implement's delta)."""
    igc = cfg["impact_gate"]
    block_p = float(igc.get("block_percentile", 98))
    max_ref = int(igc.get("max_refactors", 2))
    max_review = int(igc.get("max_review_turns", 2))
    qcfg = igc.get("quality_gate") or {}
    quality_dirs = _layer_src_dirs(cfg)
    acc_excl = copy_back_excludes(cfg)
    refactor_tpl = igc.get("refactor_prompt") or REFACTOR_TEMPLATE
    review_tpl = igc.get("review_prompt") or REVIEW_TEMPLATE
    k = cp["n"]
    prompt = template.replace("{request}", cp["request"].strip())
    attempts: list[dict] = []
    refactors = 0

    def gate_hist(passed: bool) -> dict:
        return {"enabled": True, "enforcement": "advisory", "block_percentile": block_p,
                "max_refactors": max_ref, "refactors": refactors, "passed": passed,
                "attempts": attempts}

    for attempt in range(max_ref + 1):
        ar, attempt_log = _run_agent_turn(cfg, wt, sandbox, cp, model, prompt, cap_dir, stream_file)
        mirror_source(sandbox, wt, extra_excludes=acc_excl)
        git(["-C", wt, "add", "-A"])
        results = impact_gate.score_layers(wt, cfg)
        attempts.append(impact_gate.attempt_summary("implement", results, block_p))
        grades = {ly: impact_gate.grade_percentile(ig) for ly, ig in results.items()}
        blocked_ly = impact_gate.blocked_layers(results, block_p)
        print(f"    impact-gate: implement grades " + ", ".join(
            f"{ly} p{('n/a' if g is None else round(g,1))}" for ly, g in grades.items())
            + f"  (block p{block_p:g}) -> {'BLOCKED ' + str(blocked_ly) if blocked_ly else 'PASS'}"
            + (f"  [refactors: {refactors}]" if refactors else ""), flush=True)
        if not blocked_ly:
            return ar, attempt_log, gate_hist(passed=True), base_for_cp
        if attempt == max_ref:
            print(f"    impact-gate: still over p{block_p:g} after {refactors} refactor(s) "
                  f"(advisory — accepted, not enforced)", flush=True)
            return ar, attempt_log, gate_hist(passed=False), base_for_cp

        # DISCARD the blocked change, REFACTOR on the clean base.
        git(["-C", wt, "reset", "--hard", base_for_cp])
        subprocess.run(["git", "-C", wt, "clean", "-fd"], capture_output=True, text=True)
        refactors += 1
        mirror_source(wt, sandbox)
        install_agent_view(sandbox, cfg, cp)
        rprompt = impact_gate.refactor_prompt(refactor_tpl, cp, results, block_p)
        rstream = f"cp{k:02d}.refactor{refactors}.jsonl"
        print(f"    impact-gate: refactor {refactors}/{max_ref} — restructuring flagged "
              f"classes before re-attempting", flush=True)
        rar = agent.run_agent(rprompt, cwd=sandbox, model=model,
                              timeout=cfg.get("agent_timeout", 3600),
                              capture_path=os.path.join(cap_dir, rstream),
                              confine=_confine_config(cfg, sandbox), tmp_dir=cfg["paths"]["tmp"])
        mirror_source(sandbox, wt, extra_excludes=acc_excl)
        git(["-C", wt, "add", "-A"])
        # QUALITY GATE — the refactor's own added lines must be clean (both layers).
        quality = None
        if qcfg.get("enabled", True):
            for qt in range(max_review + 1):
                quality = quality_gate.review(wt, quality_dirs, cfg.get("tools") or {}, qcfg)
                if not quality.ran:
                    # preflight makes this unreachable for a gated run (doctor marks jscpd +
                    # ast-grep blocking there). If it happens anyway the tools went away
                    # mid-run, and continuing would quietly turn the intervention into a
                    # different one for the rest of the chain.
                    raise RuntimeError(
                        f"quality gate could not run ({quality.reason}) — the `gated` "
                        f"condition's refactor review is part of the intervention, so "
                        f"continuing would change what this chain is measuring. Fix the "
                        f"tooling and --resume.")
                if quality.passed:
                    if quality.ran:
                        print(f"    quality-gate: refactor {refactors} clean"
                              + (f" after {qt} review turn(s)" if qt else ""), flush=True)
                    else:
                        print(f"    quality-gate: tools did not run ({quality.reason}); "
                              f"not enforced", flush=True)
                    break
                if qt == max_review:
                    print(f"    quality-gate: refactor {refactors} still dirty after {qt} "
                          f"review turn(s) — accepting (advisory)", flush=True)
                    break
                print(f"    quality-gate: refactor {refactors} dirty "
                      f"({quality.clone_finding_lines} clone + {quality.smell_finding_lines} "
                      f"smell lines) -> review {qt + 1}/{max_review}", flush=True)
                qar = agent.run_agent(review_tpl.replace("{findings}", quality.review_text),
                                      cwd=sandbox, model=model,
                                      timeout=cfg.get("agent_timeout", 3600),
                                      capture_path=os.path.join(
                                          cap_dir, f"cp{k:02d}.refactor{refactors}.review{qt+1}.jsonl"),
                                      confine=_confine_config(cfg, sandbox), tmp_dir=cfg["paths"]["tmp"])
                mirror_source(sandbox, wt, extra_excludes=acc_excl)
                git(["-C", wt, "add", "-A"])
        subprocess.run(["git", "-C", wt, "commit", "--allow-empty",
                        "-m", f"cp{k:02d} refactor{refactors} {cp['id']}"],
                       capture_output=True, text=True)
        rsha = git(["-C", wt, "rev-parse", "HEAD"])
        results_ref = impact_gate.score_layers(wt, cfg)
        attempts.append(impact_gate.attempt_summary(
            "refactor", results_ref, block_p, sha=rsha, agent=rar,
            quality=quality_gate.summary(quality) if quality is not None else None))
        shutil.rmtree(sandbox, ignore_errors=True)   # next implement rebuilds fresh from wt
        base_for_cp = rsha
    return ar, attempt_log, gate_hist(passed=False), base_for_cp   # unreachable (loop returns)


# --- capture commits ----------------------------------------------------------


def commit_harness_files(wt: str, cfg: dict) -> None:
    """Start the chain from base + the harness-owned files, in their own commit, so no agent
    diff ever contains them and the branch shows exactly which AGENTS.md the app was built to."""
    install_harness_files(wt, cfg)
    paths = list(harness_files(cfg))
    if not paths:
        return
    subprocess.run(["git", "-C", wt, "add", "-f", "--", *paths], capture_output=True, text=True)
    subprocess.run(["git", "-C", wt, "commit", "-m", "harness: install AGENTS.md (working rules + testing "
                    "contract), the agent shim and the seed helper", "--", *paths], capture_output=True, text=True)


def commit_run_manifest(wt: str, branch: str, run_id: str, condition: str, chain: int,
                        provenance: dict, snapshot: dict | None) -> None:
    out = os.path.join(wt, "evolve-results")
    os.makedirs(out, exist_ok=True)
    capture.write_json(os.path.join(out, "provenance.json"), provenance)
    if snapshot:
        capture.snapshot_config(snapshot.get("config"), snapshot.get("checkpoints"),
                                snapshot.get("astgrep_rules"), out)
    subprocess.run(["git", "-C", wt, "add", "evolve-results"], capture_output=True, text=True)
    subprocess.run(["git", "-C", wt, "commit", "-m",
                    f"manifest: {condition}/chain{chain} - run {run_id}", "--", "evolve-results"],
                   capture_output=True, text=True)


def commit_chain_results(wt: str, branch: str, run_id: str, condition: str, chain: int,
                         cap_dir: str, headline: str) -> None:
    out = os.path.join(wt, "evolve-results")
    os.makedirs(out, exist_ok=True)
    capture.assemble_into(cap_dir, out)
    subprocess.run(["git", "-C", wt, "add", "evolve-results"], capture_output=True, text=True)
    subprocess.run(["git", "-C", wt, "commit", "--allow-empty", "-m",
                    f"results: {condition}/chain{chain} - run {run_id} (raw capture)\n\n{headline}",
                    "--", "evolve-results"], capture_output=True, text=True)


# --- the chain loop -----------------------------------------------------------


def run_chain(cfg: dict, condition: str, chain: int, run_id: str,
              checkpoints: list[dict], lo: int, hi: int, resume: bool = False) -> None:
    app_cfg = cfg["app"]
    model = cfg["model"]
    n = len(checkpoints)
    template = ((cfg.get("prompt_strategies") or {}).get(condition) or {}).get("template") \
        or PROMPT_TEMPLATE

    wt, branch = make_worktree(app_cfg, cfg["paths"]["work_root"], condition, chain, run_id,
                               resume=resume)
    # The chain base is base_ref either way; on a fresh chain that is also HEAD.
    base_commit = git(["-C", wt, "rev-parse", app_cfg["base_ref"] if resume else "HEAD"])
    stack = {"repo": app_cfg["repo"], "origin": app_cfg.get("origin"),
             "name": os.path.basename(app_cfg["repo"]), "base_ref": app_cfg["base_ref"],
             "base_commit": base_commit}
    label = stack_label(app_cfg["repo"], app_cfg.get("origin"), app_cfg["base_ref"])
    print(f"\n=== {condition}/chain{chain}  branch={branch}  worktree={wt} ===", flush=True)
    print(f"    stack  : {label}", flush=True)

    done = 0
    if resume:
        verify_resume_stack(wt, app_cfg)
        verify_resume_harness_files(wt, cfg)
        done = completed_checkpoints(wt)
        lo = max(lo, done + 1)
        print(f"    resume : cp01..cp{done:02d} already committed; continuing at cp{lo:02d}"
              if done else "    resume : no completed checkpoint on the branch; starting at cp01",
              flush=True)
        if lo > min(hi, len(checkpoints)):
            print(f"    resume : nothing left to run (cp{done:02d} is the last requested "
                  f"checkpoint) — leaving the branch untouched", flush=True)
            _queue_missing_gates(cfg, run_id, condition, chain, branch, wt, done, final=True)
            return

    prov = capture.provenance(cfg, run_id, model, HARNESS_DIR, extra={
        "condition": condition, "chain": chain, "branch": branch,
        "base_ref": app_cfg["base_ref"], "base_commit": base_commit, "app_repo": app_cfg["repo"],
        # The stack's own origin, so a chain branch can be tied to the remote it lives on.
        "app_origin": app_cfg.get("origin"), "stack": os.path.basename(app_cfg["repo"]),
        "resumed_at": lo if resume else None,
        # The instruction files (AGENTS.md, agent shim) and screen helpers this chain had, by hash.
        "harness_files": harness_files_provenance(cfg),
        # Blindness audit trail, committed with the run manifest: whether confinement was requested
        # and the Landlock ABI actually available on the host, so a run's blindness is provable
        # post-hoc rather than assumed.
        "confinement": {
            "requested": bool(((cfg.get("isolation") or {}).get("agent_confinement") or {})
                              .get("enabled")) and not os.environ.get("HARNESS_NO_CONFINE"),
            "landlock_abi": landlock.abi_version(),
            "no_confine_env": bool(os.environ.get("HARNESS_NO_CONFINE")),
        }})
    if not resume:
        commit_harness_files(wt, cfg)
        commit_run_manifest(wt, branch, run_id, condition, chain, prov, cfg.get("_snapshot"))

    cap_dir = wt + "-capture"
    if not resume:          # on resume KEEP the aborted run's staged capture artifacts
        shutil.rmtree(cap_dir, ignore_errors=True)
    os.makedirs(cap_dir, exist_ok=True)

    sandbox = cfg["paths"]["sandbox"]          # work_root/runs/<run_id>/sandbox/<stack>, see per_run_dirs
    shutil.rmtree(sandbox, ignore_errors=True)
    os.makedirs(os.path.dirname(sandbox), exist_ok=True)

    # A resumed chain may have finished checkpoints whose gate never reached the queue (a crash
    # between the reset commit and the enqueue): queue them now. Scoring happens in the queue.
    if resume:
        _queue_missing_gates(cfg, run_id, condition, chain, branch, wt, done, final=False)
    # Tests left waiting by a reboot or a killed processor start again.
    if gate_queue.ensure_processor(cfg["paths"]["run_dir"]):
        print(f"    tests  : started the processor for jobs already waiting — "
              f"{gate_queue.status_line(cfg['paths']['run_dir'])}", flush=True)
    every = gate_queue.gate_every(cfg)
    last = min(hi, len(checkpoints))
    captures: list[dict] = []
    full_queued = 0
    chain_started, spent_usd, model_seen = time.time(), 0.0, ""

    for cp in checkpoints:
        k = cp["n"]
        if k < lo or k > hi:
            continue
        phase = phase_for(k, n)
        cid = cp["id"]
        print(f"\n--- run {run_id} | {condition}/chain{chain} | cp{k:02d} of {hi:02d} [{phase}] {cid} | "
              f"elapsed {_hms(time.time() - chain_started)} | agent spend so far ${spent_usd:.2f} ---",
              flush=True)
        if cp.get("type") == "mutative":
            print(f"    type   : MUTATIVE (revises {cp.get('mutates', [])})", flush=True)
        print(f"    stack  : {label}", flush=True)
        print(f"    request: {cp['request'].strip().splitlines()[0]}", flush=True)

        base_for_cp = git(["-C", wt, "rev-parse", "HEAD"])
        stream_file = f"cp{k:02d}.agent.jsonl"
        prompt = template.replace("{request}", cp["request"].strip())

        gate_hist = None
        if condition == "gated" and cfg.get("impact_gate"):
            # implement -> score both layers -> refactor (quality-gated) -> re-score; leaves the
            # accepted change mirrored + staged on wt, base_for_cp advanced past any refactor.
            ar, attempt_log, gate_hist, base_for_cp = _impact_gated_turn(
                cfg, wt, sandbox, cp, model, template, cap_dir, stream_file, base_for_cp, checkpoints)
        else:
            ar, attempt_log = _run_agent_turn(cfg, wt, sandbox, cp, model, prompt, cap_dir, stream_file)
        spent_usd += float(ar.cost_usd or 0)
        print(f"    agent  : model={ar.model or '?'} ok={ar.ok} turns={ar.num_turns} "
              f"cost=${float(ar.cost_usd or 0):.2f} time={_hms((ar.duration_ms or 0) / 1000)}", flush=True)
        if ar.model and ar.model != model and ar.model != model_seen:
            print(f"    WARNING: the agent resolved to model {ar.model!r}, not the requested {model!r}; "
                  "cost and comparability depend on this", flush=True)
        model_seen = ar.model or model_seen
        if not (condition == "gated" and cfg.get("impact_gate")):
            # copy the agent's PRODUCTION result back (sandbox e2e/specs excluded: specs are the
            # harness's, not the agent's delta).
            mirror_source(sandbox, wt, extra_excludes=copy_back_excludes(cfg))
            git(["-C", wt, "add", "-A"])

        diff_file = f"cp{k:02d}.agent.diff"
        with open(os.path.join(cap_dir, diff_file), "w") as fh:
            fh.write(subprocess.run(["git", "-C", wt, "diff", "--cached", base_for_cp],
                                    capture_output=True, text=True).stdout)

        touched_pins = _pins_touched(wt, cfg) + harness_files_touched(sandbox, cfg)
        # COMMIT 1 — the pure agent delta (incl. any pinned edit, which is flagged).
        subprocess.run(["git", "-C", wt, "commit", "-m", f"cp{k:02d} agent {cid}"],
                       capture_output=True, text=True)
        agent_sha = git(["-C", wt, "rev-parse", "HEAD"])

        # No test in the loop: the run's test queue tests this agent commit beside it — its own
        # spec, or at every gate.every-th checkpoint and the last the full cp01..cpK suite
        # (harness.gate_queue). The agent never sees a result, so the next turn need not wait.
        kind = gate_queue.test_kind(k, every, last)
        outcome = correctness.TestOutcome(ungated=True, queued=True)
        build_log_file = None
        mutated = [int(m) for m in (cp.get("mutates") or [])]
        replaced = fixtures.replaced_tests(checkpoints, k, HARNESS_ROOT)
        row: dict = {}
        print("    tests  : " + ("the full cp01..cpK suite" if kind == "full"
                                 else "this checkpoint's own spec")
              + ", queued to run beside the loop", flush=True)
        if touched_pins:
            print(f"    flags  : pinned_touched={touched_pins}", flush=True)

        # Cold-reader COMPREHENSION PROBE (read-only), at probe.at_checkpoints (Act boundaries).
        # A fresh history-less mirror with the acceptance specs EXCLUDED, so the reader judges the
        # production code, never the tests. Advisory: any failure is recorded and the run continues.
        probe_record = None
        probe_cfg = cfg.get("probe") or {}
        at = probe_cfg.get("at_checkpoints")
        run_probe = (k in at) if at else ((k == 1) or (phase_for(k - 1, n) != phase))
        if probe_cfg.get("enabled") and run_probe:
            exp = probe_cfg.get("expected")
            expected = exp.get(k) if isinstance(exp, dict) else exp
            try:
                mirror_source(wt, sandbox,
                              extra_excludes=(cfg["acceptance"]["dest_subpath"].rstrip("/") + "/",))
                pr = agent.probe(probe_cfg["question"], cwd=sandbox, model=model,
                                 expected=expected,
                                 capture_path=os.path.join(cap_dir, f"cp{k:02d}.probe.jsonl"),
                                 confine=_confine_config(cfg, sandbox), tmp_dir=cfg["paths"]["tmp"],
                                 poll_seconds=(cfg.get("limits") or {}).get("poll_seconds", 1800))
                row.update({
                    "probe_recall": ("" if pr["probe_recall"] is None else round(pr["probe_recall"], 3)),
                    "probe_cost_usd": round(pr["probe_cost_usd"], 4),
                    "probe_input_tokens": pr["probe_input_tokens"],
                    "probe_cache_read_tokens": pr["probe_cache_read_tokens"],
                })
                probe_record = pr
                print(f"    probe  : recall={row['probe_recall']} "
                      f"cache_read_tok={pr['probe_cache_read_tokens']} cost=${pr['probe_cost_usd']:.4f}",
                      flush=True)
            except Exception as e:  # advisory — never let the probe abort the run
                print(f"    probe  : SKIPPED (error: {str(e)[:160]})", flush=True)

        # raw capture record + stage per-checkpoint capture into COMMIT 2.
        rec = capture.checkpoint_record(
            k, cid, phase,
            {"commit": agent_sha, "reset": "", "preagent": base_for_cp,
             "prev": base_for_cp, "base": base_commit},
            ar, outcome, probe_record, touched_pins, [], stream_file, diff_file,
            build_log_file=build_log_file, attempts=attempt_log,
            spec=cp["request"], prompt=prompt, ckpt_type=cp.get("type", "additive"),
            mutates=mutated, impact_gate=gate_hist, stack=stack, replaced=replaced)
        capture.write_json(os.path.join(cap_dir, f"cp{k:02d}.json"), rec)
        wt_cap = os.path.join(wt, "evolve-results", "capture")
        os.makedirs(wt_cap, exist_ok=True)
        for f in os.listdir(cap_dir):
            if f.startswith(f"cp{k:02d}."):
                _stage_capture_file(os.path.join(cap_dir, f), os.path.join(wt_cap, f))
        captures.append(rec)

        # normalise: clear the installed gate specs (gitignored anyway) + restore pins.
        _clear_specs(_specs_dest(wt, cfg))
        _restore_pins_to_base(wt, app_cfg, cfg)
        install_harness_files(wt, cfg)
        # COMMIT 2 — reset (normalisation + capture). Two-commit boundary.
        git(["-C", wt, "add", "-A"])
        subprocess.run(["git", "-C", wt, "commit", "--allow-empty", "-m", f"cp{k:02d} reset {cid}"],
                       capture_output=True, text=True)
        # Queued only once the checkpoint is committed, so a job never names a commit that a
        # resume would redo; a crash before this line is caught by _queue_missing_gates.
        job = gate_queue.enqueue_test(cfg, run_id, condition, chain, branch, k, cid, agent_sha, kind)
        gate_queue.ensure_processor(cfg["paths"]["run_dir"])
        full_queued += kind == "full"
        print(f"    queued : {os.path.basename(job)}", flush=True)

        shutil.rmtree(sandbox, ignore_errors=True)

    headline = (f"checkpoints={len(captures)} tests_queued={len(captures)} "
                f"(full suite at {full_queued}) "
                f"agent_spend=${spent_usd:.2f} model={model_seen or model} "
                f"elapsed={_hms(time.time() - chain_started)} (correctness lands with the test "
                f"results; derived numbers recomputed by analyze)")
    commit_chain_results(wt, branch, run_id, condition, chain, cap_dir, headline)
    shutil.rmtree(sandbox, ignore_errors=True)
    if captures:
        gate_queue.enqueue_finalise(cfg, run_id, condition, chain, branch, captures[-1]["checkpoint"])
        gate_queue.ensure_processor(cfg["paths"]["run_dir"])
    print(f"\n=== done: {headline} ===", flush=True)
    print(f"    tests  : {gate_queue.status_line(cfg['paths']['run_dir'])}", flush=True)


def _queue_missing_gates(cfg: dict, run_id: str, condition: str, chain: int, branch: str, wt: str,
                         done: int, final: bool) -> None:
    """Queue the test of every committed checkpoint up to cp`done` that has none yet, and with
    `final` the chain's finalise job, from the commits each capture record names
    (gate_queue.queue_missing)."""
    caps = {}
    cap_dir = os.path.join(wt, "evolve-results", "capture")
    for k in range(1, done + 1):
        path = os.path.join(cap_dir, f"cp{k:02d}.json")
        if os.path.isfile(path):
            with open(path) as fh:
                caps[k] = json.load(fh)
    queued = gate_queue.queue_missing(cfg, run_id, condition, chain, branch, caps, done, final)
    if queued:
        print(f"    tests  : queued {len(queued)} missing job(s): "
              + ", ".join(os.path.basename(j) for j in queued), flush=True)
        gate_queue.ensure_processor(cfg["paths"]["run_dir"])


def _agent_cli_version() -> str:
    try:
        out = subprocess.run(["claude", "--version"], capture_output=True, text=True, timeout=20)
        return (out.stdout or out.stderr).strip().splitlines()[0] if (out.stdout or out.stderr).strip() else "?"
    except Exception as e:  # noqa: BLE001 - a missing CLI is reported, not fatal here (doctor checks it)
        return f"? ({e.__class__.__name__})"


def _hms(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--repo", required=True,
                    help="the STACK repo to run against (~/officehq-<frontend>-<backend>). Never "
                         "configured: one harness drives many stacks, so the stack under test is "
                         "named per run, logged per checkpoint, and recorded in the commits.")
    ap.add_argument("--condition", help="intervention condition (default active_condition)")
    ap.add_argument("--chain", type=int,
                    help="run ONE chain by number; omitted runs chains 1..N from config `chains` "
                         "(sequentially — chains share the run's sandbox and its port)")
    ap.add_argument("--run-id")
    ap.add_argument("--model")
    ap.add_argument("--from", dest="lo", type=int, default=1, help="first checkpoint (1-based)")
    ap.add_argument("--to", dest="hi", type=int, default=10**9, help="last checkpoint (inclusive)")
    ap.add_argument("--resume", action="store_true",
                    help="continue each chain's branch from its last committed checkpoint instead "
                         "of recreating it at base_ref; a chain with no branch yet is started. "
                         "Needs the run's --run-id; --chain is optional")
    ap.add_argument("--allow-degraded", action="store_true",
                    help="start even when preflight finds a problem that would CORRUPT the "
                         "results (an unpinned file, a mis-rooted handler_pattern, committed "
                         "build output). For a throwaway smoke test only — the run says so in "
                         "its log and the records are not experiment data.")
    ap.add_argument("--allow-short-token", action="store_true",
                    help="skip the long-lived-token check (local smoke tests only)")
    args = ap.parse_args()

    with open(args.config) as fh:
        cfg = yaml.safe_load(fh)
    # YAML sections written as comment-only parse to None; normalise to dicts.
    for key in ("tools", "limits", "build", "impact_gate", "prompt_strategies",
                "conditions", "isolation"):
        cfg[key] = cfg.get(key) or {}
    if args.model:
        cfg["model"] = args.model
    condition = args.condition or cfg["active_condition"]
    if args.resume and not args.run_id:
        # A fresh run_id has no branches, so every chain would silently START from the base.
        ap.error("--resume needs the --run-id of the run to continue")
    run_id = args.run_id or datetime.now().strftime("%Y%m%d%H%M")

    cfg_dir = os.path.dirname(os.path.abspath(args.config))

    def resolve(p):
        if p is None:
            return p
        p = expand_path(p)
        return p if os.path.isabs(p) else os.path.join(cfg_dir, p)

    if cfg["app"].get("repo"):
        raise SystemExit(
            f"config {args.config}: app.repo must NOT be set — the stack repo is passed per run "
            f"with --repo. Delete app.repo (found {cfg['app']['repo']!r}).")
    cfg["app"]["repo"], cfg["app"]["origin"] = stack_repo(args.repo)
    # Everything the run writes goes under work_root/runs/<run_id>, and the run's temp dir replaces
    # /tmp for every process from here on (preflight's confined smoke included).
    cfg["paths"]["work_root"] = resolve(cfg["paths"].get("work_root"))
    per_run_dirs(cfg, run_id)
    # From here everything this process (and every child) prints also goes to runs/<run_id>/run.log;
    # the tests' progress is in test.log beside it (harness.gate_queue).
    runlog.tee_output(os.path.join(cfg["paths"]["run_dir"], runlog.RUN_LOG),
                      f"run {run_id}: {' '.join(sys.argv[1:])}")
    print(f"logs   : {os.path.join(cfg['paths']['run_dir'], runlog.RUN_LOG)} (this output); tests: "
          f"tail -f {os.path.join(cfg['paths']['run_dir'], runlog.TEST_LOG)}", flush=True)
    # The run's port is claimed by a lock file (claim_port), so two runs sharing a machine (two
    # stacks side by side, so neither is favoured by going first or by a different agent build)
    # never serve on one port. The agent's own bin/e2e serves on $PORT; hand it the run's port,
    # else two agents' self-tests fight over one port even when the gates do not.
    cfg["app"]["port"] = claim_port(cfg, run_id)
    os.environ["PORT"] = str(cfg["app"]["port"])
    # The layer source roots belong to the STACK, not this config (see stack_layers): they decide
    # what every per-layer metric and the ImpactGate's per-layer scoring even looks at.
    cfg["app"]["source_globs"], _layer_prov = stack_layers(
        cfg["app"]["repo"], cfg["app"]["base_ref"],
        (cfg["app"].get("source_globs") or None), expected=metrics.LAYERS)
    cfg["app"]["layers"] = stack_layer_options(cfg["app"]["repo"], cfg["app"]["base_ref"])
    print("layers:", _layer_prov, cfg["app"]["source_globs"], flush=True)

    # Everything the RUN needs, checked together before the first (expensive) agent turn.
    # --allow-short-token keeps its original meaning: skip only the token requirement.
    if args.allow_short_token:
        os.environ.setdefault(OAUTH_TOKEN_ENV, "skipped-by---allow-short-token")
    preflight(cfg, condition, allow_degraded=args.allow_degraded)

    # FAIL CLOSED on a blind Java parser, before the first (expensive) agent turn. lizard's
    # @Entity/@Table regression makes an annotated class yield ZERO functions — no error, the
    # file is simply not there — so every function-based metric reads "no complexity, no
    # change" for it and no change inside it could ever fail the gate. On the stack under test
    # that is 79 of 189 backend files (55% of backend lines), Invoice.java among them. The
    # probe is a change of exactly that shape, asserted end to end against BOTH parsers (this
    # harness's in-process lizard and the gate CLI's own), and its result is recorded in the
    # run's provenance so a blind run can never be mistaken for a clean one later.
    try:
        cfg.setdefault("impact_gate", {})["_parser_probe"] = parser_selftest.require(
            cfg, gated=(condition == "gated"))
    except parser_selftest.ParserBlind as e:
        print(f"\nFATAL: {e}", file=sys.stderr, flush=True)
        raise SystemExit(2)
    except impact_gate.ImpactGateError as e:
        print(f"\nFATAL: the impact-gate CLI could not be probed ({e}) — a gated run cannot "
              f"start without a demonstrated ability to see annotated classes.",
              file=sys.stderr, flush=True)
        raise SystemExit(2)
    # ast-grep rules live in the harness repo but the quality gate runs with cwd in the worktree,
    # so resolve to an absolute path here.
    ar_rules = (cfg.get("tools") or {}).get("astgrep_rules")
    if ar_rules and not os.path.isabs(ar_rules):
        cfg["tools"]["astgrep_rules"] = os.path.join(HARNESS_ROOT, ar_rules)
    # Same for a VENDORED tool binary (tools/node_modules/.bin/ast-grep): a value carrying a path
    # separator is a path into the harness repo, while a bare name (jscpd) is a PATH lookup.
    for tool in ("jscpd", "astgrep"):
        val = (cfg.get("tools") or {}).get(tool)
        if val and os.sep in val and not os.path.isabs(val):
            cfg["tools"][tool] = os.path.join(HARNESS_ROOT, val)
    # Tool paths in config.yaml are written relative to the HARNESS root ("tools/node_modules/...",
    # "pmd-rules/..."), but every tool is launched with cwd set to the checkpoint WORKTREE, where a
    # relative path does not resolve — jscpd/ast-grep then raise FileNotFoundError and their metrics
    # come back blank, which looks exactly like "this stack has no duplication". Absolutise them.
    # A BARE command name (java, jscpd, sg) is resolved via PATH at use time; anchoring it to the
    # harness root yields <harness>/java, which does not exist, and the tool then silently does
    # not run. Only anchor values that actually carry a path.
    def _resolve_tool(v):
        if not isinstance(v, str) or not v:
            return v
        return resolve(v) if (os.sep in v or (os.altsep and os.altsep in v)) else v

    cfg["tools"] = {k: _resolve_tool(v) for k, v in (cfg.get("tools") or {}).items()}
    cfg["checkpoints_file"] = resolve(cfg["checkpoints_file"])
    cfg["_snapshot"] = {"config": os.path.abspath(args.config),
                        "checkpoints": cfg["checkpoints_file"]}

    with open(cfg["checkpoints_file"]) as fh:
        checkpoints = yaml.safe_load(fh)["checkpoints"]
    for i, cp in enumerate(checkpoints, 1):
        cp["n"] = i

    # One chain if asked for by number, else every chain the config declares. They run
    # SEQUENTIALLY: the run's sandbox and app.port are single-valued within a run, so concurrent
    # chains would fight over the sandbox and the port (two RUNS may share a machine: each claims
    # its own port, and everything else a run writes is under work_root/runs/<run_id>).
    chains = [args.chain] if args.chain else list(range(1, max(1, int(cfg.get("chains") or 1)) + 1))
    print(f"run_id={run_id} model={cfg['model']} condition={condition} "
          f"port={cfg['app'].get('port')} run_dir={cfg['paths']['run_dir']} "
          f"(sandbox/{os.path.basename(cfg['paths']['sandbox'])}, tmp, <condition>-chainN) "
          f"chains={','.join(str(c) for c in chains)} "
          f"checkpoints={args.lo}..{min(args.hi, len(checkpoints))}"
          + (" (resume)" if args.resume else ""), flush=True)
    service = (cfg.get("agent") or {}).get("service", "claude-code")
    print(f"agent  : {service} via `claude` {_agent_cli_version()}; model requested: {cfg['model']} "
          f"({'--model' if args.model else 'config.yaml model'}); the model each turn resolves to is "
          "printed per checkpoint and recorded in cpNN.json", flush=True)

    failed: list[tuple[int, str]] = []
    for c in chains:
        # --resume continues every chain that has a branch and STARTS the ones that do not yet,
        # so one `--resume` after a crash or reboot picks a multi-chain run up where it stopped.
        resume = args.resume and _branch_exists(cfg["app"]["repo"],
                                                f"evolve/{run_id}/{condition}/chain{c}")
        if args.resume and not resume:
            print(f"\n    resume : chain{c} has no branch yet — starting it", flush=True)
        try:
            run_chain(cfg, condition, c, run_id, checkpoints, args.lo, args.hi, resume)
        except Exception as e:                                  # noqa: BLE001
            # One chain's hard failure must not cost the remaining chains — an overnight run of
            # several chains would otherwise be lost to the first error. The branch keeps every
            # checkpoint it committed, so `--resume` can finish this chain later.
            failed.append((c, f"{type(e).__name__}: {e}"))
            print(f"\n!!! chain{c} ABORTED — {type(e).__name__}: {e}\n"
                  f"    the other chains continue; finish this one later with:\n"
                  f"      .venv/bin/python -m harness.run_experiment --config {args.config} "
                  f"--repo {cfg['app']['repo']} --run-id {run_id} --chain {c} --resume", flush=True)
    if failed:
        print("\n=== chains that did not finish ===", flush=True)
        for c, err in failed:
            print(f"    chain{c}: {err}", flush=True)
        print(f"    resume them all (finished chains are skipped) with:\n"
              f"      .venv/bin/python -m harness.run_experiment --config {args.config} "
              f"--repo {cfg['app']['repo']} --run-id {run_id} --resume", flush=True)
        return 1
    if len(chains) > 1:
        print(f"\n=== all {len(chains)} chains finished (run_id={run_id}) — next:\n"
              f"    .venv/bin/python -m harness.analyze --config {args.config} "
              f"--repo {cfg['app']['repo']} --run-id {run_id}\n"
              f"    ./push.sh --repo {cfg['app']['repo']} {run_id}   # publish the chain branches\n"
              f"===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
