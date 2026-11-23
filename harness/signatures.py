"""Signature churn: does a change arrive by widening existing signatures or by adding functions?

An additive-against-mutative measure, over the production Java a checkpoint touched. Existing
functions whose parameter types the checkpoint changed, against functions it added:
`sig_churn_share` near 0 means rules arrive as new functions; near 1 means they arrive by widening
existing signatures. Moved here from harness/dataflow.py when the data-flow and reach families were
removed (DESIGN.md §8, 2026-11-23); the code is unchanged.
"""
from __future__ import annotations

import re
import subprocess
from collections import defaultdict

from . import tsparse

_ANNOT = re.compile(r"@\s*[\w.]+(\s*\([^)]*\))?")


def _split_top(s: str) -> list[str]:
    """Split on commas outside <...> and (...)."""
    out, depth, cur = [], 0, []
    for ch in s:
        if ch in "<(":
            depth += 1
        elif ch in ">)":
            depth -= 1
        if ch == "," and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        out.append("".join(cur))
    return out


def params(long_name: str) -> list[tuple[str, str]]:
    """[(name, type)] from lizard's long_name, e.g.
    `A::f( final @ Valid Owner owner , Map<String,Pet> m)` -> [('owner','Owner'),
    ('m','Map<String,Pet>')]. Annotations and `final` are dropped, varargs kept as `T...`."""
    lo, hi = long_name.find("("), long_name.rfind(")")
    if lo < 0 or hi <= lo:
        return []
    out = []
    for p in _split_top(long_name[lo + 1:hi]):
        p = _ANNOT.sub(" ", p)
        p = re.sub(r"\bfinal\b", " ", p).strip()
        if not p:
            continue
        m = re.match(r"(.*?)\s*([A-Za-z_$][\w$]*)\s*$", p, re.S)
        if not m or not m.group(1).strip():
            continue
        typ = re.sub(r"\s+", "", m.group(1))
        out.append((m.group(2), typ))
    return out


def _sigs_at(worktree: str, ref: str, path: str) -> dict[str, list[tuple[str, ...]]]:
    """method name -> [parameter-type tuple per overload] for path@ref."""
    try:
        code = subprocess.run(["git", "-C", worktree, "show", f"{ref}:{path}"],
                              capture_output=True, text=True, timeout=60).stdout
        fl = tsparse.analyze_source_code(path, code).function_list
    except Exception:
        return {}
    out: dict = defaultdict(list)
    for f in fl:
        out[f.name.split("::")[-1]].append(tuple(t for _, t in params(f.long_name)))
    return out


def signature_churn(worktree: str, prev_ref: str, cur_ref: str,
                    prod: callable) -> dict:
    """Existing functions whose parameter types changed vs functions added, over the
    production Java this checkpoint touched. A method is 'existing' when its file (after
    rename detection) already had a method of that name; overloads are paired so that a
    re-signatured overload counts as changed and only the surplus counts as new."""
    blank = {"sig_changed_fns": None, "sig_new_fns": None, "sig_params_added": None,
             "sig_params_removed": None, "sig_churn_share": None}
    try:
        ns = subprocess.run(["git", "-C", worktree, "diff", "--name-status", "-M",
                             prev_ref, cur_ref], capture_output=True, text=True,
                            timeout=60).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return blank
    changed = new = added = removed = 0
    for line in ns.splitlines():
        parts = line.split("\t")
        if len(parts) < 2 or not prod(parts[-1]):
            continue
        status, old, path = parts[0], parts[1], parts[-1]
        cur = _sigs_at(worktree, cur_ref, path)
        prev = {} if status.startswith("A") else _sigs_at(worktree, prev_ref, old)
        for name, cs in cur.items():
            ps = list(prev.get(name, []))
            gone = [p for p in ps if p not in cs]
            came = [c for c in cs if c not in ps]
            pairs = min(len(gone), len(came))
            changed += pairs
            new += len(came) - pairs
            for p, c in zip(sorted(gone, key=len), sorted(came, key=len)):
                added += max(0, len(c) - len(p))
                removed += max(0, len(p) - len(c))
    return {
        "sig_changed_fns": changed,
        "sig_new_fns": new,
        "sig_params_added": added,
        "sig_params_removed": removed,
        "sig_churn_share": round(changed / (changed + new), 4) if changed + new else None,
    }
