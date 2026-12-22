#!/usr/bin/env python3
"""Lightweight sentinel for scheduled-auto-release.yml.

Note: The live workflow `.github/workflows/scheduled-auto-release.yml` now delegates
to `pengjiaxusz/pengj-templates/.github/workflows/scheduled-auto-release-reusable.yml@main`
(source of truth unified in `pengj-templates`). This script is kept intact for
zero-regression compatibility with existing tests.

Reads `.pengj-templates/ci-worker.toml` (`[release]` & `[release.auto]`) from
`TARGET_REPO` and decides whether `release-run.yml` should be dispatched.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import os
import posixpath
import re
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

UA = "pengj-ci-worker-auto-release/1.0"
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
VALID_GATES = {"head", "full_sweep"}


@dataclass(frozen=True)
class AutoReleaseConfig:
    enabled: bool = False
    gate: str = "head"
    min_commits: int = 3
    max_wait_minutes: int = 90
    quiet_minutes: int = 15
    cooldown_minutes: int = 60
    prerelease: bool = False
    ignore_paths: tuple[str, ...] = ()
    targets: tuple[str, ...] = ()
    tag_prefix: str = "v"


@dataclass(frozen=True)
class AutoReleaseDecision:
    should_release: bool
    reason: str
    candidate_sha: str = ""
    last_release_tag: str = ""
    commit_count: int = 0
    prerelease: bool = False
    targets: str = ""


def parse_iso8601(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile a git-style path/glob pattern (supports `**`, `*`, `?`, dir prefix)."""
    norm = pattern.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    if norm.endswith("/"):
        norm = norm + "**"

    out = ["^"]
    i = 0
    n = len(norm)
    while i < n:
        ch = norm[i]
        if ch == "*":
            if i + 1 < n and norm[i + 1] == "*":
                if i + 2 < n and norm[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def path_matches_any(path: str, patterns: tuple[str, ...] | list[str]) -> bool:
    norm = posixpath.normpath(path.replace("\\", "/")).lstrip("/")
    for pat in patterns:
        p = pat.strip()
        if not p:
            continue
        if _compile_glob(p).match(norm):
            return True
    return False


def parse_auto_release_config(manifest: dict[str, Any]) -> AutoReleaseConfig:
    release = manifest.get("release")
    if not isinstance(release, dict):
        return AutoReleaseConfig(enabled=False)

    tag_prefix = str(release.get("tag_prefix") or "v")
    auto = release.get("auto")
    if not isinstance(auto, dict):
        return AutoReleaseConfig(enabled=False, tag_prefix=tag_prefix)

    enabled = bool(auto.get("enabled", False))
    gate = str(auto.get("gate") or "head").strip().lower()
    if gate not in VALID_GATES:
        gate = "head"

    min_commits = max(1, int(auto.get("min_commits", 3)))
    max_wait_minutes = max(0, int(auto.get("max_wait_minutes", 90)))
    quiet_minutes = max(0, int(auto.get("quiet_minutes", 15)))
    cooldown_minutes = max(0, int(auto.get("cooldown_minutes", 60)))
    prerelease = bool(auto.get("prerelease", False))

    raw_ignore = auto.get("ignore_paths") or []
    ignore_paths = tuple(str(p).strip() for p in raw_ignore if str(p).strip())

    raw_targets = auto.get("targets") or []
    if isinstance(raw_targets, str):
        targets = tuple(t.strip() for t in raw_targets.split(",") if t.strip())
    else:
        targets = tuple(str(t).strip() for t in raw_targets if str(t).strip())

    return AutoReleaseConfig(
        enabled=enabled,
        gate=gate,
        min_commits=min_commits,
        max_wait_minutes=max_wait_minutes,
        quiet_minutes=quiet_minutes,
        cooldown_minutes=cooldown_minutes,
        prerelease=prerelease,
        ignore_paths=ignore_paths,
        targets=targets,
        tag_prefix=tag_prefix,
    )


def default_gh_api(path: str, token: str) -> Any:
    req = urllib.request.Request(
        f"https://api.github.com{path}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": UA,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"GitHub API GET {path} failed (HTTP {exc.code}): {detail}") from exc


def find_latest_semver_release(
    releases: list[dict[str, Any]], tag_prefix: str
) -> dict[str, Any] | None:
    for rel in releases:
        if rel.get("draft"):
            continue
        tag = str(rel.get("tag_name") or "")
        if not tag.startswith(tag_prefix):
            continue
        version_part = tag[len(tag_prefix) :]
        if SEMVER_RE.match(version_part):
            return rel
    return None


def _commit_timestamp(commit_obj: dict[str, Any]) -> dt.datetime | None:
    commit = commit_obj.get("commit") or {}
    for who in ("committer", "author"):
        ts = parse_iso8601((commit.get(who) or {}).get("date"))
        if ts is not None:
            return ts
    return None


def evaluate_auto_release(
    *,
    target_repo: str,
    target_token: str,
    proxy_repo: str,
    proxy_token: str,
    ci_full_green_sha: str = "",
    failed_sha: str = "",
    paused: bool = False,
    force: bool = False,
    now: dt.datetime | None = None,
    gh_api: Callable[[str, str], Any] = default_gh_api,
) -> AutoReleaseDecision:
    if not target_repo or not target_token:
        return AutoReleaseDecision(False, "TARGET_REPO or target token not configured")

    if paused and not force:
        return AutoReleaseDecision(False, "AUTO_RELEASE_PAUSED is true")

    now_utc = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)

    repo_meta = gh_api(f"/repos/{target_repo}", target_token)
    if not isinstance(repo_meta, dict) or not repo_meta.get("default_branch"):
        return AutoReleaseDecision(False, f"Unable to resolve default branch for {target_repo}")
    default_branch = str(repo_meta["default_branch"])

    head_commit = gh_api(
        f"/repos/{target_repo}/commits/{urllib.parse.quote(default_branch, safe='')}",
        target_token,
    )
    if not isinstance(head_commit, dict) or not head_commit.get("sha"):
        return AutoReleaseDecision(False, f"Unable to resolve HEAD commit for {default_branch}")
    head_sha = str(head_commit["sha"])

    manifest_blob = gh_api(
        f"/repos/{target_repo}/contents/.pengj-templates/ci-worker.toml?ref={head_sha}",
        target_token,
    )
    if not isinstance(manifest_blob, dict) or not manifest_blob.get("content"):
        return AutoReleaseDecision(False, "No .pengj-templates/ci-worker.toml found")

    manifest_raw = base64.b64decode(manifest_blob["content"]).decode("utf-8")
    manifest = tomllib.loads(manifest_raw)
    cfg = parse_auto_release_config(manifest)

    if not cfg.enabled:
        return AutoReleaseDecision(False, "[release.auto].enabled is false")

    # Skip if a release-run.yml workflow is already active on the proxy repo.
    if proxy_repo and proxy_token:
        for status in ("in_progress", "queued", "waiting"):
            runs = gh_api(
                f"/repos/{proxy_repo}/actions/workflows/release-run.yml/runs?status={status}&per_page=1",
                proxy_token,
            )
            if isinstance(runs, dict) and int(runs.get("total_count") or 0) > 0:
                return AutoReleaseDecision(
                    False, f"release-run.yml already has a {status} run"
                )

    if cfg.gate == "full_sweep":
        if not ci_full_green_sha:
            return AutoReleaseDecision(
                False, "gate=full_sweep but CI_FULL_GREEN_SHA is empty"
            )
        candidate_sha = ci_full_green_sha.strip()
    else:
        candidate_sha = head_sha

    if failed_sha and candidate_sha == failed_sha.strip() and not force:
        return AutoReleaseDecision(
            False,
            f"Candidate {candidate_sha[:12]} matches AUTO_RELEASE_FAILED_SHA; waiting for new commits or manual fix",
            candidate_sha=candidate_sha,
        )

    releases = gh_api(f"/repos/{target_repo}/releases?per_page=30", target_token)
    latest_rel = (
        find_latest_semver_release(releases, cfg.tag_prefix)
        if isinstance(releases, list)
        else None
    )

    last_tag = ""
    last_release_sha = ""
    last_release_time: dt.datetime | None = None
    if latest_rel is not None:
        last_tag = str(latest_rel.get("tag_name") or "")
        last_release_time = parse_iso8601(
            latest_rel.get("published_at") or latest_rel.get("created_at")
        )
        tag_commit = gh_api(
            f"/repos/{target_repo}/commits/{urllib.parse.quote(last_tag, safe='')}",
            target_token,
        )
        if isinstance(tag_commit, dict) and tag_commit.get("sha"):
            last_release_sha = str(tag_commit["sha"])

    if last_release_sha and candidate_sha == last_release_sha:
        return AutoReleaseDecision(
            False,
            f"Candidate {candidate_sha[:12]} already released as {last_tag}",
            candidate_sha=candidate_sha,
            last_release_tag=last_tag,
        )

    if not force and last_release_time is not None and cfg.cooldown_minutes > 0:
        elapsed_since_release = (now_utc - last_release_time).total_seconds() / 60.0
        if elapsed_since_release < cfg.cooldown_minutes:
            return AutoReleaseDecision(
                False,
                f"Cooldown active ({elapsed_since_release:.1f}m < {cfg.cooldown_minutes}m since {last_tag})",
                candidate_sha=candidate_sha,
                last_release_tag=last_tag,
            )

    targets_csv = ",".join(cfg.targets)

    # First-ever release (no prior semver release found)
    if not last_release_sha:
        cand_commit = (
            head_commit
            if candidate_sha == head_sha
            else gh_api(f"/repos/{target_repo}/commits/{candidate_sha}", target_token)
        )
        latest_ts = _commit_timestamp(cand_commit) if isinstance(cand_commit, dict) else None
        if not force and latest_ts is not None and cfg.quiet_minutes > 0:
            idle_min = (now_utc - latest_ts).total_seconds() / 60.0
            if idle_min < cfg.quiet_minutes:
                return AutoReleaseDecision(
                    False,
                    f"Quiet window active ({idle_min:.1f}m < {cfg.quiet_minutes}m)",
                    candidate_sha=candidate_sha,
                )
        return AutoReleaseDecision(
            True,
            f"No prior semver release found; releasing {candidate_sha[:12]}",
            candidate_sha=candidate_sha,
            commit_count=1,
            prerelease=cfg.prerelease,
            targets=targets_csv,
        )

    compare = gh_api(
        f"/repos/{target_repo}/compare/{last_release_sha}...{candidate_sha}",
        target_token,
    )
    if not isinstance(compare, dict):
        return AutoReleaseDecision(
            False,
            f"Unable to compare {last_release_sha[:12]}...{candidate_sha[:12]}",
            candidate_sha=candidate_sha,
            last_release_tag=last_tag,
        )

    ahead_by = int(compare.get("ahead_by") or 0)
    status = str(compare.get("status") or "")
    if ahead_by <= 0 or status in ("behind", "identical"):
        return AutoReleaseDecision(
            False,
            f"Candidate {candidate_sha[:12]} is not ahead of {last_tag} (status={status}, ahead_by={ahead_by})",
            candidate_sha=candidate_sha,
            last_release_tag=last_tag,
        )

    files = compare.get("files") or []
    if cfg.ignore_paths and isinstance(files, list) and files:
        effective_files = [
            str(f.get("filename") or "")
            for f in files
            if str(f.get("filename") or "")
            and not path_matches_any(str(f.get("filename") or ""), cfg.ignore_paths)
        ]
        if not effective_files and not force:
            return AutoReleaseDecision(
                False,
                f"All {len(files)} changed files since {last_tag} match ignore_paths; skipping release",
                candidate_sha=candidate_sha,
                last_release_tag=last_tag,
                commit_count=ahead_by,
            )

    commits = compare.get("commits") or []
    first_ts = _commit_timestamp(commits[0]) if commits else None
    latest_ts = _commit_timestamp(commits[-1]) if commits else None

    if not force and latest_ts is not None and cfg.quiet_minutes > 0:
        idle_min = (now_utc - latest_ts).total_seconds() / 60.0
        if idle_min < cfg.quiet_minutes:
            return AutoReleaseDecision(
                False,
                f"Quiet window active ({idle_min:.1f}m < {cfg.quiet_minutes}m since latest commit)",
                candidate_sha=candidate_sha,
                last_release_tag=last_tag,
                commit_count=ahead_by,
            )

    wait_min = (
        (now_utc - first_ts).total_seconds() / 60.0
        if first_ts is not None
        else float(cfg.max_wait_minutes)
    )

    if force:
        return AutoReleaseDecision(
            True,
            f"Force-triggered auto-release for {candidate_sha[:12]} ({ahead_by} commits since {last_tag})",
            candidate_sha=candidate_sha,
            last_release_tag=last_tag,
            commit_count=ahead_by,
            prerelease=cfg.prerelease,
            targets=targets_csv,
        )

    if ahead_by >= cfg.min_commits:
        return AutoReleaseDecision(
            True,
            f"Commit threshold reached ({ahead_by} >= {cfg.min_commits} commits since {last_tag})",
            candidate_sha=candidate_sha,
            last_release_tag=last_tag,
            commit_count=ahead_by,
            prerelease=cfg.prerelease,
            targets=targets_csv,
        )

    if cfg.max_wait_minutes > 0 and wait_min >= cfg.max_wait_minutes:
        return AutoReleaseDecision(
            True,
            f"Max wait reached ({wait_min:.1f}m >= {cfg.max_wait_minutes}m since first unreleased commit; {ahead_by} commits since {last_tag})",
            candidate_sha=candidate_sha,
            last_release_tag=last_tag,
            commit_count=ahead_by,
            prerelease=cfg.prerelease,
            targets=targets_csv,
        )

    return AutoReleaseDecision(
        False,
        f"Waiting: {ahead_by}/{cfg.min_commits} commits, {wait_min:.1f}/{cfg.max_wait_minutes}m since first unreleased commit (last={last_tag})",
        candidate_sha=candidate_sha,
        last_release_tag=last_tag,
        commit_count=ahead_by,
    )


