"""Self-test: node roots (OfficeFloor's method rule, Spring's and Javalin's handlers), propagation cost, and the
conservation statistics (chain spread, intervention spread S, plasticity ratio R).

    .venv/bin/python -m harness.conservation_selftest
"""
from __future__ import annotations

import os
import tempfile

import numpy as np

from . import conservation as cons
from . import deep_metrics, metrics


def _write(root, rel, text):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as fh:
        fh.write(text)


def _index(root):
    fns = metrics.functions(root, ["src/main/java/**/*.java"])
    return fns, deep_metrics._call_index(root, fns)


_OF_CFG = {"node_roots": {"wiring_glob": "src/main/resources/officefloor/rest/**/*.yml",
                          "node_method": "service"}}


def test_officefloor_step_uses_the_single_public_method_not_the_step_key():
    """OfficeFloor (ComposeSectionSource.loadProcedure) takes a class's ONLY public method; the
    step key names the function. The old rule (`node_method: service`) found none of these."""
    with tempfile.TemporaryDirectory() as d:
        _write(d, "src/main/resources/officefloor/rest/a.GET.yml",
               "load:\n  class: app.LoadA\n  next: respond\nrespond:\n  class: app.RespondA\n")
        _write(d, "src/main/java/app/LoadA.java",
               "package app;\npublic class LoadA {\n  public void fetch(int x) { if (x > 1) { help(); } }\n"
               "  private void help() { }\n}\n")
        _write(d, "src/main/java/app/RespondA.java",
               "package app;\npublic class RespondA {\n  public RespondA() { }\n"
               "  public void respond(int y) { if (y > 0) { } }\n}\n")
        fns, idx = _index(d)
        roots = deep_metrics._node_roots(d, idx[0], _OF_CFG)
        assert sorted(r["_key"] for r in roots) == [("LoadA", "fetch"), ("RespondA", "respond")], roots
        st = deep_metrics.node_closure_stats(d, fns, _OF_CFG, index=idx)
        assert st["node_count"] == 2, st


def test_officefloor_several_public_methods_need_method_key_then_node_method():
    with tempfile.TemporaryDirectory() as d:
        _write(d, "src/main/resources/officefloor/rest/b.POST.yml",
               "save:\n  class: app.Multi\n  method: store\nother:\n  class: app.Legacy\n"
               "skip:\n  class: app.Unresolvable\n")
        _write(d, "src/main/java/app/Multi.java",
               "package app;\npublic class Multi {\n  public void store() { }\n  public void other() { }\n}\n")
        _write(d, "src/main/java/app/Legacy.java",
               "package app;\npublic class Legacy {\n  public void service() { }\n  public void x() { }\n}\n")
        _write(d, "src/main/java/app/Unresolvable.java",
               "package app;\npublic class Unresolvable {\n  public void a() { }\n  public void b() { }\n}\n")
        _fns, idx = _index(d)
        keys = sorted(r["_key"] for r in deep_metrics._node_roots(d, idx[0], _OF_CFG))
        assert keys == [("Legacy", "service"), ("Multi", "store")], keys


def test_spring_handlers_are_nodes_when_no_wiring_or_entry_handler():
    with tempfile.TemporaryDirectory() as d:
        _write(d, "src/main/java/app/SheetController.java",
               "package app;\npublic class SheetController {\n  public int list() { return 1; }\n"
               "  public int get(int id) { if (id > 0) { return id; } return 0; }\n}\n")
        _write(d, "src/main/java/app/SheetService.java",
               "package app;\npublic class SheetService {\n  public int load() { return 2; }\n}\n")
        fns, idx = _index(d)
        roots = deep_metrics._node_roots(d, idx[0], {"handler_pattern": "Controller[^:]*::"})
        assert sorted(r["_key"] for r in roots) == [("SheetController", "get"), ("SheetController", "list")]
        # entry_handler keeps the source's single-node meaning.
        one = deep_metrics._node_roots(d, idx[0], {"entry_handler": "Controller[^:]*::",
                                                   "handler_pattern": "Controller[^:]*::"})
        assert [r["_key"] for r in one] == [("SheetController", "get")]


