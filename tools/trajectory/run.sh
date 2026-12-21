#!/usr/bin/env bash
# Late-chain trajectory test (exploratory): does concentration grow, and do the AI's outcomes
# worsen late in the chain faster in the less additive arm? Reads results/<run>/analysis
# (run harness.analyze first); writes results/trajectory/ (gitignored).
#   tools/trajectory/run.sh [<run_id> ...]   (default: Runs A, B and, once analysed, C)
set -euo pipefail
cd "$(dirname "$0")/../.."
MAIN="$(git rev-parse --path-format=absolute --git-common-dir)/.."
PY="${PY:-$MAIN/.venv/bin/python}"
runs=("$@")
[ ${#runs[@]} -gt 0 ] || runs=(202610271-as 202610271-to 202611221-ao 202611221-ts 202612111-sj)
"$PY" -I tools/trajectory/selftest.py
"$PY" -I tools/trajectory/trajectory.py --results "$MAIN/results" --out-dir "$MAIN/results/trajectory" "${runs[@]}"
