# ci-worker

Generic, 100% config-driven GitHub Actions CI worker for private repositories.

## Architecture (Zero-Diff Same-Org Forks)

1. This repository (`pengjiaxusz/ci-worker`) is the single upstream engine.
2. Each private target repository pairs with a **zero-diff public fork** in the same GitHub organization (`<org>/ci-worker-<repo>` or `<org>/ci-worker`).
3. **Never modify workflow or script files inside a fork.** Keep forks 100% synced with upstream (`Sync fork`), and configure only two Actions Secrets in each fork:
   - `TARGET_REPO`: target private repository in `owner/repo` format
   - `TARGET_TOKEN`: GitHub PAT with target repo `Contents (Read)`, `Commit statuses (Read & Write)`, `Pull requests (Read)`, and worker repo `Actions (Write)`
4. All project-specific jobs, runners, `apt_packages`, environment variables, setup commands, caches, and optional `test-partitions.toml` expansion are declared inside the target private repository's **`.pengj-templates/ci-worker.toml`** (Worker Manifest).

## Triggering CI

**`repository_dispatch` (Recommended for Agents & Scripts)**

```bash
curl -fsSL -X POST \
  -H "Authorization: Bearer ${GH_TOKEN}" \
  -H "Accept: application/vnd.github+json" \
  "https://api.github.com/repos/<org>/<worker>/dispatches" \
  -d '{
    "event_type": "run-ci",
    "client_payload": {
      "sha": "<TARGET_COMMIT_SHA>",
      "base_sha": "<BASE_COMMIT_SHA>",
      "ref": "<BRANCH_NAME>",
      "suite": "all"
    }
  }'
```

**`gh workflow run`**

```bash
gh workflow run ci-run.yml \
  --repo <org>/<worker> \
  -f sha="<TARGET_COMMIT_SHA>" \
  -f ref="<BRANCH_NAME>" \
  -f suite="all"
```

## Suites

- `all` (default): `gate` + `dep-guard` (if configured) + all jobs whose `suite` includes `all`
- `fast`: `gate` + `dep-guard` (if configured) + jobs tagged `fast`
- `linux`: `gate` + `dep-guard` (if configured) + jobs tagged `linux`
- `windows`: `gate` + `dep-guard` (if configured) + jobs tagged `windows`

Each job reports its own native Commit Status `ci/<job.id>` back to `TARGET_REPO`.
