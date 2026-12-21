"""What the re-edited settled lines were: an edit inside a function, or a function rewritten/replaced?

Why: `<layer>_reedit_lines_rate` (harness.metrics.reedit_line_stats) counts the pre-existing
lines a checkpoint replaced or deleted that were written 2+ checkpoints earlier ("settled"), as a
share of the lines it touched in existing files. In Runs A/B it came out HIGHER for OfficeFloor,
the more additive backend, against the pre-registered direction. The count alone cannot say
whether those lines went in small edits to functions that stayed, or because whole functions were
rewritten, deleted or moved. This attributes every removed line to the function that held it in the
PREVIOUS checkpoint, and classifies what happened to that function:

    edited      the function is still there (same file, same signature or same name) and less
                than half of its own lines were removed
    rewritten   still there under the same name, but half or more of its own lines were replaced
    renamed     gone under its name, but a function new to this file has a body at least 60%
                similar (difflib) -- the same code under a new name or signature
    moved       gone from this file, but a function of that name exists in another layer file the
                checkpoint added or modified
    deleted     gone, nowhere above (whether new code took over its job is not decidable from
                text; `deleted_with_new` says whether the checkpoint added functions to the file)
    outside_*   the line was in no function, split by its text: `import` (imports, re-exports,
                package), `annotation` (a line starting with @, e.g. a method's @GetMapping, which
                sits above the function's span), `comment` (comment or blank lines between
                functions, e.g. Javadoc), `other` (fields, record/class/interface headers,
                type declarations, enum constants: whatever else)
    unparsed    the file could not be parsed

Java goes through javarecords.for_lizard first: lizard 1.23.0 drops every function of a record that
has a method returning the record's type, which would put those methods' lines under outside_other.

A function's "own" lines are its span minus the spans of functions nested in it, and a removed
line belongs to the innermost function holding it, so a lambda rewritten inside a method that
otherwise stayed is a rewrite of the lambda, not of the method.

The diffs, blame and checkpoint ages are the harness's own (metrics._prev_changed_ranges,
_blame_line_commits, _commit_checkpoints, _numstat_pairs, _matcher over stack.yaml's layers),
over the capture's commit_sha / prev_sha pair, so the per-checkpoint totals (removed, settled,
touched) are the harness's reedit_lines_* columns exactly. report.py checks that against
records.concat.csv.

Read-only on the stack repos. Usage:

    python tools/fn_rewrite/measure.py --out <dir> [--phase late|all] [--jobs N] \
        [--chains 1,2] <stack-repo>:<run_id> [...]

writes <dir>/checkpoints.csv (one row per stack, chain, checkpoint, layer: line totals and the
removed/settled lines by kind), <dir>/functions.csv (one row per pre-existing function that lost
lines: kind, span, removed and settled lines) and <dir>/outside_lines.csv (each settled line removed
outside any function, with its text, so the outside_* split can be audited).
"""
from __future__ import annotations

import argparse
import csv
import difflib
import os
import re
import subprocess
import sys
from collections import defaultdict
from multiprocessing import Pool

sys.dont_write_bytecode = True
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)
from harness import stack_layers  # noqa: E402
from harness import metrics as M  # noqa: E402
from harness import tsparse  # noqa: E402
from harness.analyze import _read_captures  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from javarecords import for_lizard  # noqa: E402

KINDS = ("edited", "rewritten", "renamed", "moved", "deleted",
         "outside_import", "outside_annotation", "outside_comment", "outside_other", "unparsed")
FN_KINDS = KINDS[:5]
IMPORT_LINE = re.compile(r"^\s*(import\b|export\s+(\*|\{[^}]*\}|type\s+\{[^}]*\})\s+from\b|package\b)")
ANNOTATION_LINE = re.compile(r"^\s*@\w")
COMMENT_LINE = re.compile(r"^\s*(//|/\*|\*|\*/)|^\s*$")


def outside_kind(text: str) -> str:
    if IMPORT_LINE.match(text):
        return "outside_import"
    if COMMENT_LINE.match(text):
        return "outside_comment"
    if ANNOTATION_LINE.match(text):
        return "outside_annotation"
    return "outside_other"
REWRITE_SHARE = 0.5     # own lines removed at or above this -> rewritten
RENAME_SIMILARITY = 0.6

