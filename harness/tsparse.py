"""The harness's one function parser: TypeScript via the TypeScript compiler, everything else via lizard.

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

There is NO fallback to lizard for TypeScript: a missing node or typescript raises
`TsParserUnavailable`. Mixing the two parsers inside one run would make its numbers
incomparable with themselves, which is worse than not running.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
from types import SimpleNamespace

import lizard

HERE = os.path.dirname(os.path.abspath(__file__))
WORKER = os.path.join(HERE, "ts_functions.js")
TS_MODULE = os.path.join(os.path.dirname(HERE), "tools", "node_modules", "typescript")
TS_EXTS = frozenset({"ts", "tsx", "mts", "cts"})


class TsParserUnavailable(RuntimeError):
    """node or the pinned typescript is missing: TypeScript cannot be measured."""


def is_typescript(path: str) -> bool:
    return path.rsplit(".", 1)[-1].lower() in TS_EXTS if "." in path else False


def supported_exts() -> frozenset:
    """Every extension this parser can see inside (lizard's languages plus TypeScript's)."""
    return frozenset(e.lower() for lang in lizard.languages()
                     for e in (getattr(lang, "ext", None) or [])) | TS_EXTS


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
                                          env={**os.environ, "TS_MODULE": TS_MODULE})
        except FileNotFoundError as e:
            raise TsParserUnavailable("node is not on PATH — TypeScript cannot be measured") from e
        self._pid = os.getpid()

    def analyse(self, path: str, code: str) -> list:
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


def analyze_source_code(path: str, code: str):
    """lizard.analyze_file.analyze_source_code, with TypeScript routed to the TS compiler.
    Returns an object with `.function_list`, like lizard's FileInformation."""
    if is_typescript(path):
        return SimpleNamespace(filename=path, function_list=_worker.analyse(path, code))
    return lizard.analyze_file.analyze_source_code(path, code)


def analyze_file(path: str):
    """lizard.analyze_file, with TypeScript routed to the TS compiler."""
    if is_typescript(path):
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
