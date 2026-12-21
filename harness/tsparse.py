"""The harness's one function parser: TypeScript via the TypeScript compiler, Svelte via the Svelte
compiler plus TypeScript, everything else via lizard.

WHY. lizard's TypeScript reader (1.23.0 and 1.24.1 alike) loses functions without any error, and it does so
unevenly between chains, because whether it fails depends on how the code happens to be written:

  * a class field initialised by a call that takes a function — `x = computed(() => …)`,
    `effect(() => …)`, `input<…>(() => …)` — makes it drop EVERY method declared after the
    field in that class;
  * a regex literal holding a quote (`/["]/`) followed by that quote later on the line, a
    nested template literal (`${`…`}`), or a regex holding a backtick, desynchronises the
    tokeniser and it loses the rest of the file.

Against the TypeScript AST, run 202610271-as's Angular front end measured 36–84% of its real
cyclomatic complexity per chain (CV across chains 0.28 instead of 0.12), and 202610271-to's
TSX 82–97%. `parser_selftest.check_typescript` pins each failing shape.

So `.ts`/`.tsx` (and `.mts`/`.cts`) go to `harness/ts_functions.js`, the TypeScript compiler
pinned in tools/package.json, run as one long-lived worker per process. Its functions come back
in lizard's shape (name, long_name, cyclomatic_complexity, nloc, start_line, end_line), so the
callers do not change. Java and every other language stay on lizard.

`.svelte` goes to the same worker (added 2026-12-11 for the control stack, docs/PLAN.md §2.3). lizard has
no Svelte reader: it sees the `<script>` function bodies with its faulty TS tokeniser and nothing of the
template, so a Svelte front end would read far simpler than the same component in TSX. The worker parses
the file with the Svelte compiler pinned in tools/package.json, reads the scripts with TypeScript, and
counts the template toward a component function named after the file, the way a TSX component owns its
JSX (the model is stated in ts_functions.js). No .svelte file was in runs A or B, so their numbers do not
move.

Java stays on lizard, but through `java_records_as_classes` (added 2026-12-22): lizard 1.23.0 loses EVERY
function of a Java record that declares a method returning the record's own type (`public Person
with(...)`, `static Range of(...)`) and reads the file as having none, without an error. A compact
constructor (`public R { ... }`) is dropped too. Records are how both backends of runs A/B write their
DTOs and much of their domain, unevenly: at the chains' last checkpoints it hid ~150 cyclomatic
complexity per chain of tanstack-officefloor's backend and ~500 of tanstack-spring's
(tools/fn_rewrite/javarecords.py). The rewrite turns each `record Name(components)` header into
`class Name` with the components blanked, every newline kept, so lizard reads the body as a class's
and every function keeps its real line numbers. Numbers computed before this (records.concat.csv of
any run analysed before 2026-12-22) under-read Java records; `capture.tool_versions` records
`java_parse` so the two can be told apart. `parser_selftest.check_java_records` pins the shape.

There is NO fallback to lizard for TypeScript: a missing node or typescript raises
`TsParserUnavailable`. Mixing the two parsers inside one run would make its numbers
incomparable with themselves, which is worse than not running.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from types import SimpleNamespace

import lizard

HERE = os.path.dirname(os.path.abspath(__file__))
WORKER = os.path.join(HERE, "ts_functions.js")
TS_MODULE = os.path.join(os.path.dirname(HERE), "tools", "node_modules", "typescript")
SVELTE_MODULE = os.path.join(os.path.dirname(HERE), "tools", "node_modules", "svelte", "compiler")
TS_EXTS = frozenset({"ts", "tsx", "mts", "cts"})
SVELTE_EXTS = frozenset({"svelte"})
WORKER_EXTS = TS_EXTS | SVELTE_EXTS


class TsParserUnavailable(RuntimeError):
    """node or the pinned typescript is missing: TypeScript cannot be measured."""


def is_typescript(path: str) -> bool:
    return path.rsplit(".", 1)[-1].lower() in TS_EXTS if "." in path else False


def is_svelte(path: str) -> bool:
    return path.rsplit(".", 1)[-1].lower() in SVELTE_EXTS if "." in path else False


def _worker_parsed(path: str) -> bool:
    return is_typescript(path) or is_svelte(path)


def supported_exts() -> frozenset:
    """Every extension this parser can see inside (lizard's languages plus TypeScript's)."""
    return frozenset(e.lower() for lang in lizard.languages()
                     for e in (getattr(lang, "ext", None) or [])) | WORKER_EXTS


class _Worker:
    """One `node ts_functions.js` per process (re-spawned after a fork), serialised by a lock."""

    def __init__(self):
        self._lock = threading.Lock()
        self._proc = None
        self._pid = None

    def _start(self):
        if not os.path.isdir(TS_MODULE):
            raise TsParserUnavailable(
                f"typescript is not installed at {TS_MODULE} — run "
                f"`npm --prefix tools ci` (./setup.sh does).")
        try:
            self._proc = subprocess.Popen(["node", WORKER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          text=True, bufsize=1,
                                          env={**os.environ, "TS_MODULE": TS_MODULE,
                                               "SVELTE_MODULE": SVELTE_MODULE})
        except FileNotFoundError as e:
            raise TsParserUnavailable("node is not on PATH — TypeScript cannot be measured") from e
        self._pid = os.getpid()

    def analyse(self, path: str, code: str) -> list:
        # A missing compiler must not read as a file that failed to parse: callers skip those.
        if is_svelte(path) and not os.path.exists(SVELTE_MODULE + ".js") and not os.path.isdir(SVELTE_MODULE):
            raise TsParserUnavailable(
                f"svelte is not installed at {SVELTE_MODULE} — run `npm --prefix tools ci` (./setup.sh does).")
        with self._lock:
            if self._proc is None or self._pid != os.getpid() or self._proc.poll() is not None:
                self._start()
            self._proc.stdin.write(json.dumps({"path": path, "code": code}) + "\n")
            self._proc.stdin.flush()
            line = self._proc.stdout.readline()
        if not line:
            self._proc = None
            raise RuntimeError(f"TypeScript worker died parsing {path}")
        res = json.loads(line)
        if "error" in res:
            raise RuntimeError(f"TypeScript worker failed on {path}: {res['error']}")
        return [SimpleNamespace(**f) for f in res["functions"]]


_worker = _Worker()


JAVA_PARSE = "lizard, records read as classes"
_RECORD = re.compile(r"\brecord\s+(\w+)\s*(<[^>{]*>)?\s*\(")


def is_java(path: str) -> bool:
    return path.lower().endswith(".java")


def java_records_as_classes(code: str) -> str:
    """Each `record Name<T>(components)` header as `class Name<T>`, the components blanked to spaces
    with their newlines kept, so lizard parses the record's body and line numbers do not move. A
    parenthesis inside a component (an annotation's arguments) is balanced over. Everything else in
    the file is untouched; a source with no record comes back as it was."""
    if "record" not in code:
        return code
    out, pos = [], 0
    for m in _RECORD.finditer(code):
        if m.start() < pos:
            continue
        depth, i = 1, m.end()
        while i < len(code) and depth:
            depth += {"(": 1, ")": -1}.get(code[i], 0)
            i += 1
        out.append(code[pos:m.start()])
        out.append(f"class {m.group(1)}{m.group(2) or ''} " + re.sub(r"[^\n]", " ", code[m.end():i]) + " ")
        pos = i
    out.append(code[pos:])
    return "".join(out)


def analyze_source_code(path: str, code: str):
    """lizard.analyze_file.analyze_source_code, with TypeScript and Svelte routed to the worker and
    Java records read as classes. Returns an object with `.function_list`, like lizard's FileInformation."""
    if _worker_parsed(path):
        return SimpleNamespace(filename=path, function_list=_worker.analyse(path, code))
    if is_java(path):
        code = java_records_as_classes(code)
    return lizard.analyze_file.analyze_source_code(path, code)


def analyze_file(path: str):
    """lizard.analyze_file, with TypeScript and Svelte routed to the worker and Java records read as
    classes."""
    if _worker_parsed(path) or is_java(path):
        with open(path, encoding="utf-8", errors="replace") as fh:
            return analyze_source_code(path, fh.read())
    return lizard.analyze_file(path)


def typescript_version() -> str:
    """The pinned TypeScript's version, or '' when it is not installed."""
    try:
        return subprocess.run(["node", WORKER, "--version"], capture_output=True, text=True, timeout=30,
                              env={**os.environ, "TS_MODULE": TS_MODULE}).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def svelte_version() -> str:
    """The pinned Svelte compiler's version, or '' when it is not installed."""
    try:
        return subprocess.run(["node", WORKER, "--svelte-version"], capture_output=True, text=True, timeout=30,
                              env={**os.environ, "TS_MODULE": TS_MODULE, "SVELTE_MODULE": SVELTE_MODULE}
                              ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""
