# ci-worker-01

Generic automated build and verification runner running on GitHub Actions standard runners, designed to verify private Rust/Python repositories remotely and report native Commit Statuses back to the target repository.

---

## 1. Repository Configuration (Human Setup)

Add the following Actions Secrets under **Settings → Secrets and variables → Actions** of this worker repository:

- `TARGET_REPO`: Target repository in `owner/repo` format.
- `TARGET_TOKEN`: GitHub Personal Access Token (Fine-grained PAT recommended) with minimum required scopes:
  - Target repo: **Contents (Read)**, **Commit statuses (Read & Write)**, **Pull requests (Read)**
  - Worker repo (`ci-worker-01`): **Actions (Write)** (used by `ci-watch.yml` to dispatch `ci-run.yml`)

> **Security Note (Public Worker Repo)**
> This repository is **public**. While GitHub automatically masks secrets (`TARGET_REPO`, `TARGET_TOKEN`), **workflow run logs are publicly readable**. Ensure the target private repository's crate names, file paths, compiler errors, and test names do not leak sensitive business details.

---

## 2. Agent Usage Guide (Quick Reference)

AI Agents working on a target private repository can trigger CI, poll results, and fetch failure logs **without cloning `ci-worker-01`** via the GitHub API or `gh` CLI.

### 2.1 Available Suites (`suite`)

| `suite` | Jobs Executed | Commit Status Contexts Reported | Typical Warm Duration |
| :--- | :--- | :--- | :--- |
| `all` (default) | `gate`, `dep-guard` (if present), `non-ui-crates`, `shell-and-backend`, `windows-check` | `ci/gate`, `ci/dep-guard`, `ci/non-ui-crates`, `ci/shell-and-backend`, `ci/windows-check` | ~2–3 min |
| `fast` | `gate`, `dep-guard` (if present) | `ci/gate`, `ci/dep-guard` | ~25–30 s |
| `linux` | `gate`, `dep-guard` (if present), `non-ui-crates`, `shell-and-backend` | `ci/gate`, `ci/dep-guard`, `ci/non-ui-crates`, `ci/shell-and-backend` | ~2–3 min |
| `windows` | `gate`, `dep-guard` (if present), `windows-check` | `ci/gate`, `ci/dep-guard`, `ci/windows-check` | ~2–2.5 min |

> `ci/proxy-dispatch` is automatically written by `resolve` and `ci-watch.yml` so manual runs will not be re-dispatched by the 10-minute cron watcher.

### 2.2 Triggering CI

**Option A — `repository_dispatch` (Recommended for Agents & Scripts)**

```bash
curl -fsSL -X POST \
  -H "Authorization: Bearer ${GH_TOKEN}" \
  -H "Accept: application/vnd.github+json" \
  "https://api.github.com/repos/pengjiaxusz/ci-worker-01/dispatches" \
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

**Option B — `gh workflow run`**

```bash
gh workflow run ci-run.yml \
  --repo pengjiaxusz/ci-worker-01 \
  --ref main \
  -f sha="<TARGET_COMMIT_SHA>" \
  -f base_sha="<BASE_COMMIT_SHA>" \
  -f ref="<BRANCH_NAME>" \
  -f suite="all"