CK_FIELDS = (["stack", "run_id", "condition", "chain", "checkpoint", "phase", "checkpoint_type", "layer",
              "removed", "settled", "touched"]
             + [f"removed_{k}" for k in KINDS] + [f"settled_{k}" for k in KINDS]
             + ["fns_" + k for k in FN_KINDS] + ["deleted_with_new"])
FN_FIELDS = ["stack", "run_id", "condition", "chain", "checkpoint", "checkpoint_type", "layer", "path",
             "function", "kind", "own_lines", "removed", "settled", "removed_share", "new_in_file"]
OUT_FIELDS = ["stack", "run_id", "condition", "chain", "checkpoint", "layer", "path", "line", "kind", "text"]


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout


class Blobs:
    """(commit, path) -> text and its parsed functions, cached by blob sha."""

    def __init__(self, repo: str):
        self.repo, self.text_memo, self.fn_memo = repo, {}, {}

    def sha(self, commit: str, path: str):
        out = subprocess.run(["git", "-C", self.repo, "rev-parse", f"{commit}:{path}"],
                             capture_output=True, text=True)
        return out.stdout.strip() if out.returncode == 0 else None

    def text(self, sha: str) -> str:
        if sha not in self.text_memo:
            self.text_memo[sha] = subprocess.run(["git", "-C", self.repo, "cat-file", "blob", sha],
                                                 capture_output=True).stdout.decode("utf-8", "replace")
        return self.text_memo[sha]

    def functions(self, sha: str, path: str):
        """[(name, long_name, start, end)], or None when the file cannot be parsed."""
        if sha not in self.fn_memo:
            try:
                src = self.text(sha)
                if path.endswith(".java"):
                    src = for_lizard(src)     # lizard otherwise loses whole records (javarecords.py)
                fl = tsparse.analyze_source_code(path, src).function_list
                self.fn_memo[sha] = [(f.name, getattr(f, "long_name", f.name), int(f.start_line), int(f.end_line))
                                     for f in fl]
            except tsparse.TsParserUnavailable:
                raise
            except Exception:
                self.fn_memo[sha] = None
        return self.fn_memo[sha]


def innermost(fns, line: int):
    """Index of the smallest function span holding `line`, or None."""
    best = None
    for i, (_n, _l, s, e) in enumerate(fns):
        if s <= line <= e and (best is None or e - s < fns[best][3] - fns[best][2]):
            best = i
    return best


def own_lines(fns, i: int) -> set[int]:
    _n, _l, s, e = fns[i]
    lines = set(range(s, e + 1))
    for j, (_n2, _l2, s2, e2) in enumerate(fns):
        if j != i and s <= s2 and e2 <= e and (e2 - s2) < (e - s):
            lines -= set(range(s2, e2 + 1))
    return lines or set(range(s, e + 1))


def body(text_lines: list[str], s: int, e: int) -> str:
    return "\n".join(ln.strip() for ln in text_lines[s - 1:e] if ln.strip())


def short(name: str) -> str:
    return name.split("::")[-1].split(".")[-1]


