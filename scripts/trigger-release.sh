#!/usr/bin/env bash
# Trigger Cloud Release Runner (release-run.yml) via repository_dispatch.
# Usage:
#   GH_TOKEN=<pat> WORKER_REPO=<org>/<worker> VERSION=0.2.0 ./scripts/trigger-release.sh
# Optional env:
#   REF=""              # branch, tag, or SHA (empty = target repo default branch HEAD)
#   PRERELEASE="auto"   # auto | true | false
#   DRAFT="false"       # true | false
#   DRY_RUN="false"     # true | false
#   RELEASE_NOTES=""       # custom Markdown notes (empty = curated file or sanitized auto)
#   RELEASE_NOTES_PATH=""  # optional repo-relative path to curated Markdown notes
#   TARGETS=""          # comma-separated release target IDs (empty = all)
set -euo pipefail

: "${GH_TOKEN:?GH_TOKEN is required}"
: "${WORKER_REPO:?WORKER_REPO is required (e.g. DuntingProject/ci-worker)}"

VERSION="${VERSION:-auto}"
REF="${REF:-}"
PRERELEASE="${PRERELEASE:-auto}"
DRAFT="${DRAFT:-false}"
DRY_RUN="${DRY_RUN:-false}"
RELEASE_NOTES="${RELEASE_NOTES:-}"
RELEASE_NOTES_PATH="${RELEASE_NOTES_PATH:-}"
TARGETS="${TARGETS:-}"

PAYLOAD=$(python3 - << 'PYEOF'
import json, os

def to_bool(val: str) -> bool:
    return val.strip().lower() in ("true", "1", "yes", "on")

payload = {
    "event_type": "run-release",
    "client_payload": {
        "version": os.environ.get("VERSION", "auto"),
        "ref": os.environ.get("REF", ""),
        "prerelease": os.environ.get("PRERELEASE", "auto"),
        "draft": to_bool(os.environ.get("DRAFT", "false")),
        "dry_run": to_bool(os.environ.get("DRY_RUN", "false")),
        "release_notes": os.environ.get("RELEASE_NOTES", ""),
        "release_notes_path": os.environ.get("RELEASE_NOTES_PATH", ""),
        "targets": os.environ.get("TARGETS", ""),
    },
}
print(json.dumps(payload))
PYEOF
)

curl -fsSL -X POST \
  -H "Authorization: Bearer ${GH_TOKEN}" \
  -H "Accept: application/vnd.github+json" \
  -H "X-GitHub-Api-Version: 2022-11-28" \
  "https://api.github.com/repos/${WORKER_REPO}/dispatches" \
  -d "${PAYLOAD}"

echo "Dispatched release-run to ${WORKER_REPO} (version=${VERSION}, ref=${REF:-<default>}, dry_run=${DRY_RUN}, draft=${DRAFT})."
echo "Actions URL: https://github.com/${WORKER_REPO}/actions/workflows/release-run.yml"
