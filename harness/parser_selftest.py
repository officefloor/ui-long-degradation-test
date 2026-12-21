# ---------------------------------------------------------------------------
# VENDORED from officefloor/spring-petclinic-rest-long-degradation-test
#   harness/parser_selftest.py  (vendored 2026-10-10)
#
# LOCAL CHANGES (port back — the originals have the same gaps):
#   * `require()` and `main()` resolved the gate CLI from config's
#     `impact_gate.cmd` ONLY and returned {} when it was unset. config.yaml
#     leaves it commented out and relies on impact_gate.default_cmd(), so the
#     gate probe silently never ran: run 202610100208 recorded
#     `parser_probe: null` for all 250 checkpoints. Both now resolve via
#     impact_gate._cmd(cfg), which falls back to default_cmd().
#   * `check_gate` adapted to this repo's impact_gate.score(worktree, layer,
#     cfg, timeout) signature (the sibling's takes cmd/percentiles directly).
# ---------------------------------------------------------------------------
"""Fail-closed Java-parser self-test for both measurement stacks.

WHY THIS EXISTS. lizard 1.24.0 regressed its Java state machine: a *bare*
annotation immediately followed by a *parenthesised* annotation at class level
(``@Entity`` then ``@Table(name = "owners")``) loses the second ``@`` in
``JavaStates._state_post_decorator`` — it returns to ``_state_global`` without
re-dispatching the token — and the class declaration is then consumed as if it
were a method body. The file yields ZERO functions. Nothing errors; the file is
simply not there any more.

WHAT THAT COSTS. Every structural metric is function-based, so an unparsable file
silently reads as "no complexity, no change". In the sibling arm this hid 11% of
the arm's impact mass and let 6 of 78 changes that should have failed the gate
pass instead — and it did so ASYMMETRICALLY between arms, biasing exactly the
claim the run exists to test.

TWO STACKS, CHECKED SEPARATELY. They are two different installs and can drift:

  * this harness's in-process lizard  -> every metric in ``metrics.py``/``analyze``;
  * the ``impact-gate`` CLI's own venv -> every verdict of the ``gated`` condition.
    A gate graded against a baseline measured by a *different* parser is not
    comparing like with like, so both stacks must agree.

The check is a change of exactly the failing shape — a method added to an
annotated entity class — asserted end to end: the parser must see the new method,
and the gate must score that change above zero. Fails CLOSED, like the Landlock
self-check: a silently blind measure is worse than no run at all.

TYPESCRIPT, SAME FAILURE CLASS. lizard's TypeScript reader (1.23.0 and 1.24.1 alike) loses functions the
same silent way, from shapes that are idiomatic Angular/TSX (``_TS_CASES``): a class field
initialised by a call taking a function (``x = computed(() => …)``) hides every method
after it in the class; a regex holding a quote, a nested template literal, or a regex
holding a backtick desynchronises the tokeniser for the rest of the file. In run
202610271-as it hid 16–64% of the Angular front end's complexity per chain. The harness
therefore parses TypeScript with the TypeScript compiler (``harness.tsparse``), and
``check_typescript`` asserts that parser sees every case — lizard is probed alongside, for
the record only, so the report shows whether it is still blind.

Run standalone:

    .venv/bin/python -m harness.parser_selftest --config config.yaml

Exit codes: 0 = PASS, 1 = FAIL (a parser is blind — do NOT run the experiment).
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile

import lizard

from . import impact_gate, tsparse

# The canonical failing shape: a bare annotation, then a parenthesised one, on a
# class that owns real method bodies.
_BEFORE = """package fixture;

import jakarta.persistence.*;

@Entity
@Table(name = "owners")
public class Fixture {

    @Column(name = "email")
    private String email;

    public String getEmail() {
        return this.email;
    }
}
"""

# ...and the change under test: a method accreted onto that class.
_AFTER = """package fixture;

import jakarta.persistence.*;

