#!/usr/bin/env python3
"""Multi-target repository resolution helpers for ci-worker proxy workflows.

Supports combining the legacy single-repo `TARGET_REPO` secret with the
multi-repo `TARGET_REPOS` repository variable (newline, comma, or whitespace
separated) and explicit dispatch overrides (`TARGET_REPO_OVERRIDE`).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def parse_target_repos(raw: str) -> list[str]:
    """Parse a newline/comma/semicolon/whitespace separated list of owner/repo."""
    if not raw:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for line in raw.splitlines():
        cleaned = line.split("#", 1)[0].strip()
        if not cleaned:
            continue
        for token in re.split(r"[\s,;]+", cleaned):
            repo = token.strip()
            if not repo or not _REPO_RE.match(repo):
                continue
            key = repo.lower()
            if key not in seen:
                seen.add(key)
                result.append(repo)
    return result


def resolve_target_repos(
    target_repos_var: str = "",
    target_repo_secret: str = "",
    explicit_target: str = "",
) -> list[str]:
    """Resolve ordered, deduplicated list of target repositories."""
    override = explicit_target.strip()
    if override:
        return [override] if _REPO_RE.match(override) else []

    result: list[str] = []
    seen: set[str] = set()
    primary = target_repo_secret.strip()
    if primary and _REPO_RE.match(primary):
        seen.add(primary.lower())
        result.append(primary)

    for repo in parse_target_repos(target_repos_var):
        key = repo.lower()
        if key not in seen:
            seen.add(key)
            result.append(repo)
    return result


def resolve_extra_target_repos(
    target_repos_var: str = "",
    target_repo_secret: str = "",
    explicit_target: str = "",
) -> list[str]:
    """Resolve target repos excluding the primary TARGET_REPO secret."""
    primary_key = target_repo_secret.strip().lower()
    override = explicit_target.strip()
    if override:
        if not _REPO_RE.match(override):
            return []
        return [] if override.lower() == primary_key else [override]

    all_repos = resolve_target_repos(
        target_repos_var=target_repos_var,
        target_repo_secret=target_repo_secret,
    )
    return [r for r in all_repos if r.lower() != primary_key]


def slug_for_repo(repo: str) -> str:
    """Return a filesystem/cache-safe slug for an owner/repo string."""
    return repo.split("/", 1)[-1] if "/" in repo else repo


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Resolve ci-worker target repositories.")
    parser.add_argument("action", choices=["list"], help="Action to execute")
    parser.add_argument(
        "--extra-only",
        action="store_true",
        help="Exclude primary TARGET_REPO secret from output",
    )
    parser.add_argument(
        "--format",
        choices=["lines", "json", "gha-matrix"],
        default="lines",
        help="Output format",
    )
    args = parser.parse_args(argv)

    target_repos_var = os.environ.get("TARGET_REPOS", "")
    target_repo_secret = os.environ.get("TARGET_REPO", "")
    explicit_target = os.environ.get("TARGET_REPO_OVERRIDE", "")

    if args.extra_only:
        repos = resolve_extra_target_repos(
            target_repos_var=target_repos_var,
            target_repo_secret=target_repo_secret,
            explicit_target=explicit_target,
        )
    else:
        repos = resolve_target_repos(
            target_repos_var=target_repos_var,
            target_repo_secret=target_repo_secret,
            explicit_target=explicit_target,
        )

    if args.format == "lines":
        for repo in repos:
            print(repo)
    elif args.format == "json":
        print(json.dumps(repos))
    elif args.format == "gha-matrix":
        include = [{"repo": r, "slug": slug_for_repo(r)} for r in repos]
        print(json.dumps({"include": include}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
