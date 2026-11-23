"""Self-test for signature churn (harness/signatures.py).

Run:  .venv/bin/python -m harness.signatures_selftest

The fixture is the signature case of the removed data-flow self-test, unchanged: between two
commits, `Repo.repo(Owner)` becomes `repo(Owner, int)` (an existing function re-signatured, one
parameter added), `extra()` is added and `keep()` is untouched.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile

from . import signatures
from .deep_metrics import _is_prod_java

PREV_REPO = """package t;
public class Repo {
    public String repo(Owner o) { return o.getName(); }
    public int keep() { return 2; }
}
"""
CUR_REPO = """package t;
public class Repo {
    public String repo(Owner o, int id) { return o.getName() + id; }
    public int extra() { return 1; }
    public int keep() { return 2; }
}
"""
UNTOUCHED = """package t;
public class Util {
    public void log(Owner o) { System.out.println("x"); }
}
"""
EXPECTED = {"sig_changed_fns": 1, "sig_new_fns": 1, "sig_params_added": 1,
            "sig_params_removed": 0, "sig_churn_share": 0.5}


def _git(root, *args):
    subprocess.run(["git", "-C", root, *args], check=True, capture_output=True)


def run() -> bool:
    root = tempfile.mkdtemp(prefix="signatures_selftest_")
    try:
        src = os.path.join(root, "src", "main", "java", "t")
        os.makedirs(src)
        _git(root, "init", "-q")
        _git(root, "config", "user.email", "t@t")
        _git(root, "config", "user.name", "t")
        for name, body in (("Repo", PREV_REPO), ("Util", UNTOUCHED)):
            with open(os.path.join(src, f"{name}.java"), "w") as fh:
                fh.write(body)
        _git(root, "add", "-A")
        _git(root, "commit", "-qm", "prev")
        with open(os.path.join(src, "Repo.java"), "w") as fh:
            fh.write(CUR_REPO)
        _git(root, "commit", "-qam", "cur")
        got = signatures.signature_churn(root, "HEAD~1", "HEAD", _is_prod_java)
        ok = got == EXPECTED
        print(f"  {'ok  ' if ok else 'FAIL'} signature churn: {got}")
        return ok
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main() -> int:
    ok = run()
    print("signatures selftest: OK" if ok else "signatures selftest: FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