def test_javalin_controller_methods_are_nodes():
    """The control stack (docs/PLAN.md §2.3) registers static handler methods centrally, Javalin's own
    idiom (`app.get("/api/sheets", SheetController::list)`); the method references are the nodes, and
    what a handler reaches through a static (here SheetStore) is in its closure. The registration
    lambda in Application is not a node."""
    with tempfile.TemporaryDirectory() as d:
        _write(d, "src/main/java/app/Application.java",
               "package app;\nimport io.javalin.Javalin;\npublic class Application {\n"
               "  public static void main(String[] args) {\n    Javalin app = Javalin.create();\n"
               "    app.get(\"/api/sheets\", SheetController::list);\n"
               "    app.get(\"/actuator/health\", ctx -> ctx.result(\"UP\"));\n    app.start(3000);\n  }\n}\n")
        _write(d, "src/main/java/app/SheetController.java",
               "package app;\nimport io.javalin.http.Context;\npublic class SheetController {\n"
               "  public static void list(Context ctx) { ctx.json(SheetStore.load(ctx.queryParam(\"id\"))); }\n"
               "  public static void save(Context ctx) { if (ctx.body().isEmpty()) { return; } SheetStore.load(\"x\"); }\n}\n")
        _write(d, "src/main/java/app/SheetStore.java",
               "package app;\npublic class SheetStore {\n"
               "  static int load(String id) { if (id == null) { return 0; } return 1; }\n}\n")
        fns, idx = _index(d)
        roots = deep_metrics._node_roots(d, idx[0], {"handler_pattern": "Controller[^:]*::"})
        assert sorted(r["_key"] for r in roots) == [("SheetController", "list"), ("SheetController", "save")], \
            [r["_key"] for r in roots]
        st = deep_metrics.node_closure_stats(d, fns, {"handler_pattern": "Controller[^:]*::"}, index=idx)
        assert st["node_count"] == 2, st
        # Both handlers reach SheetStore.load (CC 2): list 1 + 2, save 2 + 2.
        assert st["node_cc_max"] == 4 and st["node_path_cc"] == 1 + 2 + 2, st


def test_propagation_cost_counts_the_diagonal():
    """A -> B -> C over three files: visibility rows reach 3, 2, 1 files (each reaches itself),
    so propagation cost = 6 / 9."""
    with tempfile.TemporaryDirectory() as d:
        _write(d, "src/main/java/app/A.java", "package app;\npublic class A {\n  void a() { bee(); }\n}\n")
        _write(d, "src/main/java/app/B.java", "package app;\npublic class B {\n  void bee() { sea(); }\n}\n")
        _write(d, "src/main/java/app/C.java", "package app;\npublic class C {\n  void sea() { }\n}\n")
        fns, idx = _index(d)
        pc = deep_metrics.propagation_cost(fns, deep_metrics.call_adjacency(*idx))
        assert pc["propagation_files"] == 3 and abs(pc["propagation_cost"] - 6 / 9) < 1e-6, pc
        assert pc["propagation_fanout_max"] == 2 and pc["propagation_fanout_median"] == 1.0, pc


def _rows(stack, cond, per_chain, field="backend_total_cc", n=9):
    """n checkpoints per chain (last third `late`), the late value per chain from per_chain."""
    out = []
    for c, v in per_chain.items():
        for k in range(1, n + 1):
            phase = "early" if k <= n / 3 else "mid" if k <= 2 * n / 3 else "late"
            out.append({"stack": stack, "model": "m", "condition": cond, "run_id": "r",
                        "chain": str(c), "checkpoint": str(k), "phase": phase,
                        field: str(v if phase == "late" else v * 100)})
    return out


def test_chain_means_use_the_final_phase_only():
    rows = _rows("s", "just-solve", {1: 10, 2: 20})
    assert cons.chain_means(rows, "backend_total_cc") == {"1": 10.0, "2": 20.0}
    unlabelled = [{**r, "phase": ""} for r in rows]
    assert cons.chain_means(unlabelled, "backend_total_cc") == {"1": 10.0, "2": 20.0}
    assert cons.chain_means(rows, "backend_absent") == {}


def test_spreads_and_ratio():
    assert abs(cons.cv([10, 10, 10]) - 0.0) < 1e-12
    assert abs(cons.rel_range([8, 10, 12]) - 0.4) < 1e-12
    assert cons.cv([0, 0]) is None and cons.cv([5]) is None
    # identical arms: R exactly 1 and the bootstrap centred on parity.
    v = [10, 11, 9, 12, 8, 10, 11, 9, 10, 10]
    a, b = cons.chain_spread(v), cons.chain_spread(v)
    r = cons.ratio(b, a, "cv")
    assert abs(r["R"] - 1) < 1e-12 and 0.3 < r["p_gt1"] < 0.7 and r["lo"] < 1 < r["hi"], r
    # a wider arm: R well above 1 and the interval above parity.
    w = cons.chain_spread([5, 15, 2, 18, 6, 14, 3, 17, 10, 10])
    r = cons.ratio(w, a, "cv")
    assert r["R"] > 3 and r["lo"] > 1 and r["p_gt1"] > 0.95, r


