#!/usr/bin/env python3
"""Validate and stage requested Ad-hoc artifact paths from the target workspace.

Security guardrails:
- Rejects absolute paths (POSIX and Windows), `~`, env-var prefixes, and `..` traversal.
- Rejects `.git` and `.env` (including `.env.*`) paths or components.
- Enforces `os.path.realpath` containment strictly inside `workspace_dir` (rejects symlink escapes).
- Copies only validated regular files into a clean staging directory for upload.
"""
import glob
import os
from pathlib import PureWindowsPath
import re
import shutil
import sys


def _is_forbidden_segment(seg: str) -> bool:
    low = seg.lower()
    return low == ".git" or low == ".env" or low.startswith(".env.")


def validate_upload_pattern(raw_pattern: str) -> str:
    """Validate a single user-supplied relative upload path or glob pattern."""
    pat = (raw_pattern or "").strip()
    if not pat:
        raise ValueError("Empty upload path")

    if pat.startswith(("/", "\\", "~", "$", "%")) or os.path.isabs(pat) or PureWindowsPath(pat).is_absolute():
        raise ValueError(f"Absolute or home/env upload path is forbidden: {pat!r}")

    normalized = pat.replace("\\", "/")
    parts = [p for p in normalized.split("/") if p]
    if not parts:
        raise ValueError(f"Invalid upload path: {pat!r}")

    for part in parts:
        if part == "..":
            raise ValueError(f"Parent traversal ('..') is forbidden in upload path: {pat!r}")
        if _is_forbidden_segment(part):
            raise ValueError(f"Sensitive path segment '{part}' is forbidden in upload path: {pat!r}")

    return normalized


def _is_within_workspace(real_path: str, workspace_real: str) -> bool:
    try:
        return os.path.commonpath([workspace_real, real_path]) == workspace_real
    except ValueError:
        return False


def _has_forbidden_rel_part(rel_path: str) -> bool:
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p]
    return any(_is_forbidden_segment(p) for p in parts)


def parse_upload_paths(raw_paths: str) -> list[str]:
    return [p.strip() for p in re.split(r"[\r\n,]+", raw_paths or "") if p.strip()]


def stage_artifacts(workspace_dir: str, staging_dir: str, raw_paths: str) -> dict:
    """Validate `raw_paths` under `workspace_dir` and copy regular files to `staging_dir`."""
    patterns = parse_upload_paths(raw_paths)
    workspace_real = os.path.realpath(workspace_dir)

    if os.path.exists(staging_dir):
        shutil.rmtree(staging_dir)
    os.makedirs(staging_dir, exist_ok=True)

    staged_files: list[str] = []
    staged_set: set[str] = set()
    missing: list[str] = []

    def _stage_file(candidate_path: str) -> None:
        real_file = os.path.realpath(candidate_path)
        if not _is_within_workspace(real_file, workspace_real):
            raise ValueError(
                f"Symlink escape detected: {candidate_path!r} resolves outside workspace"
            )
        rel_candidate = os.path.relpath(candidate_path, workspace_dir)
        rel_real = os.path.relpath(real_file, workspace_real)
        if _has_forbidden_rel_part(rel_candidate) or _has_forbidden_rel_part(rel_real):
            raise ValueError(f"Refusing to stage sensitive file: {rel_candidate!r}")
        if not os.path.isfile(real_file):
            return

        rel_norm = rel_candidate.replace("\\", "/")
        if rel_norm in staged_set:
            return
        dest = os.path.join(staging_dir, rel_candidate)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copy2(real_file, dest)
        staged_set.add(rel_norm)
        staged_files.append(rel_norm)

    for raw_pat in patterns:
        norm_pat = validate_upload_pattern(raw_pat)
        full_pat = os.path.join(workspace_dir, norm_pat)
        matches = sorted(glob.glob(full_pat, recursive=True))
        if not matches:
            missing.append(norm_pat)
            continue

        for match in matches:
            real_match = os.path.realpath(match)
            if not _is_within_workspace(real_match, workspace_real):
                raise ValueError(
                    f"Symlink escape detected: {match!r} resolves outside workspace"
                )
            rel_match = os.path.relpath(match, workspace_dir)
            if _has_forbidden_rel_part(rel_match):
                raise ValueError(f"Refusing to stage sensitive path: {rel_match!r}")

            if os.path.isdir(match):
                for root, dirs, files in os.walk(match, followlinks=False):
                    # Check directory symlinks for escapes and filter out forbidden directories
                    for d in list(dirs):
                        d_path = os.path.join(root, d)
                        if os.path.islink(d_path):
                            if not _is_within_workspace(os.path.realpath(d_path), workspace_real):
                                raise ValueError(
                                    f"Symlink escape detected in directory: {d_path!r}"
                                )
                        if _is_forbidden_segment(d):
                            dirs.remove(d)
                    for fname in sorted(files):
                        if _is_forbidden_segment(fname):
                            continue
                        _stage_file(os.path.join(root, fname))
            else:
                _stage_file(match)

    return {
        "staged_files": staged_files,
        "missing": missing,
        "staged_count": len(staged_files),
    }


def main():
    raw_paths = os.environ.get("ADHOC_UPLOAD_PATHS", "").strip()
    workspace_dir = os.environ.get("ADHOC_WORKSPACE_DIR", "target").strip() or "target"
    staging_dir = os.environ.get("ADHOC_STAGING_DIR", "adhoc-artifacts-stage").strip() or "adhoc-artifacts-stage"

    if not raw_paths:
        print("No upload_paths specified; skipping artifact staging.")
        gh_out = os.environ.get("GITHUB_OUTPUT", "")
        if gh_out:
            with open(gh_out, "a", encoding="utf-8") as out:
                out.write("has_artifacts=false\n")
                out.write("staged_count=0\n")
        return

    try:
        result = stage_artifacts(workspace_dir, staging_dir, raw_paths)
    except ValueError as exc:
        print(f"Error staging ad-hoc artifacts: {exc}", file=sys.stderr)
        sys.exit(1)

    count = result["staged_count"]
    for item in result["missing"]:
        print(f"Warn: upload_paths pattern matched 0 files: {item}", file=sys.stderr)
    print(f"Staged {count} ad-hoc artifact file(s) into {staging_dir}.")

    gh_out = os.environ.get("GITHUB_OUTPUT", "")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as out:
            out.write(f"has_artifacts={'true' if count > 0 else 'false'}\n")
            out.write(f"staged_count={count}\n")


if __name__ == "__main__":
    main()
