#!/usr/bin/env python3
"""Lightweight PR Gate runner for private-repo proxy ci-worker forks.

Polls (or targets a single) open PR in TARGET_REPO, skips PR heads that already
carry a terminal `ci/pr-gate` commit status (unless `FORCE=true`), checks out the
PR head SHA with shallow submodules, runs zero-compile offline checks via
`pengj-templates-cli` (`gate check-cargo-lock`, `gate check-adr`), and posts the
resulting native Commit Status (`ci/pr-gate`) back to the target private repo.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

UA = "pengj-ci-worker-pr-gate/1.0"
STATUS_CONTEXT = "ci/pr-gate"
MAX_PRS_PER_RUN = 10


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


def checkout_pr_head(repo: str, sha: str, token: str, workdir: Path) -> tuple[bool, str]:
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
    rc, out = _run(["git", *git_cfg, "fetch", "--depth=1", "origin", sha], workdir, env=env)
    if rc != 0:
        return False, f"git fetch {sha[:12]} failed"
    rc, out = _run(["git", "checkout", "-q", "FETCH_HEAD"], workdir, env=env)
    if rc != 0:
        return False, f"git checkout failed: {out}"
    if (workdir / ".gitmodules").is_file():
        rc, out = _run(
            ["git", *git_cfg, "submodule", "update", "--init", "--recursive", "--depth", "1"],
            workdir,
            env=env,
        )
        if rc != 0:
            return False, f"git submodule update failed (rc={rc})"
    return True, ""


def run_lightweight_checks(workdir: Path) -> tuple[bool, str, str]:
    """Run zero-compile offline checks via pengj-templates-cli.

    Returns (passed, short_summary, full_log).
    """
    cli = shutil.which("pengj-templates-cli")
    if not cli:
        return False, "pengj-templates-cli not installed on runner", ""

    checks: list[tuple[str, list[str]]] = [
        ("cargo-lock", [cli, "gate", "check-cargo-lock"]),
        ("adr", [cli, "gate", "check-adr"]),
    ]

    logs: list[str] = []
    failed_names: list[str] = []
    for name, cmd in checks:
        rc, out = _run(cmd, workdir)
        logs.append(f"=== {name} (rc={rc}) ===\n{out}")
        if rc != 0:
            failed_names.append(name)

    full_log = "\n\n".join(logs)
    if failed_names:
        joined = ", ".join(failed_names)
        if "cargo-lock" in failed_names:
            summary = f"PR gate failed ({joined}) — run `devbox lock-sync` to sync Cargo.lock"
        else:
            summary = f"PR gate failed ({joined})"
        return False, summary, full_log

    return True, "Cargo.lock & lightweight PR gate passed", full_log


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
    sha = str(head.get("sha") or "").strip()
    if not sha:
        return f"PR #{pr_num}: missing head sha", True

    if not force and has_terminal_gate_status(repo, sha, token):
        print(f"[pr-gate] PR #{pr_num} ({sha[:12]}): already checked, skipping.")
        return f"PR #{pr_num}: skipped", True

    print(f"[pr-gate] Checking PR #{pr_num} ({sha[:12]})...")
    try:
        post_commit_status(repo, sha, token, "pending", "Running lightweight PR gate...", run_url)
    except urllib.error.HTTPError as exc:
        print(f"[pr-gate] warn: failed to post pending status: {exc}", file=sys.stderr)

    with tempfile.TemporaryDirectory(prefix=f"pr-gate-{pr_num}-") as tmp:
        workdir = Path(tmp)
        ok, err = checkout_pr_head(repo, sha, token, workdir)
        if not ok:
            post_commit_status(repo, sha, token, "error", f"Checkout failed: {err}", run_url)
            print(f"[pr-gate] PR #{pr_num} checkout error: {err}", file=sys.stderr)
            return f"PR #{pr_num}: checkout error", False

        passed, summary, full_log = run_lightweight_checks(workdir)
        print(full_log)
        state = "success" if passed else "failure"
        post_commit_status(repo, sha, token, state, summary, run_url)
        print(f"[pr-gate] PR #{pr_num} ({sha[:12]}) -> {state}: {summary}")
        return f"PR #{pr_num}: {state}", passed


def main() -> int:
    repo = os.environ.get("TARGET_REPO", "").strip()
    token = os.environ.get("GH_TOKEN", "").strip()
    if not repo or not token:
        print("[pr-gate] TARGET_REPO or GH_TOKEN not configured; skipping.")
        return 0

    pr_number = os.environ.get("PR_NUMBER", "").strip()
    force = os.environ.get("FORCE", "").strip().lower() in ("1", "true", "yes")
    run_url = os.environ.get("RUN_URL", "").strip()

    prs = list_target_prs(repo, token, pr_number=pr_number)
    if not prs:
        print(f"[pr-gate] No open non-draft PRs found in {repo}.")
        return 0

    any_failed = False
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