@Entity
@Table(name = "owners")
public class Fixture {

    @Column(name = "email")
    private String email;

    public String getEmail() {
        return this.email;
    }

    @PrePersist
    void normalise() {
        if (this.email != null) {
            this.email = this.email.toLowerCase();
        }
    }
}
"""

_FIXTURE_PATH = "src/main/java/fixture/Fixture.java"
_EXPECTED = {"Fixture::getEmail", "Fixture::normalise"}

# The fixture is Java, so the probe scores it as the BACKEND layer. Declared here
# rather than taken from the run's config: the point is to test the parser against
# a known shape, not against whatever roots the stack under test happens to use.
_PROBE_CFG = {"app": {"source_globs": {"backend": ["src/main/java/**/*.java"]}},
              "impact_gate": {"block_percentile": 99, "warn_percentile": 95}}


# TypeScript shapes lizard (1.23.0 and 1.24.1 alike) silently mis-parses. Each case is (label, source, the
# functions that MUST be seen). `after` is the canary: in every case lizard loses it.
_TS_TAIL = "  after(n: number): number {\n    if (n > 1) { return 1; }\n    return n;\n  }\n}\n"
_TS_CASES = [
    ("class field = call(arrow) hides later methods",
     "export class C {\n  readonly a = signal(0);\n"
     "  readonly c = computed(() => {\n    if (this.a() > 1) { return 1; }\n    return 2;\n  });\n"
     + _TS_TAIL, {"c", "after"}),
    ("arrow type inside a generic argument",
     "export class C {\n  readonly saved = input<() => Promise<void>>(() => Promise.resolve());\n"
     + _TS_TAIL, {"saved", "after"}),
    ("effect() field",
     "export class C {\n  private e = effect(() => { if (this.x) { this.y = 1; } });\n"
     + _TS_TAIL, {"e", "after"}),
    ("regex literal holding a quote",
     "function csvField(v: string): string {\n"
     "  return /[\",\\r\\n]/.test(v) ? `\"${v.replace(/\"/g, '\"\"')}\"` : v;\n}\n"
     "export class C {\n" + _TS_TAIL, {"csvField", "after"}),
    ("nested template literal",
     "function label(v: string): string { return `${`a${v}`}`; }\nexport class C {\n" + _TS_TAIL,
     {"label", "after"}),
    ("regex literal holding a backtick",
     "function tick(v: string): boolean { return /`/.test(v); }\nexport class C {\n" + _TS_TAIL,
     {"tick", "after"}),
]


def check_typescript() -> dict:
    """The harness's TypeScript parser (harness.tsparse) on every `_TS_CASES` shape. lizard's
    result is recorded alongside, for the record: it is not what the metrics use."""
    cases, ok = [], True
    try:
        version = tsparse.typescript_version()
        for label, src, want in _TS_CASES:
            seen = {f.name for f in tsparse.analyze_source_code("fixture.ts", src).function_list}
            liz = {f.name for f in lizard.analyze_file.analyze_source_code("fixture.ts", src).function_list}
            cases.append({"case": label, "ok": want <= seen, "missing": sorted(want - seen),
                          "lizard_missing": sorted(want - liz)})
            ok = ok and want <= seen
    except tsparse.TsParserUnavailable as e:
        return {"stack": "harness typescript", "version": "", "ok": False, "error": str(e), "cases": []}
    return {"stack": "harness typescript", "version": version, "ok": ok, "cases": cases}


# Svelte shapes (the control stack, docs/PLAN.md §2.3). lizard has no Svelte reader, so each of these is
# blind or wrong under it; the harness reads .svelte with the Svelte compiler plus TypeScript
# (harness/ts_functions.js). Each case is (label, source, {function name: the complexity it MUST have}).
# The file is `Fixture.svelte`, so the component function is `Fixture`.
_SVELTE_CASES = [
    ("template branches count toward the component",
     '<script lang="ts">\n  let { n }: { n: number } = $props();\n</script>\n\n'
     "{#if n > 1}\n  <p>a</p>\n{:else if n}\n  <p>b</p>\n{/if}\n"
     "{#each [1, 2] as v}\n  <i>{v > 1 ? v : 0}</i>\n{/each}\n",
     {"Fixture": 5}),
    ("an inline handler is its own function",
     "<button onclick={() => { if (n) { go(); } }}>go</button>\n",
     {"Fixture": 1, "(anonymous)": 2}),
    ("a snippet is its own function",
     "{#snippet row(r)}\n  <b>{r > 1 ? 'a' : 'b'}</b>\n{/snippet}\n{@render row(1)}\n",
     {"row": 2, "Fixture": 1}),
    ("script functions read by TypeScript, after a regex holding a quote",
     '<script lang="ts">\n  const q = /["]/.test(s) ? 1 : 2;\n'
     "  function after(n: number): number {\n    if (n > 1) { return 1; }\n    return n;\n  }\n"
     "</script>\n<p>{after(q)}</p>\n",
     {"after": 2, "Fixture": 2}),
    ("a module script's top level is not the component's",
     "<script module>\n  export const K = Math.random() > 0.5 ? 2 : 3;\n</script>\n<p>{K}</p>\n",
     {"Fixture": 1}),
]


def check_svelte() -> dict:
    """The harness's Svelte reading (harness.tsparse) on every `_SVELTE_CASES` shape. lizard's result
    is recorded alongside, for the record."""
    cases, ok = [], True
    try:
        version = tsparse.svelte_version()
        for label, src, want in _SVELTE_CASES:
            seen = {}
            for f in tsparse.analyze_source_code("src/Fixture.svelte", src).function_list:
                seen.setdefault(f.name, int(f.cyclomatic_complexity))
            try:
                liz = {f.name: int(f.cyclomatic_complexity) for f in
                       lizard.analyze_file.analyze_source_code("src/Fixture.svelte", src).function_list}
            except Exception:                                       # noqa: BLE001 - record only
                liz = {}
            wrong = {n: seen.get(n) for n, cc in want.items() if seen.get(n) != cc}
            cases.append({"case": label, "ok": not wrong, "wrong": wrong, "want": want,
                          "lizard_wrong": {n: liz.get(n) for n, cc in want.items() if liz.get(n) != cc}})
            ok = ok and not wrong
    except tsparse.TsParserUnavailable as e:
        return {"stack": "harness svelte", "version": "", "ok": False, "error": str(e), "cases": []}
    except RuntimeError as e:
        return {"stack": "harness svelte", "version": "", "ok": False, "error": str(e), "cases": []}
    return {"stack": "harness svelte", "version": version, "ok": ok and bool(version), "cases": cases,
            **({} if version else {"error": "the Svelte compiler reported no version"})}


# Java records (2026-12-22). lizard 1.23.0 drops EVERY function of a record that has a method returning
# the record's own type; harness.tsparse reads records as classes (java_records_as_classes). Each case is
# (label, source, {method name: start line}); the start lines pin that the rewrite moves no line. Names
# are compared without their class (lizard names a method after a nested class closed above it, `Pair::n`
# for Outer's `n`, records or not: its quirk, not the rewrite's).
_RECORD_CASES = [
    ("record with a method returning its own type",
     "public record Person(long id,\n        java.util.List<String> tags) {\n"
     "    public Person with(String tag) {\n        return new Person(id, tags);\n    }\n"
     "    public boolean tagged() { return !tags.isEmpty(); }\n}\n",
     {"with": 3, "tagged": 6}),
    ("record with a static factory and an annotated component",
     "record Range(@Min(0) int from, int to) {\n"
     "    static Range of(int a, int b) { return new Range(Math.min(a, b), Math.max(a, b)); }\n"
     "    int size() { return to - from; }\n}\n",
     {"of": 2, "size": 3}),
    ("a generic record nested in a class",
     "class Outer {\n    record Pair<A, B>(A a, B b) {\n"
     "        Pair<B, A> swap() { return new Pair<>(b, a); }\n    }\n"
     "    int n() { return 1; }\n}\n",
     {"swap": 3, "n": 5}),
]


def check_java_records() -> dict:
    """The harness's Java parse (harness.tsparse) on every `_RECORD_CASES` shape; lizard's own result
    alongside, for the record."""
    cases, ok = [], True
    for label, src, want in _RECORD_CASES:
        seen = {f.name.split("::")[-1]: int(f.start_line) for f in
                tsparse.analyze_source_code("src/main/java/fixture/R.java", src).function_list}
        liz = {f.name.split("::")[-1] for f in
               lizard.analyze_file.analyze_source_code("src/main/java/fixture/R.java", src).function_list}
        wrong = {n: seen.get(n) for n, ln in want.items() if seen.get(n) != ln}
        cases.append({"case": label, "ok": not wrong, "wrong": wrong, "want": want,
                      "lizard_missing": sorted(set(want) - liz)})
        ok = ok and not wrong
    return {"stack": "harness java records", "version": tsparse.JAVA_PARSE, "ok": ok, "cases": cases}


class ParserBlind(RuntimeError):
    """A parser cannot see functions it must see. The experiment cannot be
    measured with it (a hard, fail-closed error)."""


def _lizard_version() -> str:
    return str(getattr(lizard, "version", "") or getattr(lizard, "__version__", ""))


def check_lizard() -> dict:
    """The harness's OWN in-process lizard, the way metrics.py/analyze call it (harness.tsparse)."""
    names = {f.name for f in
             tsparse.analyze_source_code(_FIXTURE_PATH, _AFTER).function_list}
    return {"stack": "harness lizard", "version": _lizard_version(),
            "units_seen": sorted(names), "ok": _EXPECTED <= names}