```

**Option C — Local Helper Script (inside a target repo clone)**

```bash
GH_TOKEN=<your_token> /path/to/ci-worker-01/scripts/trigger-ci.sh all
```

`trigger-ci.sh` automatically resolves `BASE_SHA` via `git merge-base origin/main HEAD` (falling back to `origin/master` or `HEAD~1`) and safely encodes the JSON payload.

### 2.3 Polling Results & Fetching Logs

1. **Poll Commit Statuses on the Target Repo** (returns `state`: `pending` / `success` / `failure` / `error`, plus `target_url` pointing directly to the worker Actions run):
   ```bash
   curl -fsSL -H "Authorization: Bearer ${GH_TOKEN}" -H "Accept: application/vnd.github+json" \
     "https://api.github.com/repos/<TARGET_OWNER>/<TARGET_REPO>/commits/<SHA>/statuses?per_page=30"
   ```
2. **Inspect Jobs for a Worker Run**:
   Extract `<RUN_ID>` from `target_url` (`.../actions/runs/<RUN_ID>`), then query:
   ```bash
   curl -fsSL -H "Authorization: Bearer ${GH_TOKEN}" -H "Accept: application/vnd.github+json" \
     "https://api.github.com/repos/pengjiaxusz/ci-worker-01/actions/runs/<RUN_ID>/jobs"
   ```
3. **Download Job Logs (Important 302 Redirect Rule)**:
   `GET /actions/jobs/{job_id}/logs` responds with `302 Found` to a pre-signed Azure Blob URL. **Strip the `Authorization` header when following the redirect** (otherwise Azure rejects the request with `403`):
   - `curl`: use `curl -fsSL` (drops `Authorization` across hosts by default) or download without auth on the redirected URL.
   - `urllib` / `requests`: disable auto-forwarding `Authorization` on cross-host redirects.

---

## 3. Target Repository Contract

To work with `ci-worker-01`, the target repository is expected to provide:

1. **`.github/workflows/core.yml`**:
   - Optional `CI_RUST_TOOLCHAIN: <toolchain>` (defaults to `nightly-2026-11-23` if omitted).
   - Job definitions for `core` (executed by `non-ui-crates`), `shell-and-backend`, and `windows-check`.
   - `scripts/run_core_job.py` parses `core.yml` with `PyYAML` (with regex fallback), propagates workflow/job/step `env` and `working-directory`, and executes steps starting with `cargo `, `python3 `, `python `, or `pengj-templates-cli `. Other `uses:` or custom shell steps are logged as `[skip]`.
2. **`scripts/dep-guard.py` (Optional)**:
   - If present at the target SHA, `dep-guard` runs `python3 scripts/dep-guard.py --self-test && python3 scripts/dep-guard.py`.
   - If absent (`404`), `dep-guard` is skipped automatically without failing the run.
3. **Gate Checks (`gate` job)**:
   - Runs `pengj-templates-cli gate check-commits`, `pengj-templates-cli gate check`, `pengj-templates-cli check-lang --dir .`, and `cargo fmt --check`.

---

## 4. Caching Architecture & Quota Governance

GitHub Actions enforces a **10 GB per-repository cache limit**. Beyond 10 GB, GitHub evicts caches unpredictably, causing cold builds (e.g., `shell-and-backend` jumping from ~170s to ~418s).

This worker applies three built-in safeguards:

1. **Slimmed Rust Debuginfo (`CARGO_PROFILE_DEV_DEBUG=0`)**:
   Set globally in `ci-run.yml` to shrink `target/` artifacts (typically 40%–60% smaller) and speed up linking as well as cache upload/restore.
2. **Per-Target-Repo Cache Isolation**:
   `Swatinem/rust-cache@v2` `shared-key` and PostgreSQL runtime keys include an 8-character SHA-256 prefix of `TARGET_REPO` (`repo_hash`) so switching `TARGET_REPO` never collides with another project's cache.
3. **Automated Stale Cache Pruning (`ci-watch.yml`)**:
   Every 10-minute watcher run prunes old caches in `ci-worker-01`, keeping the **3 most recently accessed** entries per cache prefix and trimming further if total usage exceeds an **8 GiB soft cap**.

---

## 5. Further Optimization Notes for Agents

When reviewing or optimizing either `ci-worker-01` or the target repository's `core.yml`, consider these high-impact areas:

1. **Eliminate Duplicate Workspace Compilation Between Jobs**:
   In multi-crate Rust targets, `non-ui-crates` (`core`) often runs `cargo clippy -p <14 crates> --all-targets --all-features` while `shell-and-backend` runs `cargo clippy --workspace --all-targets` and `cargo test --workspace --doc`. That compiles the 14 core crates twice on separate runners and inflates the `shell-and-backend` cache past 1 GB. Scoping `shell-and-backend` in the target repo's `core.yml` strictly to shell/backend crates (`-p <shell> -p <backend>`) removes the overlap.
2. **Multi-Repo Dispatch Support**:
   Currently `TARGET_REPO` is a single repository secret. If multiple private repos need concurrent verification without editing secrets, `resolve` can be extended to accept an allowlisted `repo` field in `client_payload` / `inputs` alongside a `TARGET_REPOS` secret allowlist.
3. **Optional Gate/Postgres Decoupling**:
   If onboarding non-Rust or non-Postgres projects, `gate` (`pengj-templates-cli`) and `Cache PostgreSQL runtime` in `ci-run.yml` can be gated behind target-repo file probes (similar to `has_dep_guard`).
4. **Concurrency Cancellation Behavior**:
   `ci-run.yml` enables `cancel-in-progress: true` per `ref`. Superseded jobs report commit status `error` (`Cancelled (superseded by newer run)`) instead of misreporting `failure`.

## Generic Linux Runner & System Packages

- Linux build jobs (`non-ui-crates`, `shell-and-backend`) default to `ubuntu-24.04` LTS for stable ABI compatibility (overrideable via the `ubuntu_runner` workflow input or an explicit `runs-on: ubuntu-XX.XX` pin in the target repository's `.github/workflows/core.yml`).
- `scripts/run_core_job.py` executes `sudo apt-get` / `apt-get` steps declared in the target repository's `core.yml`, and `ci-run.yml` also installs any packages listed in `.github/ci-apt-packages.txt` if present in the target repository.
