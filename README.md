# ci-worker

Generic, 100% config-driven GitHub Actions CI & Release worker for private repositories.

## Architecture (Zero-Diff Same-Org Forks)

1. This repository (`pengjiaxusz/ci-worker`) is the single upstream engine.
2. Each private target repository pairs with a **zero-diff public fork** in the same GitHub organization (`<org>/ci-worker-<repo>` or `<org>/ci-worker`).
3. **Never modify workflow or script files inside a fork.** Keep forks 100% synced with upstream (`Sync fork`), and configure only two Actions Secrets in each fork:
   - `TARGET_REPO`: target private repository in `owner/repo` format
   - `TARGET_TOKEN`: GitHub PAT with target repo `Contents (Read & Write)` (required for publishing GitHub Releases; `Read` suffices for CI-only or `dry_run`), `Commit statuses (Read & Write)`, `Pull requests (Read)`, and worker repo `Actions (Write)`
4. All project-specific CI jobs and release targets are declared inside the target private repository's **`.pengj-templates/ci-worker.toml`** (Worker Manifest).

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

## Triggering Manual Releases (`Cloud Release Runner`)

Declare `[release]` and one or more `[[release.target]]` blocks inside the target repository's `.pengj-templates/ci-worker.toml`:

```toml
[release]
tag_prefix = "v"
name_template = "MyApp v{version}"
stamp_cargo_version = true

[[release.target]]
id = "windows-x64"
name = "Windows x64 Release"
runs_on = "windows-latest"
timeout_minutes = 45
rust_cache = true
cache_shared_key = "myapp-windows-release"
sccache = true
commands = [
  "cargo build --release",
]
assets = [
  "target/packaging/*.zip",
]
# Optional: assembled app root directory for declarative delta update manifest & patches
delta_root = "target/packaging/myapp-portable"

[release.delta]
enabled = true
window = 3
patch_threshold = 0.70
compression = "lz"
immutable_components = ["runtime"]
manifest_prefix = "update-manifest"
updater_repo = "https://github.com/pengjiaxusz/pengj-updater.git"
updater_rev = "main"
```

When `[release.delta].enabled = true` and a target declares `delta_root`, the release runner installs/caches `pengj-updater`, fetches up to `window` recent historical releases (from `public_release_repo` if configured, otherwise `TARGET_REPO`), generates `update-manifest-<target.id>.json` with immutable component URL reuse and sliding-window binary delta patches, verifies the manifest offline, and includes all generated files in `SHA256SUMS.txt` and the published GitHub Release.

**GitHub Web UI (3 clicks)**:
Open `<org>/<worker>` -> **Actions** -> **Cloud Release Runner** -> **Run workflow**, enter `version` (e.g. `0.2.0`, `0.2.0-beta.1`, or `auto`), and click **Run workflow**.

**`gh workflow run`**

```bash
# Publish a release directly from default branch HEAD
gh workflow run release-run.yml --repo <org>/<worker> -f version="0.2.0"

# Safe dry-run (build + verify + package + workflow artifact; skips tag/release)
gh workflow run release-run.yml --repo <org>/<worker> -f version="0.2.0-dryrun" -f dry_run=true
```

**`scripts/trigger-release.sh`**

```bash
GH_TOKEN=<pat> WORKER_REPO=<org>/<worker> VERSION="0.2.0" ./scripts/trigger-release.sh
```

| Parameter | Description | Default |
| :--- | :--- | :--- |
| `version` | Semver version (`0.2.0`, `v0.2.0`, `0.2.0-beta.1`) or `auto` (computes next patch `X.Y.(Z+1)` from existing tags/releases, falling back to `Cargo.toml` / `0.1.0`) | `auto` |
| `ref` | Branch, tag, or commit SHA to build | target repo `default_branch` HEAD |
| `prerelease` | `auto` (true when `-` in version), `true`, or `false` | `auto` |
| `draft` | Create as Draft Release for manual review | `false` |
| `dry_run` | Build, verify & upload workflow artifact only (no Git tag / Release) | `false` |
| `release_notes` | Custom Markdown notes (empty = GitHub auto-generated release notes) | `""` |
| `targets` | Optional comma-separated `[[release.target]].id` filter | `""` (all) |

## Targeted Rerun & Ad-hoc Test Filtering

Both `workflow_dispatch` inputs and `repository_dispatch` `client_payload` accept optional parameters for fast, isolated debugging without disrupting normal branch CI:

| Parameter | Description | Default |
| :--- | :--- | :--- |
| `jobs` | Comma-separated `job.id` or partition names (e.g. `shell-and-backend` or `linux-test-core,win-d3d`). When empty, normal `suite`/`paths` rules apply. | `""` |
| `test_filter` | Filter expression injected into `cargo nextest run -E "<expr>"` (or `cargo test "<expr>"`). Non-test commands (`clippy`, `bench`, `smoke`, `fmt`, `--no-run`) are automatically skipped. | `""` |
| `skip_gate` | Skip `gate` and `dep-guard` (`true` / `false`). | `true` when `jobs` or `test_filter` is set, otherwise `false` |
| `report_status` | Post GitHub Commit Statuses back to `TARGET_REPO` (`true` / `false`). | `false` when `jobs` or `test_filter` is set (ad-hoc mode), otherwise `true` |