def classify_file(blobs: Blobs, prev: str, cur: str, prev_path: str, cur_path: str | None,
                  removed_lines: set[int], settled_lines: set[int], names_elsewhere: set[str]):
    """-> (per-kind removed/settled line counts, per-function rows, settled outside-function lines,
    deleted_with_new count)."""
    rem = defaultdict(int)
    sett = defaultdict(int)
    fn_rows, outside_rows = [], []
    psha = blobs.sha(prev, prev_path)
    pfns = blobs.functions(psha, prev_path) if psha else None
    if pfns is None:
        rem["unparsed"] += len(removed_lines)
        sett["unparsed"] += len(removed_lines & settled_lines)
        return rem, sett, fn_rows, outside_rows, 0
    csha = blobs.sha(cur, cur_path) if cur_path else None
    cfns = (blobs.functions(csha, cur_path) or []) if csha else []
    ptext = blobs.text(psha).splitlines()
    owner = defaultdict(set)
    for ln in removed_lines:
        i = innermost(pfns, ln)
        if i is None:
            txt = ptext[ln - 1] if 0 < ln <= len(ptext) else ""
            ok = outside_kind(txt)
            rem[ok] += 1
            sett[ok] += ln in settled_lines
            if ln in settled_lines:
                outside_rows.append({"path": prev_path, "line": ln, "kind": ok, "text": txt.strip()[:200]})
        else:
            owner[i].add(ln)
    by_long = {lng: k for k, (_n, lng, _s, _e) in enumerate(cfns)}
    by_name = defaultdict(list)
    for k, (n, _l, _s, _e) in enumerate(cfns):
        by_name[short(n)].append(k)
    prev_names = {short(n) for n, *_ in pfns}
    prev_longs = {lng for _n, lng, *_ in pfns}
    new_here = [k for k, (n, lng, _s, _e) in enumerate(cfns) if lng not in prev_longs and short(n) not in prev_names]
    ctext = blobs.text(csha).splitlines() if csha else []
    n_deleted_with_new = 0
    for i, lines in owner.items():
        name, lng, s, e = pfns[i]
        own = own_lines(pfns, i)
        share = len(lines & own) / len(own) if own else 1.0
        if lng in by_long or by_name.get(short(name)):
            kind = "rewritten" if share >= REWRITE_SHARE else "edited"
        else:
            kind = None
            old = body(ptext, s, e)
            for k in new_here:
                _cn, _cl, cs, ce = cfns[k]
                if difflib.SequenceMatcher(None, old, body(ctext, cs, ce), autojunk=False).ratio() >= RENAME_SIMILARITY:
                    kind = "renamed"
                    break
            if kind is None:
                kind = "moved" if short(name) in names_elsewhere else "deleted"
        if kind == "deleted" and new_here:
            n_deleted_with_new += 1
        n_set = len(lines & settled_lines)
        rem[kind] += len(lines)
        sett[kind] += n_set
        fn_rows.append({"path": prev_path, "function": lng, "kind": kind, "own_lines": len(own),
                        "removed": len(lines), "settled": n_set, "removed_share": round(share, 4),
                        "new_in_file": len(new_here)})
    return rem, sett, fn_rows, outside_rows, n_deleted_with_new


