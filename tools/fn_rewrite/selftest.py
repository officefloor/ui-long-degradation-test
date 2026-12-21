"""Selftest for tools/fn_rewrite: the record rewrite and the per-function classification, on a
throwaway git repo.   python -I tools/fn_rewrite/selftest.py   (expect: OK)"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lizard  # noqa: E402

import measure as Mz  # noqa: E402
from javarecords import for_lizard  # noqa: E402  (the harness's java_records_as_classes)


def test_record_rewrite():
    src = ("public record R(int x,\n        java.util.List<String> ys) {\n"
           "    public R with(int x) {\n        return new R(x, ys);\n    }\n"
           "    public int two() { return 2; }\n}\n")
    as_is = lizard.analyze_file.analyze_source_code("R.java", src).function_list
    fixed = lizard.analyze_file.analyze_source_code("R.java", for_lizard(src)).function_list
    assert as_is == [], "lizard no longer loses this record: javarecords may be unnecessary"
    assert [(f.name, f.start_line) for f in fixed] == [("R::with", 3), ("R::two", 6)], fixed
    assert for_lizard(src).count("\n") == src.count("\n")


OLD = """// header comment
import a.B;

class C {
    int kept(int x) {
        int a = 1;
        int b = 2;
        int c = 3;
        int d = 4;
        return a + b + c + d + x;
    }

    int redone(int x) {
        int p = x * 2;
        int q = p + 1;
        return q;
    }

    int gone(int x) {
        return x - 1;
    }

    int oldName(int x) {
        int total = 0;
        for (int i = 0; i < x; i++) { total += i * 3; }
        return total;
    }
}
"""
NEW = """// header comment, reworded
import a.B;

class C {
    int kept(int x) {
        int a = 1;
        int b = 2;
        int c = 30;
        int d = 4;
        return a + b + c + d + x;
    }

    int redone(int x) {
        return x * 7 - 5;
    }

    int newName(int x, int step) {
        int total = 0;
        for (int i = 0; i < x; i++) { total += i * 3; }
        return total;
    }
}
"""


def test_classify():
    with tempfile.TemporaryDirectory() as d:
        g = lambda *a: subprocess.run(["git", "-C", d, *a], check=True, capture_output=True, text=True).stdout
        g("init", "-q")
        g("config", "user.email", "t@t"); g("config", "user.name", "t")
        p = os.path.join(d, "C.java")
        open(p, "w").write(OLD); g("add", "."); g("commit", "-qm", "old")
        open(p, "w").write(NEW); g("commit", "-qam", "new")
        diff = g("diff", "-U0", "HEAD~1", "HEAD", "--", "C.java")
        removed = set()
        for line in diff.splitlines():
            if line.startswith("@@"):
                old = line.split()[1][1:].split(",")
                s, n = int(old[0]), int(old[1]) if len(old) > 1 else 1
                removed |= set(range(s, s + n))
        rem, sett, fns, outside, _dwn = Mz.classify_file(Mz.Blobs(d), "HEAD~1", "HEAD", "C.java", "C.java",
                                                         removed, removed, set())
        kinds = {f["function"].split("(")[0].split("::")[-1]: f["kind"] for f in fns}
        assert kinds == {"kept": "edited", "redone": "rewritten", "gone": "deleted", "oldName": "renamed"}, kinds
        assert rem["outside_comment"] == 2 and sett["outside_comment"] == 2, dict(rem)   # header comment + a blank line
        assert sum(rem.values()) == len(removed), (dict(rem), len(removed))
        assert all(o["kind"].startswith("outside_") for o in outside)


def main():
    for t in (test_record_rewrite, test_classify):
        t()
        print(f"  ok  {t.__name__}")
    print("OK")


if __name__ == "__main__":
    main()
