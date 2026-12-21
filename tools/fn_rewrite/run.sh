#!/usr/bin/env bash
# What the re-edited settled lines were (edits inside kept functions, in-place rewrites, replaced
# functions, comments, declarations, imports): measure every final-phase checkpoint, then report.
# Pure derive, read-only on the stack repos; output goes to results/fn_rewrite/ (gitignored).
#   tools/fn_rewrite/run.sh [<stack-repo>:<run_id> ...]   (default: Runs A, B and C)
#   PHASE=all JOBS=3 tools/fn_rewrite/run.sh ...
set -euo pipefail
cd "$(dirname "$0")/../.."
MAIN="$(git rev-parse --path-format=absolute --git-common-dir)/.."
PY="${PY:-$MAIN/.venv/bin/python}"
OUT="${OUT:-$MAIN/results/fn_rewrite}"
targets=("$@")
[ ${#targets[@]} -gt 0 ] || targets=(
  ~/officehq-tanstack-officefloor:202610271-to ~/officehq-tanstack-spring:202611221-ts
  ~/officehq-angular-officefloor:202611221-ao ~/officehq-angular-spring:202610271-as
  ~/officehq-svelte-javalin:202612111-sj)
"$PY" -I tools/fn_rewrite/selftest.py
nice -n 19 "$PY" -I tools/fn_rewrite/measure.py --out "$OUT" --phase "${PHASE:-late}" --jobs "${JOBS:-3}" "${targets[@]}"
"$PY" -I tools/fn_rewrite/javarecords.py --csv "$OUT/javarecords_chains.csv" "${targets[@]}" > "$OUT/javarecords.md"
"$PY" -I tools/fn_rewrite/report.py "$OUT" --results "$MAIN/results" --out "$OUT/report.md" >/dev/null
echo "wrote $OUT/report.md and $OUT/javarecords.md"