def _git(repo: str, *args: str) -> None:
    subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True)


def check_gate(cmd: list[str], timeout: int = 120) -> dict:
    """The `impact-gate` CLI's stack, end to end: build a throwaway repo whose HEAD
    holds the annotated class, stage the added method, and score it. A healthy gate
    returns impact > 0 and names the new unit; a blind one returns 0 (and would
    therefore pass every such change no matter how large)."""
    tmp = tempfile.mkdtemp(prefix="pe-parser-selftest-")
    try:
        os.makedirs(os.path.join(tmp, os.path.dirname(_FIXTURE_PATH)), exist_ok=True)
        path = os.path.join(tmp, _FIXTURE_PATH)
        _git(tmp, "init", "-q")
        with open(path, "w") as fh:
            fh.write(_BEFORE)
        _git(tmp, "add", "-A")
        _git(tmp, "-c", "user.email=selftest@ui-evolve", "-c", "user.name=selftest",
             "commit", "-q", "-m", "fixture base")
        with open(path, "w") as fh:
            fh.write(_AFTER)
        _git(tmp, "add", "-A")
        # No baseline / no curve prior: this asks only "is the change visible at all",
        # never "how does it grade" — thresholds are irrelevant here.
        cfg = {**_PROBE_CFG, "impact_gate": {**_PROBE_CFG["impact_gate"], "cmd": list(cmd)}}
        ig = impact_gate.score(tmp, "backend", cfg, timeout=timeout)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    units = [u.get("name") for u in (ig.get("top_units") or [])]
    impact = ig.get("impact") or 0
    return {"stack": "impact-gate CLI", "cmd": list(cmd),
            "lizard_version": gate_lizard_version(cmd),
            "impact": impact, "units_seen": units,
            "ok": impact > 0 and any(u == "Fixture::normalise" for u in units)}


