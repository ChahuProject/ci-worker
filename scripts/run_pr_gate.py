#!/usr/bin/env python3
"""Lightweight PR Gate runner for private-repo proxy ci-worker forks.

Polls (or targets a single) open PR across all configured target repositories
(`TARGET_REPO` secret + `TARGET_REPOS` variable, or `TARGET_REPO_OVERRIDE`),
skips PR heads that already carry a terminal `ci/pr-gate` commit status (unless
`FORCE=true`), checks out the PR head SHA with shallow submodules, runs
zero-compile offline checks via `pengj-templates-cli` plus any project-defined
`[gate].commands` in `.pengj-templates/ci-worker.toml`, and posts the resulting
native Commit Status (`ci/pr-gate`) back to the target private repo.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from target_repos import resolve_target_repos

UA = "pengj-ci-worker-pr-gate/1.0"
STATUS_CONTEXT = "ci/pr-gate"
MAX_PRS_PER_RUN = 10

_SCRUB_ENV_KEYS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "TARGET_TOKEN",
    "PROXY_TOKEN",
    "TARGET_APP_ID",
    "TARGET_APP_PRIVATE_KEY",
    "SYNC_FORKS_TOKEN",
)


def gh_api(
    method: str,
    path: str,
    token: str,
    body: dict[str, Any] | None = None,
) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": UA,
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        f"https://api.github.com{path}",
        data=data,
        headers=headers,
        method=method,
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else None


def list_target_prs(
    repo: str,
    token: str,
    pr_number: str = "",
) -> list[dict[str, Any]]:
    pr_num = pr_number.strip()
    if pr_num:
        pr = gh_api("GET", f"/repos/{repo}/pulls/{pr_num}", token)
        return [pr] if isinstance(pr, dict) else []
    prs = gh_api(
        "GET",
        f"/repos/{repo}/pulls?state=open&sort=updated&direction=desc&per_page={MAX_PRS_PER_RUN}",
        token,
    )
    if not isinstance(prs, list):
        return []
    return [pr for pr in prs if isinstance(pr, dict) and not pr.get("draft")]


def has_terminal_gate_status(repo: str, sha: str, token: str) -> bool:
    data = gh_api("GET", f"/repos/{repo}/commits/{sha}/status", token)
    if not isinstance(data, dict):
        return False
    statuses = data.get("statuses")
    if not isinstance(statuses, list):
        return False
    for st in statuses:
        if not isinstance(st, dict):
            continue
        if st.get("context") == STATUS_CONTEXT and st.get("state") in ("success", "failure", "error"):
            return True
    return False


def post_commit_status(
    repo: str,
    sha: str,
    token: str,
    state: str,
    description: str,
    target_url: str = "",
) -> None:
    payload: dict[str, Any] = {
        "state": state,
        "context": STATUS_CONTEXT,
        "description": description[:140],
    }
    if target_url:
        payload["target_url"] = target_url
    gh_api("POST", f"/repos/{repo}/statuses/{sha}", token, payload)


def _run(cmd: list[str], cwd: Path, env: dict[str, str] | None = None) -> tuple[int, str]:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    return proc.returncode, (proc.stdout or "").strip()


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _SCRUB_ENV_KEYS}


def checkout_pr_head(
    repo: str,
    sha: str,
    token: str,
    workdir: Path,
    base_sha: str = "",
) -> tuple[bool, str]:
    clone_url = f"https://x-access-token:{token}@github.com/{repo}.git"
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    # Rewrite submodule github.com HTTPS URLs so private submodules authenticate cleanly
    # without embedding tokens into tracked config.
    git_cfg = [
        "-c",
        f"url.https://x-access-token:{token}@github.com/.insteadOf=https://github.com/",
    ]
    rc, out = _run(["git", "init", "-q"], workdir, env=env)
    if rc != 0:
        return False, f"git init failed: {out}"
    rc, out = _run(["git", "remote", "add", "origin", clone_url], workdir, env=env)
    if rc != 0:
        return False, f"git remote add failed: {out}"
    depth_arg = "--depth=50" if base_sha else "--depth=1"
    rc, out = _run(["git", *git_cfg, "fetch", depth_arg, "origin", sha], workdir, env=env)
    if rc != 0:
        return False, f"git fetch {sha[:12]} failed"
    rc, out = _run(["git", "checkout", "-q", "FETCH_HEAD"], workdir, env=env)
    if rc != 0:
        return False, f"git checkout failed: {out}"
    if base_sha:
        _run(["git", *git_cfg, "fetch", "--depth=1", "origin", base_sha], workdir, env=env)
    if (workdir / ".gitmodules").is_file():
        rc, out = _run(
            ["git", *git_cfg, "submodule", "update", "--init", "--recursive", "--depth", "1"],
            workdir,
            env=env,
        )
        if rc != 0:
            return False, f"git submodule update failed (rc={rc})"
    # Scrub token from .git/config before running any project commands.
    _run(["git", "remote", "set-url", "origin", f"https://github.com/{repo}.git"], workdir, env=env)
    return True, ""


def _load_gate_manifest(workdir: Path) -> dict[str, Any]:
    manifest_path = workdir / ".pengj-templates" / "ci-worker.toml"
    if not manifest_path.is_file():
        return {}
    try:
        with manifest_path.open("rb") as fh:
            data = tomllib.load(fh)
        gate = data.get("gate")
        return gate if isinstance(gate, dict) else {}
    except Exception:
        return {}


def run_lightweight_checks(workdir: Path, base_sha: str = "") -> tuple[bool, str, str]:
    """Run zero-compile offline checks via pengj-templates-cli plus optional
    `[gate].commands` from `.pengj-templates/ci-worker.toml`.

    Returns (passed, short_summary, full_log).
    """
    cli = shutil.which("pengj-templates-cli")
    if not cli:
        return False, "pengj-templates-cli not installed on runner", ""

    gate_cfg = _load_gate_manifest(workdir)
    safe_env = _clean_env()

    checks: list[tuple[str, list[str]]] = []
    if gate_cfg.get("enabled", True) is not False:
        if (workdir / "Cargo.toml").is_file() or (workdir / "Cargo.lock").is_file():
            checks.append(("cargo-lock", [cli, "gate", "check-cargo-lock"]))
        checks.append(("adr", [cli, "gate", "check-adr"]))
        if (workdir / ".pengj-templates" / "gate.toml").is_file():
            has_base = False
            if base_sha:
                rc_b, _ = _run(["git", "rev-parse", "--verify", "--quiet", f"{base_sha}^{{commit}}"], workdir, env=safe_env)
                has_base = rc_b == 0
            commit_cmd = [cli, "gate", "check-commits", "--base", base_sha] if has_base else [cli, "gate", "check-commits"]
            checks.append(("commits", commit_cmd))
            checks.append(("lang-guard", [cli, "gate", "check"]))
            checks.append(("copy-lang", [cli, "check-lang", "--dir", "."]))

    logs: list[str] = []
    failed_names: list[str] = []
    for name, cmd in checks:
        rc, out = _run(cmd, workdir, env=safe_env)
        logs.append(f"=== {name} (rc={rc}) ===\n{out}")
        if rc != 0:
            failed_names.append(name)

    custom_cmds = gate_cfg.get("commands")
    if isinstance(custom_cmds, list):
        for idx, raw_cmd in enumerate(custom_cmds, start=1):
            cmd_str = str(raw_cmd).strip()
            if not cmd_str:
                continue
            label = f"custom-{idx}"
            rc, out = _run(["bash", "-euo", "pipefail", "-c", cmd_str], workdir, env=safe_env)
            logs.append(f"=== {label}: {cmd_str} (rc={rc}) ===\n{out}")
            if rc != 0:
                failed_names.append(label)

    full_log = "\n\n".join(logs)
    if failed_names:
        joined = ", ".join(failed_names)
        if "cargo-lock" in failed_names:
            summary = f"PR gate failed ({joined}) — run `devbox lock-sync` to sync Cargo.lock"
        else:
            summary = f"PR gate failed ({joined})"
        return False, summary, full_log

    return True, "PR gate passed", full_log


def process_pr(
    repo: str,
    pr: dict[str, Any],
    token: str,
    *,
    force: bool,
    run_url: str,
) -> tuple[str, bool]:
    pr_num = pr.get("number")
    head = pr.get("head") or {}
    base = pr.get("base") or {}
    sha = str(head.get("sha") or "").strip()
    base_sha = str(base.get("sha") or "").strip()
    if not sha:
        return f"PR #{pr_num}: missing head sha", True

    if not force and has_terminal_gate_status(repo, sha, token):
        print(f"[pr-gate] {repo} PR #{pr_num} ({sha[:12]}): already checked, skipping.")
        return f"PR #{pr_num}: skipped", True

    print(f"[pr-gate] Checking {repo} PR #{pr_num} ({sha[:12]})...")
    try:
        post_commit_status(repo, sha, token, "pending", "Running PR gate...", run_url)
    except urllib.error.HTTPError as exc:
        print(f"[pr-gate] warn: failed to post pending status: {exc}", file=sys.stderr)

    with tempfile.TemporaryDirectory(prefix=f"pr-gate-{pr_num}-") as tmp:
        workdir = Path(tmp)
        if base_sha:
            ok, err = checkout_pr_head(repo, sha, token, workdir, base_sha=base_sha)
        else:
            ok, err = checkout_pr_head(repo, sha, token, workdir)
        if not ok:
            post_commit_status(repo, sha, token, "error", f"Checkout failed: {err}", run_url)
            print(f"[pr-gate] {repo} PR #{pr_num} checkout error: {err}", file=sys.stderr)
            return f"PR #{pr_num}: checkout error", False

        passed, summary, full_log = (
            run_lightweight_checks(workdir, base_sha=base_sha)
            if base_sha
            else run_lightweight_checks(workdir)
        )
        print(full_log)
        state = "success" if passed else "failure"
        post_commit_status(repo, sha, token, state, summary, run_url)
        print(f"[pr-gate] {repo} PR #{pr_num} ({sha[:12]}) -> {state}: {summary}")
        return f"PR #{pr_num}: {state}", passed


def main() -> int:
    repos = resolve_target_repos(
        target_repos_var=os.environ.get("TARGET_REPOS", ""),
        target_repo_secret=os.environ.get("TARGET_REPO", ""),
        explicit_target=os.environ.get("TARGET_REPO_OVERRIDE", ""),
    )
    token = os.environ.get("GH_TOKEN", "").strip()
    if not repos or not token:
        print("[pr-gate] TARGET_REPO/TARGET_REPOS or GH_TOKEN not configured; skipping.")
        return 0

    pr_number = os.environ.get("PR_NUMBER", "").strip()
    force = os.environ.get("FORCE", "").strip().lower() in ("1", "true", "yes")
    run_url = os.environ.get("RUN_URL", "").strip()

    any_failed = False
    for repo in repos:
        try:
            prs = list_target_prs(repo, token, pr_number=pr_number)
        except Exception as exc:
            print(f"[pr-gate] warn: failed to list PRs for {repo}: {exc}", file=sys.stderr)
            any_failed = True
            continue
        if not prs:
            print(f"[pr-gate] No open non-draft PRs found in {repo}.")
            continue
        for pr in prs:
            _, ok = process_pr(repo, pr, token, force=force, run_url=run_url)
            if not ok:
                any_failed = True

    # For scheduled polling, do not fail the proxy workflow run itself when a PR fails its gate;
    # the failure is already reported natively via Commit Status `ci/pr-gate` on the PR.
    # For explicit single-PR dispatch, return non-zero on failure so callers see it directly.
    if pr_number and any_failed:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
