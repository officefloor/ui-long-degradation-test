#!/usr/bin/env bash
# Classify each chain's final full-suite failures across the stacks (never-passes / cross-stack /
# stack-specific, plus flip-flop and timeout flags) and re-score strict pass without the suspects.
# Read-only on the stack repos; output goes to results/failure_class/ (gitignored).
#   tools/failure_class/run.sh [<stack-repo>:<run_id> ...]   (default: Runs A, B and C)
set -euo pipefail
cd "$(dirname "$0")/../.."
MAIN="$(git rev-parse --path-format=absolute --git-common-dir)/.."
PY="${PY:-$MAIN/.venv/bin/python}"
OUT="${OUT:-$MAIN/results/failure_class}"
targets=("$@")
[ ${#targets[@]} -gt 0 ] || targets=(
  ~/officehq-angular-spring:202610271-as ~/officehq-tanstack-officefloor:202610271-to
  ~/officehq-angular-officefloor:202611221-ao ~/officehq-tanstack-spring:202611221-ts
  ~/officehq-svelte-javalin:202612111-sj)
"$PY" -I tools/failure_class/selftest.py
nice -n 19 "$PY" -I tools/failure_class/classify.py --out "$OUT" \
  --deferred "$MAIN/results/requeue-fullsuites/fullsuites.json" "${targets[@]}"
echo "wrote $OUT/report.md"