def gate_lizard_version(cmd: list[str]) -> str:
    """Best-effort: the lizard version inside the gate CLI's own environment. Empty
    when the CLI is not a venv script (the probe in `check_gate` is the authoritative
    signal either way — it tests behaviour, not a version string)."""
    exe = cmd[0] if cmd else ""
    if os.sep not in exe:
        return ""
    py = os.path.join(os.path.dirname(os.path.abspath(exe)), "python")
    if not os.path.exists(py):
        return ""
    try:
        out = subprocess.run(
            [py, "-c", "import lizard; print(getattr(lizard,'version','') or "
                       "getattr(lizard,'__version__',''))"],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out.stdout.strip()


_ADVICE = (
    "A Java parser in this run is blind to annotated classes (the lizard 1.24.0 "
    "@Entity/@Table regression). Pin the SAME lizard in BOTH stacks — this harness's "
    ".venv (requirements.txt pins it) and the impact-gate CLI's own venv:\n"
    "    ./.venv/bin/pip install 'lizard==1.23.0'\n"
    "    <impact-gate venv>/bin/pip install 'lizard==1.23.0'\n"
    "then re-run:  .venv/bin/python -m harness.parser_selftest --config config.yaml"
)


def _ts_failure(probe: dict) -> str:
    if probe.get("error"):
        return f"the TypeScript parser is unavailable: {probe['error']}"
    bad = "; ".join(f"{c['case']} (missing {c['missing']})" for c in probe["cases"] if not c["ok"])
    return (f"the harness TypeScript parser (typescript {probe['version'] or '?'}) cannot see "
            f"functions it must: {bad} — every front-end metric would undercount such files.")


def _svelte_failure(probe: dict) -> str:
    if probe.get("error"):
        return f"the Svelte parser is unavailable: {probe['error']}"
    bad = "; ".join(f"{c['case']} (want {c['want']}, saw {c['wrong']})" for c in probe["cases"] if not c["ok"])
    return (f"the harness Svelte reading (svelte {probe['version'] or '?'}) gets these wrong: {bad} — "
            f"every front-end metric of a Svelte stack would misread such files.")


def require(cfg: dict, gated: bool) -> dict:
    """Fail-closed preflight for run_experiment. Checks the harness parser always, and
    the gate's parser when a gated condition is active. Returns the gate probe (for
    provenance) or {}. Raises ParserBlind when a parser is blind, or ImpactGateError
    when the gate CLI cannot be run at all — both are reasons not to start a run."""
    harness = check_lizard()
    if not harness["ok"]:
        raise ParserBlind(
            f"harness lizard {harness['version']} does not see "
            f"{sorted(_EXPECTED - set(harness['units_seen']))} in an @Entity/@Table "
            f"class — every structural metric would read 0 for such files.\n{_ADVICE}")
    rec_probe = check_java_records()
    if not rec_probe["ok"]:
        raise ParserBlind("the harness's Java parse misses functions of a record: "
                          + "; ".join(f"{c['case']}: want {c['want']} saw {c['wrong']}"
                                      for c in rec_probe["cases"] if not c["ok"]))
    ts_probe = check_typescript()
    if not ts_probe["ok"]:
        raise ParserBlind(_ts_failure(ts_probe))
    sv_probe = check_svelte()
    if not sv_probe["ok"]:
        raise ParserBlind(_svelte_failure(sv_probe))
    if not gated:
        return {}
    # Resolve the SAME way score() does: config's cmd wins, else default_cmd(). The
    # sibling read config only and returned {} when it was unset, which is why the
    # probe never ran in a run that relies on the default.
    cmd = impact_gate._cmd(cfg)
    gate = check_gate(cmd)
    if not gate["ok"]:
        raise ParserBlind(
            f"the impact-gate CLI ({' '.join(cmd)}) scored a method added to an "
            f"@Entity/@Table class as impact {gate['impact']} — it cannot see the "
            f"change, so no such change could ever fail the gate "
            f"(gate lizard {gate['lizard_version'] or 'unknown'}, harness lizard "
            f"{harness['version']}).\n{_ADVICE}")
    if gate["lizard_version"] and gate["lizard_version"] != harness["version"]:
        # Not fatal (both stacks see the fixture), but the gate is graded against a
        # baseline built by the harness stack, so a mismatch is worth stating aloud.
        print(f"  WARNING: gate lizard {gate['lizard_version']} != harness lizard "
              f"{harness['version']}; the gate and its baseline are measured by "
              f"different parsers.", flush=True)
    return gate


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", help="config.yaml — also probes the impact-gate CLI")
    args = ap.parse_args()

    print("Java parser self-test (annotated-class visibility)\n")
    harness = check_lizard()
    print(f"  [{'PASS' if harness['ok'] else 'FAIL'}] harness lizard "
          f"{harness['version']}: saw {harness['units_seen'] or 'NOTHING'}")
    ok = harness["ok"]

    print("\nJava record self-test (lizard 1.23.0 drops a record whose method returns the record)\n")
    rec_probe = check_java_records()
    for c in rec_probe["cases"]:
        liz = f"lizard misses {c['lizard_missing']}" if c["lizard_missing"] else "lizard ok"
        print(f"  [{'PASS' if c['ok'] else 'FAIL'}] {c['case']:<56} "
              f"{'' if c['ok'] else 'want ' + str(c['want']) + ' saw ' + str(c['wrong']) + '  '}({liz})")
    ok = ok and rec_probe["ok"]

    print("\nTypeScript parser self-test (shapes lizard 1.23.0 and 1.24.1 drop functions on)\n")
    ts_probe = check_typescript()
    if ts_probe.get("error"):
        print(f"  [FAIL] {ts_probe['error']}")
    for c in ts_probe["cases"]:
        liz = f"lizard misses {c['lizard_missing']}" if c["lizard_missing"] else "lizard ok"
        print(f"  [{'PASS' if c['ok'] else 'FAIL'}] {c['case']:<48} "
              f"{'' if c['ok'] else 'missing ' + str(c['missing']) + '  '}({liz})")
    ok = ok and ts_probe["ok"]

    print("\nSvelte parser self-test (template and scripts, which lizard cannot read)\n")
    sv_probe = check_svelte()
    if sv_probe.get("error"):
        print(f"  [FAIL] {sv_probe['error']}")
    for c in sv_probe["cases"]:
        liz = f"lizard reads {c['lizard_wrong']}" if c["lizard_wrong"] else "lizard ok"
        print(f"  [{'PASS' if c['ok'] else 'FAIL'}] {c['case']:<66} "
              f"{'' if c['ok'] else 'want ' + str(c['want']) + ' saw ' + str(c['wrong']) + '  '}({liz})")
    ok = ok and sv_probe["ok"]

    if args.config:
        import yaml
        with open(args.config) as fh:
            cfg = yaml.safe_load(fh) or {}
        cmd = impact_gate._cmd(cfg)
        try:
            gate = check_gate(cmd)
        except impact_gate.ImpactGateError as e:
            print(f"  [SKIP] impact-gate CLI not runnable: {e}")
        else:
            print(f"  [{'PASS' if gate['ok'] else 'FAIL'}] impact-gate CLI "
                  f"({' '.join(cmd)}, lizard {gate['lizard_version'] or 'unknown'}): "
                  f"impact {gate['impact']}, saw {gate['units_seen'] or 'NOTHING'}")
            ok = ok and gate["ok"]
            if gate["ok"] and gate["lizard_version"] \
                    and gate["lizard_version"] != harness["version"]:
                print(f"  [WARN] gate lizard {gate['lizard_version']} != harness "
                      f"lizard {harness['version']} — gate and baseline are measured "
                      f"by different parsers.")
    if not ok:
        print("\n" + _ADVICE)
    print(f"\n{'OK — the Java, TypeScript and Svelte parsers see every probed shape.' if ok else 'FAIL — a parser is blind.'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