def measure_target(target: tuple[str, str, str, str]):
    """One (repo, run, phase, out_dir) -> writes <out_dir>/parts/<stack>-<run>.{ck,fn}.csv."""
    repo, run, phase, out, chains = target
    stack = os.path.basename(repo.rstrip("/")).replace("officehq-", "")
    blobs = Blobs(repo)
    parts = os.path.join(out, "parts")
    os.makedirs(parts, exist_ok=True)
    ck_path, fn_path, out_path = (os.path.join(parts, f"{stack}-{run}.{x}.csv") for x in ("ck", "fn", "out"))
    branches = git(repo, "for-each-ref", "--format=%(refname:short)", f"refs/heads/evolve/{run}").split()
    with open(ck_path, "w", newline="") as ckf, open(fn_path, "w", newline="") as fnf, \
            open(out_path, "w", newline="") as of:
        ckw, fnw, ow = csv.DictWriter(ckf, CK_FIELDS), csv.DictWriter(fnf, FN_FIELDS), csv.DictWriter(of, OUT_FIELDS)
        ckw.writeheader(); fnw.writeheader(); ow.writeheader()
        for branch in sorted(branches, key=lambda b: (b.split("/")[2], int(re.sub(r"\D", "", b.split("/")[-1]) or 0))):
            condition, chain = branch.split("/")[2], int(re.sub(r"\D", "", branch.split("/")[-1]))
            if chains and chain not in chains:
                continue
            caps = _read_captures(repo, branch)
            if not caps:
                continue
            last = max(caps)
            base = caps[min(caps)].get("prev_sha")
            globs, _prov = stack_layers(repo, base, expected=M.LAYERS)
            matchers = {lyr: M._matcher(g) for lyr, g in globs.items()}
            tip = caps[last].get("commit_sha") or git(repo, "rev-parse", branch).strip()
            cps = M._commit_checkpoints(repo, base, tip)
            todo = [k for k in sorted(caps) if phase == "all" or k > 2 * last / 3]
            for k in todo:
                rec = caps[k]
                cur, prev = rec.get("commit_sha") or "", rec.get("prev_sha") or ""
                if not cur or not prev:
                    continue          # no-op checkpoint: no commit, no row (as in analyze)
                cur_cp = cps.get(cur)
                ns = git(repo, "diff", "--name-status", "-M", prev, cur)
                for lyr, match in matchers.items():
                    row = {"stack": stack, "run_id": run, "condition": condition, "chain": chain, "checkpoint": k,
                           "phase": rec.get("phase") or "", "checkpoint_type": rec.get("type") or "additive",
                           "layer": lyr, "removed": 0, "settled": 0, "touched": 0, "deleted_with_new": 0}
                    for f in CK_FIELDS[11:]:
                        row.setdefault(f, 0)
                    modified, elsewhere_paths = [], []
                    for line in ns.splitlines():
                        p = line.split("\t")
                        if len(p) < 2:
                            continue
                        st = p[0]
                        if st.startswith("R") and len(p) >= 3:
                            pp, cp_ = p[1], p[2]
                        else:
                            pp = cp_ = p[-1]
                        if not match(cp_):
                            continue
                        if not st.startswith("D"):
                            elsewhere_paths.append(cp_)
                        if not st.startswith("A"):
                            modified.append((cp_, pp, None if st.startswith("D") else cp_))
                    if not modified:
                        ckw.writerow(row)
                        continue
                    names_by_path = {}
                    for pth in elsewhere_paths:
                        sha = blobs.sha(cur, pth)
                        fns = blobs.functions(sha, pth) if sha else None
                        names_by_path[pth] = {short(n) for n, *_ in (fns or [])}
                    for cur_path, prev_path, live_path in modified:
                        for a, r in M._numstat_pairs(repo, prev, cur, cur_path, prev_path):
                            row["touched"] += a + r
                        ranges = M._prev_changed_ranges(repo, prev, cur, cur_path, prev_path)
                        if not ranges:
                            continue
                        blame = M._blame_line_commits(repo, prev, prev_path)
                        removed, settled = set(), set()
                        for s, e in ranges:
                            for ln in range(s, e + 1):
                                removed.add(ln)
                                sha = blame.get(ln)
                                if sha and cur_cp is not None and sha in cps and max(cur_cp - cps[sha], 0) >= 2:
                                    settled.add(ln)
                        row["removed"] += len(removed)
                        row["settled"] += len(settled)
                        elsewhere = set().union(*(v for pth, v in names_by_path.items() if pth != live_path)) \
                            if names_by_path else set()
                        rem, sett, fn_rows, out_rows, dwn = classify_file(blobs, prev, cur, prev_path, live_path,
                                                                removed, settled, elsewhere)
                        for kind in KINDS:
                            row[f"removed_{kind}"] += rem.get(kind, 0)
                            row[f"settled_{kind}"] += sett.get(kind, 0)
                        for fr in fn_rows:
                            row[f"fns_{fr['kind']}"] += 1
                            fnw.writerow({"stack": stack, "run_id": run, "condition": condition, "chain": chain,
                                          "checkpoint": k, "checkpoint_type": row["checkpoint_type"],
                                          "layer": lyr, **fr})
                        for orow in out_rows:
                            ow.writerow({"stack": stack, "run_id": run, "condition": condition, "chain": chain,
                                         "checkpoint": k, "layer": lyr, **orow})
                        row["deleted_with_new"] += dwn
                    ckw.writerow(row)
            ckf.flush(); fnf.flush(); of.flush()
            print(f"  {stack} {run} {condition}/chain{chain}: {len(todo)} checkpoint(s)", file=sys.stderr, flush=True)
    return ck_path, fn_path, out_path


def concat(paths: list[str], dest: str):
    with open(dest, "w", newline="") as out:
        w = None
        for p in paths:
            with open(p) as fh:
                r = csv.DictReader(fh)
                if w is None:
                    w = csv.DictWriter(out, r.fieldnames)
                    w.writeheader()
                for row in r:
                    w.writerow(row)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--phase", choices=("late", "all"), default="late",
                    help="late = the final third of checkpoints (what the chain-level tests use); all = every one")
    ap.add_argument("--jobs", type=int, default=2, help="stacks measured in parallel (one git/parser process each)")
    ap.add_argument("--chains", default="", help="comma list of chain numbers to measure (default: all)")
    ap.add_argument("targets", nargs="+", help="<stack-repo>:<run_id>")
    args = ap.parse_args()
    chains = {int(c) for c in args.chains.split(",") if c.strip()}
    os.makedirs(args.out, exist_ok=True)
    jobs = [(os.path.expanduser(t.rpartition(":")[0]), t.rpartition(":")[2], args.phase, args.out, chains) for t in args.targets]
    with Pool(max(1, min(args.jobs, len(jobs)))) as pool:
        done = pool.map(measure_target, jobs, chunksize=1)
    for i, name in enumerate(("checkpoints.csv", "functions.csv", "outside_lines.csv")):
        concat([d[i] for d in done], os.path.join(args.out, name))
    print(f"wrote {args.out}/checkpoints.csv, functions.csv, outside_lines.csv", file=sys.stderr)


if __name__ == "__main__":
    main()
