#!/usr/bin/env python3
"""Poll target repository open PRs and default branch HEAD, then dispatch CI."""
import json
import os
import sys
import urllib.error
import urllib.request

SKIP_BRANCH_PREFIXES = ("proto/", "experiment/")
SKIP_LABEL = "skip-ci"


def should_skip_pr(pr: dict) -> tuple[bool, str]:
    """Return (True, reason) if a PR should be skipped by auto-watcher."""
    if pr.get("draft"):
        return True, "draft PR"

    head_ref = str((pr.get("head") or {}).get("ref") or "").strip()
    for prefix in SKIP_BRANCH_PREFIXES:
        if head_ref.startswith(prefix):
            return True, f"branch prefix '{prefix}'"

    labels = pr.get("labels") or []
    for lbl in labels:
        if isinstance(lbl, dict):
            name = str(lbl.get("name") or "").strip().lower()
        else:
            name = str(lbl or "").strip().lower()
        if name == SKIP_LABEL:
            return True, f"label '{SKIP_LABEL}'"

    return False, ""


def filter_pr_candidates(prs: list[dict]) -> tuple[list[dict], list[tuple[str, str, str]]]:
    """Convert open PR payloads into CI candidates, returning (candidates, skipped_info)."""
    candidates: list[dict] = []
    skipped: list[tuple[str, str, str]] = []
    for pr in prs or []:
        pr_number = str(pr.get("number") or "")
        head = pr.get("head") or {}
        base = pr.get("base") or {}
        head_ref = str(head.get("ref") or "").strip()

        skip, reason = should_skip_pr(pr)
        if skip:
            skipped.append((pr_number, head_ref, reason))
            continue

        candidates.append(
            {
                "sha": head["sha"],
                "base_sha": base["sha"],
                "ref": head_ref,
                "pr_number": pr_number,
            }
        )
    return candidates, skipped


def gh(token: str, method: str, url: str, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read().decode("utf-8")
        return r.status, json.loads(raw) if raw.strip() else {}


def main():
    target_repo = os.environ.get("TARGET_REPO", "").strip()
    token = os.environ.get("TARGET_TOKEN", "").strip()
    worker_repo = os.environ["WORKER_REPO"]

    if not target_repo or not token:
        print("TARGET_REPO or TARGET_TOKEN secret is not configured yet. Skipping.")
        sys.exit(0)

    _, prs = gh(token, "GET", f"https://api.github.com/repos/{target_repo}/pulls?state=open&per_page=20")
    candidates, skipped = filter_pr_candidates(prs)
    for pr_num, head_ref, reason in skipped:
        print(f"Skipped PR #{pr_num} (ref={head_ref}): {reason}")

    try:
        _, repo_info = gh(token, "GET", f"https://api.github.com/repos/{target_repo}")
        default_branch = (repo_info.get("default_branch") or "main").strip()
        _, main_commit = gh(token, "GET", f"https://api.github.com/repos/{target_repo}/commits/{default_branch}")
        parents = main_commit.get("parents") or []
        candidates.append(
            {
                "sha": main_commit["sha"],
                "base_sha": parents[0]["sha"] if parents else "",
                "ref": default_branch,
                "pr_number": "",
            }
        )
    except urllib.error.HTTPError as e:
        print(f"Could not inspect default branch: {e.code}")

    seen_shas = set()
    dispatched = 0
    for c in candidates:
        sha = c["sha"]
        if sha in seen_shas:
            continue
        seen_shas.add(sha)

        _, statuses = gh(token, "GET", f"https://api.github.com/repos/{target_repo}/commits/{sha}/statuses?per_page=30")
        contexts = {s.get("context") for s in statuses}
        if contexts & {"ci/proxy-dispatch", "ci/gate"}:
            continue

        gh(
            token,
            "POST",
            f"https://api.github.com/repos/{target_repo}/statuses/{sha}",
            {
                "state": "success",
                "context": "ci/proxy-dispatch",
                "description": "Dispatched to cloud CI worker",
                "target_url": f"https://github.com/{worker_repo}/actions/workflows/ci-run.yml",
            },
        )

        st, _ = gh(
            token,
            "POST",
            f"https://api.github.com/repos/{worker_repo}/actions/workflows/ci-run.yml/dispatches",
            {
                "ref": "main",
                "inputs": {
                    "sha": sha,
                    "base_sha": c["base_sha"],
                    "ref": c["ref"],
                    "pr_number": c["pr_number"],
                    "suite": "all",
                },
            },
        )
        print(f"Dispatched CI for {sha[:8]} (ref={c['ref']}, pr={c['pr_number'] or '-'}): HTTP {st}")
        dispatched += 1

    print(
        f"Poll complete. Checked {len(seen_shas)} commit(s), "
        f"skipped {len(skipped)} PR(s), dispatched {dispatched}."
    )


if __name__ == "__main__":
    main()