def write_github_output(decision: AutoReleaseDecision, output_path: str | None) -> None:
    pairs = {
        "should_release": "true" if decision.should_release else "false",
        "reason": decision.reason.replace("\n", " "),
        "candidate_sha": decision.candidate_sha,
        "last_release_tag": decision.last_release_tag,
        "commit_count": str(decision.commit_count),
        "prerelease": "true" if decision.prerelease else "false",
        "targets": decision.targets,
    }
    if output_path:
        with open(output_path, "a", encoding="utf-8") as fh:
            for k, v in pairs.items():
                fh.write(f"{k}={v}\n")


def main() -> int:
    decision = evaluate_auto_release(
        target_repo=os.environ.get("TARGET_REPO", "").strip(),
        target_token=os.environ.get("TARGET_TOKEN", "").strip(),
        proxy_repo=os.environ.get("PROXY_REPO", "").strip(),
        proxy_token=os.environ.get("PROXY_TOKEN", "").strip(),
        ci_full_green_sha=os.environ.get("CI_FULL_GREEN_SHA", "").strip(),
        failed_sha=os.environ.get("AUTO_RELEASE_FAILED_SHA", "").strip(),
        paused=os.environ.get("AUTO_RELEASE_PAUSED", "").strip().lower() == "true",
        force=os.environ.get("FORCE", "").strip().lower() == "true",
    )
    print(
        f"[auto-release] should_release={decision.should_release} "
        f"sha={decision.candidate_sha[:12] if decision.candidate_sha else '-'} "
        f"commits={decision.commit_count} reason={decision.reason}"
    )
    write_github_output(decision, os.environ.get("GITHUB_OUTPUT"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
