#!/usr/bin/env bash
# Instant on-demand trigger for ci-worker-01 from any local repo clone.
# Usage: GH_TOKEN=<pat> ./trigger-ci.sh [suite: all|fast|linux|windows]
set -euo pipefail

SUITE="${1:-all}"
SHA="${SHA:-$(git rev-parse HEAD)}"
REF="${REF:-$(git rev-parse --abbrev-ref HEAD)}"
WORKER_REPO="${WORKER_REPO:-pengjiaxusz/ci-worker-01}"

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
print(json.dumps({
    "event_type": "run-ci",
    "client_payload": {
        "sha": sys.argv[1],
        "base_sha": sys.argv[2],
        "ref": sys.argv[3],
        "suite": sys.argv[4],
    }
}))
' "$SHA" "${BASE_SHA:-}" "$REF" "$SUITE")"

curl -fsSL -X POST \
  -H "Authorization: Bearer ${GH_TOKEN}" \
  -H "Accept: application/vnd.github+json" \
  "https://api.github.com/repos/${WORKER_REPO}/dispatches" \
  -d "$PAYLOAD"

echo "Triggered ${WORKER_REPO} (${SUITE}) for ${REF} @ ${SHA:0:8} (base=${BASE_SHA:0:8})"
echo "Inspect runs: https://github.com/${WORKER_REPO}/actions/workflows/ci-run.yml"