def test_intervention_spread_is_the_papers_S():
    cells = {"c1": [10.0] * 10, "c2": [12.0] * 10, "c3": [14.0] * 10}
    s = cons.intervention_spread(cells)
    assert abs(s["S"] - 4 / 12) < 1e-12 and abs(s["lo"] - 4 / 12) < 1e-9, s
    assert cons.intervention_spread({"only": [1.0, 2.0]})["S"] is None


def test_markdown_omits_absent_metrics_and_forms_only_declared_contrasts():
    from . import overview
    a = _rows("officehq-tanstack-officefloor", "just-solve", {c: 100 + c for c in range(1, 11)})
    b = _rows("officehq-tanstack-spring", "just-solve", {c: 100 + 5 * c for c in range(1, 11)})
    x = _rows("officehq-angular-spring", "just-solve", {c: 100 + c for c in range(1, 11)})
    md = "\n".join(cons.run_markdown({"just-solve": a}))
    assert "`total_cc`" in md and "`halstead_volume`" not in md   # absent column: omitted, not 0
    rows = a + b + x
    om = cons.overview_markdown(rows, overview.series_labels(rows), overview.pairs(rows))
    text = "\n".join(om)
    assert "#### backend: tanstack-spring / tanstack-officefloor" in text
    # angular-spring vs tanstack-officefloor varies three things: never given a ratio.
    assert "angular-spring / tanstack-officefloor" not in text


def test_chain_means_never_merge_two_runs_chains():
    # Chains are numbered per run: run r's chain 1 and run q's chain 1 are two chains, not one.
    a = _rows("s", "just-solve", {1: 10, 2: 20})
    b = [{**r, "run_id": "q"} for r in _rows("s", "just-solve", {1: 40})]
    assert cons.chain_means(a + b, "backend_total_cc") == {"r/1": 10.0, "r/2": 20.0, "q/1": 40.0}
    unlabelled = [{**r, "phase": ""} for r in a + b]
    assert cons.chain_means(unlabelled, "backend_total_cc") == {"r/1": 10.0, "r/2": 20.0, "q/1": 40.0}


def test_contrasts_use_one_run_per_arm_not_a_pool():
    # An arm with a ten-chain run and a one-chain pilot: the contrast must read the ten-chain run
    # alone. Pooled, the pilot's far-off chain 1 merged into chain 1 and moved both level and R.
    from . import overview
    a = _rows("officehq-tanstack-officefloor", "just-solve", {c: 100 + c for c in range(1, 11)})
    b = _rows("officehq-tanstack-spring", "just-solve", {c: 100 + 5 * c for c in range(1, 11)})
    pilot = [{**r, "run_id": "p"} for r in _rows("officehq-tanstack-spring", "just-solve", {1: 900})]
    rows = a + b + pilot
    chosen = overview.contrast_runs(rows)
    cell = ("officehq-tanstack-spring", "m", "just-solve")
    assert chosen[cell]["run"] == "r" and chosen[cell]["others"] == ["p"], chosen[cell]
    crow = overview.contrast_rows(rows, chosen)
    assert not any(r["run_id"] == "p" for r in crow)
    clean = "\n".join(cons.overview_markdown(a + b, overview.series_labels(a + b), overview.pairs(a + b)))
    fixed = "\n".join(cons.overview_markdown(rows, overview.series_labels(rows), overview.pairs(crow),
                                             cell_rows=crow))
    pick = lambda t: [ln for ln in t.splitlines() if ln.startswith("| amount | `total_cc` | chain")]
    assert pick(fixed) == pick(clean), (pick(fixed), pick(clean))
    # --arm-run picks the pilot instead, and a run the arm does not hold is refused.
    assert overview.contrast_runs(rows, {"tanstack-spring": "p"})[cell]["run"] == "p"
    try:
        overview.contrast_runs(rows, {"tanstack-spring": "nope"})
        raise AssertionError("an unknown --arm-run must be refused")
    except SystemExit:
        pass


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"OK — {len(tests)} tests passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
