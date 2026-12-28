#!/usr/bin/env bash
# Backend plasticity with the style confounds taken out (JDBC-vs-JPA data access, hand-written vs
# declarative validation): measure every late-phase checkpoint, then report R per view.
# Pure derive, read-only on the stack repos; output goes to results/role_plasticity/ (gitignored).
#   tools/role_plasticity/run.sh [<stack-repo>:<run_id> ...]   (default: Runs A, B and C)
# Then leavek.py: leave-k-out robustness of R, over these views and the overview's harness metrics.
set -euo pipefail
cd "$(dirname "$0")/../.."
PY="${PY:-$(git rev-parse --path-format=absolute --git-common-dir)/../.venv/bin/python}"
OUT="${OUT:-$(git rev-parse --path-format=absolute --git-common-dir)/../results/role_plasticity}"
targets=("$@")
[ ${#targets[@]} -gt 0 ] || targets=(
  ~/officehq-angular-officefloor:202611221-ao ~/officehq-tanstack-officefloor:202610271-to
  ~/officehq-angular-spring:202610271-as ~/officehq-tanstack-spring:202611221-ts
  ~/officehq-svelte-javalin:202612111-sj)
nice -n 19 "$PY" -I tools/role_plasticity/measure.py --out "$OUT" "${targets[@]}"
"$PY" -I tools/role_plasticity/plasticity.py "$OUT/checkpoints.csv" --out "$OUT/report.md" >/dev/null
"$PY" -I tools/role_plasticity/selftest.py
"$PY" -I tools/role_plasticity/leavek.py --views "$OUT/checkpoints.csv" \
  --overview "$(dirname "$OUT")/overview" --out "$OUT/leavek.md"
echo "wrote $OUT/report.md and $OUT/leavek.md"
