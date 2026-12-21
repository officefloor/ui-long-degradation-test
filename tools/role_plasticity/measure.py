"""Backend code split by what it does, per checkpoint, for the plasticity re-check.

Why: in Runs A/B the OfficeFloor agents wrote raw JDBC (Spring's used JPA) and hand-written
validation (Spring's used Bean Validation annotations). Both are style choices, not the
architecture under test, and both add complexity to OfficeFloor's backend. This measures the
backend three ways so the chain-spread / plasticity ratio can be recomputed with those parts
taken out:

    full                 every Java function under src/main/java
    no-data-access       minus functions that run SQL / are JPA entities or repositories
    no-data-access-val   minus validation too (Validate*/ *Validator classes, validate*/check*/
                         require*/ensure* methods)

Classification is per FUNCTION (lizard's function list), not per file, because Run C's Javalin
controllers hold their SQL inline: a file-level split would call almost all of it data access.

    data access   the function body runs SQL (JdbcTemplate/JDBC calls, a SQL string literal,
                  EntityManager / JPA query calls), or the class is a JPA @Entity or a Spring Data
                  repository interface
    validation    the class is named Validate* / *Validator, or the method validate*/check*/
                  require*/ensure*
    rest          everything else

Per checkpoint and view: total_cc, total_fns, fn_loc (non-blank lines inside the counted
functions), total_files (files with at least one counted function), and the file-level placement
of complexity: ccdist_file_top1, ccdist_file_hhi, ccdist_file_gini. Names follow the harness's
columns, but the numbers are this script's: fn_loc is NOT the harness's source_loc (which counts
every line), and the file shares are over the counted functions only.

The checkpoint tree is the `cpNN agent ...` commit on each evolve/<run>/<condition>/chain<n>
branch. Blobs are cached by sha, so a file unchanged between checkpoints is parsed once.

Read-only on the stack repos. Usage:

    python tools/role_plasticity/measure.py --out <dir> [--phase late|all] \
        <stack-repo>:<run_id> [<stack-repo>:<run_id> ...]

writes <dir>/checkpoints.csv (one row per stack, chain, checkpoint, view) and
<dir>/tip_files.csv (one row per function-role per file at each chain's last checkpoint).
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import subprocess
import sys
from collections import defaultdict

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
from harness import tsparse  # noqa: E402  (lizard, with Java records read as classes)

VIEWS = ("full", "no-data-access", "no-data-access-val")

SQL_CALL = re.compile(
    r"\.(query|queryForObject|queryForList|queryForMap|queryForRowSet|update|batchUpdate|execute)\s*\("
    r"|prepareStatement|prepareCall|executeQuery|executeUpdate|executeBatch|\bResultSet\b"
    r"|createNativeQuery|createQuery|entityManager\.|\bem\.(persist|merge|find|remove)\b")
SQL_HOLDER = re.compile(r"\b(jdbc\w*|\w*[Tt]emplate|db|database|conn\w*|stmt|ps|handle|client)\b\s*\.")
SQL_LITERAL = re.compile(r'"\s*(select\s|insert\s+into|update\s+\w+\s+set|delete\s+from|merge\s+into'
                         r'|with\s+\w+\s+as\s*\()', re.I)
JPA_CLASS = re.compile(r"@Entity\b|@Embeddable\b|@MappedSuperclass\b|interface\s+\w+\s+extends\s+\w*Repository\b")
VALIDATION_CLASS = re.compile(r"^(Validate\w*|\w*Validator)$")
VALIDATION_FN = re.compile(r"^(validate|check|require|ensure)([A-Z_]\w*)?$")


def git(repo: str, *args: str) -> str:
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout


def checkpoint_commits(repo: str, branch: str) -> dict[int, str]:
    """checkpoint -> sha of its `cpNN agent` commit (the last one, should a checkpoint repeat)."""
    out = {}
    for line in git(repo, "log", "--reverse", "--format=%H %s", branch).splitlines():
        sha, _, subj = line.partition(" ")
        m = re.match(r"cp(\d+) agent\b", subj)
        if m:
            out[int(m.group(1))] = sha
    return out


class BlobCache:
    """sha -> list of (role, cc, nloc) per function, parsed once per blob."""

    def __init__(self, repo: str):
        self.repo, self.memo = repo, {}
        self.proc = subprocess.Popen(["git", "-C", repo, "cat-file", "--batch"], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE)

    def _read(self, sha: str) -> str:
        self.proc.stdin.write(f"{sha}\n".encode())
        self.proc.stdin.flush()
        hdr = self.proc.stdout.readline().split()
        size = int(hdr[2])
        data = self.proc.stdout.read(size)
        self.proc.stdout.read(1)
        return data.decode("utf-8", "replace")

    def functions(self, sha: str, path: str):
        if sha not in self.memo:
            self.memo[sha] = classify(path, self._read(sha))
        return self.memo[sha]

    def close(self):
        self.proc.stdin.close()
        self.proc.wait()


def classify(path: str, src: str):
    simple = os.path.basename(path)[:-5]
    lines = src.splitlines()
    whole_class = None
    if JPA_CLASS.search(src):
        whole_class = "data access"
    elif VALIDATION_CLASS.match(simple):
        whole_class = "validation"
    out = []
    for fn in tsparse.analyze_source_code(path, src).function_list:
        body = "\n".join(lines[fn.start_line - 1:fn.end_line])
        if whole_class:
            role = whole_class
        elif SQL_LITERAL.search(body) or (SQL_CALL.search(body) and SQL_HOLDER.search(body)):
            role = "data access"
        elif VALIDATION_FN.match(fn.name.split("::")[-1]):
            role = "validation"
        else:
            role = "rest"
        out.append((role, fn.cyclomatic_complexity, fn.nloc))
    return out


def in_view(role: str, view: str) -> bool:
    if view == "full":
        return True
    if role == "data access":
        return False
    return not (view == "no-data-access-val" and role == "validation")


def placement(per_file: list[float]) -> dict:
    tot = sum(per_file)
    if tot <= 0:
        return {"ccdist_file_top1": "", "ccdist_file_hhi": "", "ccdist_file_gini": ""}
    shares = sorted(v / tot for v in per_file)
    n = len(shares)
    gini = sum((2 * (i + 1) - n - 1) * s for i, s in enumerate(shares)) / n if n > 1 else 0.0
    return {"ccdist_file_top1": shares[-1], "ccdist_file_hhi": sum(s * s for s in shares),
            "ccdist_file_gini": gini}


def measure(repo: str, run: str, phase: str, ck_writer, tip_writer):
    stack = os.path.basename(repo.rstrip("/")).replace("officehq-", "")
    branches = [b for b in git(repo, "for-each-ref", "--format=%(refname:short)", f"refs/heads/evolve/{run}").split()]
    cache = BlobCache(repo)
    for branch in sorted(branches, key=lambda b: (b.split("/")[2], int(re.sub(r"\D", "", b.split("/")[-1]) or 0))):
        condition, chain = branch.split("/")[2], int(re.sub(r"\D", "", branch.split("/")[-1]))
        cps = checkpoint_commits(repo, branch)
        if not cps:
            continue
        last = max(cps)
        todo = sorted(c for c in cps if phase == "all" or c > 2 * last / 3)
        for cp in todo:
            files = []
            for line in git(repo, "ls-tree", "-r", cps[cp], "--", "src/main/java").splitlines():
                meta, path = line.split("\t", 1)
                if path.endswith(".java"):
                    files.append((path, meta.split()[2]))
            per_view = {v: {"total_cc": 0, "total_fns": 0, "fn_loc": 0, "files": defaultdict(float)} for v in VIEWS}
            tip = defaultdict(lambda: [0, 0, 0])
            for path, sha in files:
                for role, c, nloc in cache.functions(sha, path):
                    for v in VIEWS:
                        if in_view(role, v):
                            a = per_view[v]
                            a["total_cc"] += c
                            a["total_fns"] += 1
                            a["fn_loc"] += nloc
                            a["files"][path] += c
                    if cp == last:
                        t = tip[(path, role)]
                        t[0] += 1; t[1] += c; t[2] += nloc
            for v in VIEWS:
                a = per_view[v]
                ck_writer.writerow({"stack": stack, "run_id": run, "condition": condition, "chain": chain,
                                    "checkpoint": cp, "phase": "late" if cp > 2 * last / 3 else "",
                                    "view": v, "total_cc": a["total_cc"], "total_fns": a["total_fns"],
                                    "fn_loc": a["fn_loc"], "total_files": len(a["files"]),
                                    **placement(list(a["files"].values()))})
            for (path, role), (nf, c, nloc) in sorted(tip.items()):
                tip_writer.writerow({"stack": stack, "run_id": run, "condition": condition, "chain": chain,
                                     "checkpoint": last, "path": path, "role": role, "fns": nf, "cc": c,
                                     "fn_loc": nloc})
        print(f"  {stack} {run} {condition}/chain{chain}: {len(todo)} checkpoint(s)", file=sys.stderr, flush=True)
    cache.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--phase", choices=("late", "all"), default="late",
                    help="late = the final third of checkpoints (what the chain spread uses); all = every one")
    ap.add_argument("targets", nargs="+", help="<stack-repo>:<run_id>")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "checkpoints.csv"), "w", newline="") as ck, \
            open(os.path.join(args.out, "tip_files.csv"), "w", newline="") as tf:
        ckw = csv.DictWriter(ck, fieldnames=["stack", "run_id", "condition", "chain", "checkpoint", "phase", "view",
                                             "total_cc", "total_fns", "fn_loc", "total_files", "ccdist_file_top1",
                                             "ccdist_file_hhi", "ccdist_file_gini"])
        tfw = csv.DictWriter(tf, fieldnames=["stack", "run_id", "condition", "chain", "checkpoint", "path", "role",
                                             "fns", "cc", "fn_loc"])
        ckw.writeheader(); tfw.writeheader()
        for t in args.targets:
            repo, _, run = t.rpartition(":")
            measure(os.path.expanduser(repo), run, args.phase, ckw, tfw)
            ck.flush(); tf.flush()


if __name__ == "__main__":
    main()