When `jobs` or `test_filter` is non-empty:
- **Concurrency isolation**: `ci-run.yml` switches to `ci-adhoc-<run_id>` with `cancel-in-progress: false`, so ad-hoc runs never cancel regular branch CI.
- **Status isolation**: unless `report_status=true` is explicitly passed, no Commit Statuses (`ci/proxy-dispatch`, `pending`, or final `ci/*`) are posted to `TARGET_REPO`.

## Suites

- `all` (default): `gate` + `dep-guard` (if configured) + all jobs whose `suite` includes `all`
- `fast`: `gate` + `dep-guard` (if configured) + jobs tagged `fast`
- `linux`: `gate` + `dep-guard` (if configured) + jobs tagged `linux`
- `windows`: `gate` + `dep-guard` (if configured) + jobs tagged `windows`

Each non-ad-hoc job reports its own native Commit Status `ci/<job.id>` back to `TARGET_REPO`.

## Cache Maintenance

`ci-watch.yml` runs `scripts/prune_caches.py` on every cycle to keep Actions caches under the 10 GiB repository quota:
- **7-day TTL forced eviction**: entries whose `last_accessed_at` is older than 7 days are unconditionally deleted, ensuring renamed or retired cache prefixes do not occupy quota indefinitely.
- **Per-prefix cap**: retains at most 3 newest entries per active prefix, with an 8 GiB soft cap trim.

## Cross-Platform Warm DevBox Pool & Live Desktop (`live-desktop.yml`)

For persistent incremental Rust builds, tests, and interactive Linux/Windows GUI debugging without repeating cold runner starts:

- **Warm Pool Reuse First (`scripts/live_desktop_client.py`)**:
  1. **Acquire (`pool-list` / `acquire`)**: Atomically lease an existing `idle` worker matching `os` / `desktop` capabilities (0s cold start). Dispatch `live-desktop.yml` only when no matching idle worker exists.
  2. **Switch Branch & Iterate (`git-sync` / `exec` / `screenshot` / `uia` / `burst-shot` / `input` / `app`)**: Switch branches in place via `git-sync` and run all `cargo clippy` / `cargo nextest` / GUI verification through `exec` on the warm `target/` directory.
  3. **Release Instead of Destroying (`release`)**: Call `release --owner <agent-id>` when done—this cleans source changes while preserving `target/` and returns the worker to `idle` for the next task. Use `shutdown` only when intentionally scaling down; **never** `gh run cancel` a warm worker; `live-desktop.yml` is strictly a thin-entry fast boot (no `startup_cmd`—all builds, setup, and tests run inside the session via `exec`).
- **Lifecycle & Transport**: `transport=auto` (ephemeral `cloudflared` HTTPS tunnel with random 32-byte Bearer token first, ETag-backed `github-relay` fallback), handshake published exclusively to `TARGET_REPO`'s private draft release (`ci-live-sessions`), smart idle timeout default **20 min** (minimum **15 min**, paused during active `exec`), soft max duration **330 min** (5.5 h).
- **Interactive Desktop Provisioners**: Windows (`scripts/setup_win_desktop.ps1`) installs and caches Mesa3D Lavapipe (Vulkan 1.3 ICD) + SignPath-signed Virtual Display Driver (`1920x1080@60Hz` `\\.\DISPLAY2`); Linux (`scripts/setup_linux_desktop.sh`) provisions Xvfb + Lavapipe + window automation.
- **Federated Multi-Org Pool**: Keep each organization's `ci-worker` fork to retain independent `N × 20` concurrent runner quotas and `N × 10 GiB` caches while pooling idle machines across organizations:
  - **Discovery & Affinity Acquire**: Pass `--federated` (reads `repos.yaml`) or `--pools <r1,r2,...>` to `pool-list` / `acquire`; idle workers are ranked `active_hit > warm_hit > cross_org_borrow`.
  - **Multi-Repo Workspaces & LRU Eviction**: Borrowed workers switch repositories via `switch-repo --target-repo <owner/repo>` or `sync --target-repo <owner/repo>`, isolating checkouts under `workspaces/<owner>__<repo>` with automatic LRU eviction when free disk drops below 6 GiB.
  - **Load-Balanced Scale-Out (`dispatch`)**: `live_desktop_client.py --federated dispatch --os <linux|windows> --target-repo <owner/repo>` queries active loads across all org `ci-worker` repos and dispatches to the least-loaded org (preferring same-org on ties, respecting `per_org_soft_limit=18`).
  - **Optional Central Registry**: Set Actions Variable/Secret `POOL_REGISTRY_REPO` (e.g. `pengjiaxusz/pengj-cloud-agent`) if you want all org workers to publish handshakes into a single central draft release.
