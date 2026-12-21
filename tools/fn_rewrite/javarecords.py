"""lizard 1.23.0 loses EVERY function of a Java record that declares a method returning the
record's own type (`public Person with(...)`, `static Range of(...)`): the file comes back with
zero functions and no error. A compact constructor (`public R { ... }`) is also dropped.

`for_lizard(src)` rewrites each `record Name(components)` header to `class Name` and blanks
the components, keeping every newline, so lizard parses the body as a class's and every function
keeps its real line numbers. Nothing else in the file changes.

    python tools/fn_rewrite/javarecords.py [--csv chains.csv] <stack-repo>:<run_id> [...]

prints, per stack, at each chain's LAST checkpoint, how much backend the harness's parser (lizard
as is) misses: functions and cyclomatic complexity with and without the rewrite, and how many
files were affected; then each declared backend contrast's tip total CC, as is and fixed, with the
chain rank test (harness.ranktest). --csv writes the per-chain totals. Read-only on the repos.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys

sys.dont_write_bytecode = True
import lizard  # noqa: E402

RECORD = re.compile(r"\brecord\s+(\w+)\s*(<[^>{]*>)?\s*\(")


def for_lizard(src: str) -> str:
    out, pos = [], 0
    for m in RECORD.finditer(src):
        if m.start() < pos:
            continue
        depth, i = 1, m.end()
        while i < len(src) and depth:
            depth += {"(": 1, ")": -1}.get(src[i], 0)
            i += 1
        comps = src[m.end():i]
        out.append(src[pos:m.start()])
        out.append(f"class {m.group(1)}{m.group(2) or ''} " + re.sub(r"[^\n]", " ", comps) + " ")
        pos = i
    out.append(src[pos:])
    return "".join(out)


def stats(path: str, src: str):
    fl = lizard.analyze_file.analyze_source_code(path, src).function_list
    return len(fl), sum(f.cyclomatic_complexity for f in fl)


def git(repo, *a):
    return subprocess.run(["git", "-C", repo, *a], capture_output=True, text=True, check=True).stdout


def main(argv):
    out_csv = None
    if argv[:1] == ["--csv"]:
        out_csv, argv = argv[1], argv[2:]
    chains = []
    print("| stack | chains | files with a record | files lizard under-reads | fns as is | fns fixed | CC as is | CC fixed | CC missed |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for t in argv:
        repo, _, run = os.path.expanduser(t).rpartition(":")
        stack = os.path.basename(repo.rstrip("/")).replace("officehq-", "")
        tot = [0] * 6
        branches = git(repo, "for-each-ref", "--format=%(refname:short)", f"refs/heads/evolve/{run}").split()
        n = 0
        for b in branches:
            if "/just-solve/" not in b:
                continue
            tip = None
            for line in git(repo, "log", "--format=%H %s", b).splitlines():
                sha, _, subj = line.partition(" ")
                if re.match(r"cp\d+ agent\b", subj):
                    tip = sha
                    break
            if not tip:
                continue
            n += 1
            ch = {"stack": stack, "run_id": run, "chain": b.rsplit("chain", 1)[-1],
                  "fns_as_is": 0, "fns_fixed": 0, "cc_as_is": 0, "cc_fixed": 0}
            chains.append(ch)
            for line in git(repo, "ls-tree", "-r", tip, "--", "src/main/java").splitlines():
                meta, path = line.split("\t", 1)
                if not path.endswith(".java"):
                    continue
                src = git(repo, "cat-file", "blob", meta.split()[2])
                f0, c0 = stats(path, src)
                f1, c1 = (stats(path, for_lizard(src)) if RECORD.search(src) else (f0, c0))
                ch["fns_as_is"] += f0; ch["fns_fixed"] += f1; ch["cc_as_is"] += c0; ch["cc_fixed"] += c1
                if not RECORD.search(src):
                    continue
                tot[0] += 1
                tot[1] += (f1 > f0)
                tot[2] += f0; tot[3] += f1; tot[4] += c0; tot[5] += c1
        print(f"| {stack} | {n} | {tot[0]} | {tot[1]} | {tot[2]} | {tot[3]} | {tot[4]} | {tot[5]} | {tot[5] - tot[4]} |")
    print("\nRecord files only; `fns`/`CC` summed over every chain's tip.\n")
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
    from harness import ranktest as RT
    from harness.overview import CONTRASTS, CONTRAST_SPEC
    have = {c["stack"] for c in chains}
    print("| contrast | parse | A median CC | B median CC | A − B | P(A>B) | p two-sided |")
    print("|---|---|---:|---:|---:|---:|---:|")
    for kind, a, b in CONTRASTS:
        if kind != "backend" or (kind, a, b) not in CONTRAST_SPEC or a not in have or b not in have:
            continue
        for f, label in (("cc_as_is", "lizard as is (the harness)"), ("cc_fixed", "records fixed")):
            x = RT.mann_whitney([c[f] for c in chains if c["stack"] == a], [c[f] for c in chains if c["stack"] == b])
            print(f"| {a} − {b} | {label} | {x['median_a']:.0f} | {x['median_b']:.0f} | "
                  f"{x['median_a'] - x['median_b']:+.0f} | {x['p_ab']:.2f} | {RT.fmt_p(x['p_two'])} |")
    if out_csv:
        import csv
        with open(out_csv, "w", newline="") as fh:
            w = csv.DictWriter(fh, list(chains[0]))
            w.writeheader()
            w.writerows(chains)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
