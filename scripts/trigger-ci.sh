#!/usr/bin/env bash
# Instant on-demand trigger for ci-worker from any local repo clone.
# Usage:
#   GH_TOKEN=<pat> WORKER_REPO=<org>/<worker> ./trigger-ci.sh [suite: all|fast|linux|windows]
# Optional env vars for targeted rerun & ad-hoc test filtering:
#   JOBS="shell-and-backend"           Comma-separated job IDs or partition names
#   TEST_FILTER="test(nav)"            nextest -E / cargo test filter expression
#   SKIP_GATE="true|false"             Skip gate & dep-guard (defaults to true when JOBS/TEST_FILTER set)
#   REPORT_STATUS="true|false"         Post Commit Statuses (defaults to false when JOBS/TEST_FILTER set)
set -euo pipefail

SUITE="${1:-all}"
SHA="${SHA:-$(git rev-parse HEAD)}"
REF="${REF:-$(git rev-parse --abbrev-ref HEAD)}"
WORKER_REPO="${WORKER_REPO:-pengjiaxusz/ci-worker-01}"
JOBS="${JOBS:-}"
TEST_FILTER="${TEST_FILTER:-}"
SKIP_GATE="${SKIP_GATE:-}"
REPORT_STATUS="${REPORT_STATUS:-}"

if [ -z "${BASE_SHA:-}" ]; then
  if git rev-parse --verify --quiet origin/main >/dev/null 2>&1; then
    BASE_SHA="$(git merge-base origin/main "$SHA" 2>/dev/null || true)"
  elif git rev-parse --verify --quiet origin/master >/dev/null 2>&1; then
    BASE_SHA="$(git merge-base origin/master "$SHA" 2>/dev/null || true)"
  fi
  if [ -z "${BASE_SHA:-}" ] || [ "${BASE_SHA}" = "${SHA}" ]; then
    BASE_SHA="$(git rev-parse "${SHA}~1" 2>/dev/null || echo '')"
  fi
fi

: "${GH_TOKEN:?Please export GH_TOKEN with repo+workflow permissions}"

PAYLOAD="$(python3 -c '
import json, sys
payload = {
    "sha": sys.argv[1],
    "base_sha": sys.argv[2],
    "ref": sys.argv[3],
    "suite": sys.argv[4],
}
for key, val in (
    ("jobs", sys.argv[5]),
    ("test_filter", sys.argv[6]),
    ("skip_gate", sys.argv[7]),
    ("report_status", sys.argv[8]),
):
    if val != "":
        payload[key] = val
print(json.dumps({
    "event_type": "run-ci",
    "client_payload": payload,
}))
' "$SHA" "${BASE_SHA:-}" "$REF" "$SUITE" "$JOBS" "$TEST_FILTER" "$SKIP_GATE" "$REPORT_STATUS")"

curl -fsSL -X POST \
  -H "Authorization: Bearer ${GH_TOKEN}" \
  -H "Accept: application/vnd.github+json" \
  "https://api.github.com/repos/${WORKER_REPO}/dispatches" \
  -d "$PAYLOAD"

EXTRA=""
[ -n "$JOBS" ] && EXTRA="${EXTRA} jobs=${JOBS}"
[ -n "$TEST_FILTER" ] && EXTRA="${EXTRA} test_filter=${TEST_FILTER}"
[ -n "$SKIP_GATE" ] && EXTRA="${EXTRA} skip_gate=${SKIP_GATE}"
[ -n "$REPORT_STATUS" ] && EXTRA="${EXTRA} report_status=${REPORT_STATUS}"

echo "Triggered ${WORKER_REPO} (${SUITE}${EXTRA}) for ${REF} @ ${SHA:0:8} (base=${BASE_SHA:0:8})"
echo "Inspect runs: https://github.com/${WORKER_REPO}/actions/workflows/ci-run.yml"
