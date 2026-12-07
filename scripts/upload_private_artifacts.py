#!/usr/bin/env python3
"""Collect job/task artifact globs, archive to .tar.gz, and upload to target repo's draft release.

Security & hygiene guardrails:
- Uploads ONLY to TARGET_REPO's private draft release (`tag_name = "ci-artifacts"`, `draft = true`),
  never to the public proxy worker's Actions Artifacts.
- Reuses strict workspace-containment path validation (no absolute paths, `..`, `.git`, `.env`, or
  symlink escapes).
- Rolling retention keeps at most `MAX_ASSETS` (default 20) newest assets on the draft release.
"""
import glob
import json
import os
import re
import tarfile
import tempfile
import sys
import urllib.error
import urllib.parse
import urllib.request

from stage_adhoc_artifacts import (
    _has_forbidden_rel_part,
    _is_forbidden_segment,
    _is_within_workspace,
    validate_upload_pattern,
)

DEFAULT_ARTIFACT_TAG = "ci-artifacts"
DEFAULT_MAX_ASSETS = 20
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def sanitize_slug(raw: str, fallback: str = "job") -> str:
    cleaned = _SAFE_SLUG_RE.sub("-", (raw or "").strip()).strip("-._")
    return cleaned or fallback


def build_archive_name(job_id: str, commit_sha: str, run_id: str) -> str:
    safe_job = sanitize_slug(job_id, "job")
    sha7 = sanitize_slug((commit_sha or "")[:7], "unknown")
    safe_run = sanitize_slug(str(run_id or "0"), "0")
    return f"{safe_job}-{sha7}-{safe_run}.tar.gz"


def parse_pattern_list(raw_json: str) -> list[str]:
    text = (raw_json or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid artifact pattern JSON: {exc}") from exc
    if parsed is None:
        return []
    if isinstance(parsed, str):
        val = parsed.strip()
        return [val] if val else []
    if isinstance(parsed, list):
        return [str(item).strip() for item in parsed if str(item).strip()]
    raise ValueError(f"Artifact patterns must be a JSON array of strings, got {type(parsed).__name__}")


def select_active_patterns(
    artifacts: list[str],
    artifacts_on_failure: list[str],
    job_status: str,
) -> list[str]:
    """Combine always-upload patterns with failure-only patterns when job did not succeed."""
    selected: list[str] = []
    seen: set[str] = set()
    for pat in artifacts or []:
        p = str(pat).strip()
        if p and p not in seen:
            seen.add(p)
            selected.append(p)
    if (job_status or "").strip().lower() != "success":
        for pat in artifacts_on_failure or []:
            p = str(pat).strip()
            if p and p not in seen:
                seen.add(p)
                selected.append(p)
    return selected


def collect_artifact_files(workspace_dir: str, patterns: list[str]) -> tuple[list[tuple[str, str]], list[str]]:
    """Collect validated (abs_file_path, arcname_posix) pairs under workspace_dir."""
    workspace_real = os.path.realpath(workspace_dir)
    collected: list[tuple[str, str]] = []
    seen_rel: set[str] = set()
    missing: list[str] = []

    def _add_file(candidate_path: str) -> None:
        real_file = os.path.realpath(candidate_path)
        if not _is_within_workspace(real_file, workspace_real):
            raise ValueError(f"Symlink escape detected: {candidate_path!r} resolves outside workspace")
        rel_candidate = os.path.relpath(candidate_path, workspace_dir)
        rel_real = os.path.relpath(real_file, workspace_real)
        if _has_forbidden_rel_part(rel_candidate) or _has_forbidden_rel_part(rel_real):
            raise ValueError(f"Refusing to collect sensitive file: {rel_candidate!r}")
        if not os.path.isfile(real_file):
            return
        rel_norm = rel_candidate.replace("\\", "/")
        if rel_norm in seen_rel:
            return
        seen_rel.add(rel_norm)
        collected.append((real_file, rel_norm))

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
                raise ValueError(f"Symlink escape detected: {match!r} resolves outside workspace")
            rel_match = os.path.relpath(match, workspace_dir)
            if _has_forbidden_rel_part(rel_match):
                raise ValueError(f"Refusing to collect sensitive path: {rel_match!r}")

            if os.path.isdir(match):
                for root, dirs, files in os.walk(match, followlinks=False):
                    for d in list(dirs):
                        d_path = os.path.join(root, d)
                        if os.path.islink(d_path):
                            if not _is_within_workspace(os.path.realpath(d_path), workspace_real):
                                raise ValueError(f"Symlink escape detected in directory: {d_path!r}")
                        if _is_forbidden_segment(d):
                            dirs.remove(d)
                    for fname in sorted(files):
                        if _is_forbidden_segment(fname):
                            continue
                        _add_file(os.path.join(root, fname))
            else:
                _add_file(match)

    return collected, missing


def create_tar_gz(files: list[tuple[str, str]], archive_path: str) -> int:
    """Create a .tar.gz archive from (abs_path, arcname) pairs and return archive size in bytes."""
    with tarfile.open(archive_path, "w:gz") as tar:
        for abs_path, arcname in files:
            tar.add(abs_path, arcname=arcname, recursive=False)
    return os.path.getsize(archive_path)


def select_assets_to_prune(
    assets: list[dict],
    *,
    max_assets: int = DEFAULT_MAX_ASSETS,
    keep_asset_ids: set[int] | None = None,
) -> list[dict]:
    """Return oldest assets exceeding max_assets, never pruning keep_asset_ids."""
    if max_assets < 1 or len(assets) <= max_assets:
        return []
    protected = keep_asset_ids or set()
    ordered = sorted(
        assets,
        key=lambda a: (
            str(a.get("created_at") or a.get("updated_at") or ""),
            int(a.get("id") or 0),
        ),
        reverse=True,
    )
    kept: list[dict] = []
    candidates: list[dict] = []
    for asset in ordered:
        if asset.get("id") in protected:
            kept.append(asset)
        else:
            candidates.append(asset)

    remaining_slots = max(0, max_assets - len(kept))
    return candidates[remaining_slots:]


def gh_json(token: str, method: str, url: str, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else {}


def gh_upload_binary(token: str, upload_url: str, data: bytes, content_type: str = "application/gzip") -> dict:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": content_type,
        "Content-Length": str(len(data)),
    }
    req = urllib.request.Request(upload_url, data=data, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=120) as r:
        raw = r.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else {}


def find_or_create_draft_release(
    repo: str,
    tag: str,
    *,
    api_call,
) -> dict:
    """Find an existing release for `tag` (preferring draft) or create a new draft release."""
    page = 1
    fallback_release = None
    while page <= 5:
        releases = api_call(
            "GET",
            f"https://api.github.com/repos/{repo}/releases?per_page=100&page={page}",
            None,
        )
        if not isinstance(releases, list) or not releases:
            break
        for rel in releases:
            if str(rel.get("tag_name") or "").strip() == tag:
                if rel.get("draft"):
                    return rel
                if fallback_release is None:
                    fallback_release = rel
        if len(releases) < 100:
            break
        page += 1

    if fallback_release is not None:
        return fallback_release

    return api_call(
        "POST",
        f"https://api.github.com/repos/{repo}/releases",
        {
            "tag_name": tag,
            "name": "CI Private Artifacts",
            "body": "Automated rolling storage for private CI and task artifacts (draft release).",
            "draft": True,
            "prerelease": False,
        },
    )


def upload_archive_and_prune(
    *,
    repo: str,
    tag: str,
    archive_path: str,
    archive_name: str,
    max_assets: int = DEFAULT_MAX_ASSETS,
    api_call,
    upload_call,
) -> dict:
    """Upload archive_path to the draft release and prune assets older than max_assets."""
    release = find_or_create_draft_release(repo, tag, api_call=api_call)
    release_id = release["id"]

    existing_assets = api_call(
        "GET",
        f"https://api.github.com/repos/{repo}/releases/{release_id}/assets?per_page=100",
        None,
    )
    if not isinstance(existing_assets, list):
        existing_assets = list(release.get("assets") or [])

    for asset in existing_assets:
        if asset.get("name") == archive_name and asset.get("id") is not None:
            api_call(
                "DELETE",
                f"https://api.github.com/repos/{repo}/releases/assets/{asset['id']}",
                None,
            )

    raw_upload_url = str(release.get("upload_url") or "")
    base_upload_url = raw_upload_url.split("{", 1)[0]
    if not base_upload_url:
        base_upload_url = f"https://uploads.github.com/repos/{repo}/releases/{release_id}/assets"
    target_upload_url = f"{base_upload_url}?name={urllib.parse.quote(archive_name, safe='')}"

    with open(archive_path, "rb") as f:
        payload = f.read()
    uploaded = upload_call(target_upload_url, payload)
    uploaded_id = uploaded.get("id")

    refreshed_assets = api_call(
        "GET",
        f"https://api.github.com/repos/{repo}/releases/{release_id}/assets?per_page=100",
        None,
    )
    if not isinstance(refreshed_assets, list):
        refreshed_assets = []
    keep_ids = {uploaded_id} if uploaded_id is not None else set()
    to_prune = select_assets_to_prune(refreshed_assets, max_assets=max_assets, keep_asset_ids=keep_ids)
    pruned_names: list[str] = []
    for old_asset in to_prune:
        oid = old_asset.get("id")
        if oid is None:
            continue
        try:
            api_call("DELETE", f"https://api.github.com/repos/{repo}/releases/assets/{oid}", None)
            pruned_names.append(str(old_asset.get("name") or oid))
        except Exception as exc:
            print(f"Warn: failed to prune old artifact asset {oid}: {exc}", file=sys.stderr)

    return {
        "release_id": release_id,
        "asset_id": uploaded_id,
        "archive_name": archive_name,
        "pruned": pruned_names,
    }


def main():
    repo = os.environ.get("TARGET_REPO", "").strip()
    token = os.environ.get("TARGET_TOKEN", "").strip()
    job_id = os.environ.get("JOB_ID", "job").strip() or "job"
    commit_sha = os.environ.get("COMMIT_SHA", "").strip()
    run_id = os.environ.get("RUN_ID", "0").strip() or "0"
    job_status = os.environ.get("JOB_STATUS", "failure").strip()
    workspace_dir = os.environ.get("WORKSPACE_DIR", "target").strip() or "target"
    tag = os.environ.get("ARTIFACT_TAG", DEFAULT_ARTIFACT_TAG).strip() or DEFAULT_ARTIFACT_TAG
    max_assets = int(os.environ.get("MAX_ASSETS", str(DEFAULT_MAX_ASSETS)))

    try:
        artifacts = parse_pattern_list(os.environ.get("ARTIFACTS_JSON", ""))
        artifacts_on_failure = parse_pattern_list(os.environ.get("ARTIFACTS_ON_FAILURE_JSON", ""))
    except ValueError as exc:
        print(f"Error parsing artifact configuration: {exc}", file=sys.stderr)
        sys.exit(1)

    patterns = select_active_patterns(artifacts, artifacts_on_failure, job_status)
    if not patterns:
        print(f"No private artifacts configured for status={job_status}; skipping upload.")
        return

    if not repo or not token:
        print("Error: TARGET_REPO and TARGET_TOKEN are required to upload private artifacts.", file=sys.stderr)
        sys.exit(1)

    if not os.path.isdir(workspace_dir):
        print(f"Workspace directory '{workspace_dir}' does not exist; skipping artifact upload.")
        return

    try:
        files, missing = collect_artifact_files(workspace_dir, patterns)
    except ValueError as exc:
        print(f"Error collecting private artifacts: {exc}", file=sys.stderr)
        sys.exit(1)

    for m in missing:
        print(f"Warn: artifact pattern matched 0 files: {m}", file=sys.stderr)

    if not files:
        print("Matched 0 artifact files; skipping private artifact upload.")
        return

    archive_name = build_archive_name(job_id, commit_sha, run_id)
    with tempfile.TemporaryDirectory(prefix="ci-private-art-") as tmpdir:
        archive_path = os.path.join(tmpdir, archive_name)
        size_bytes = create_tar_gz(files, archive_path)
        result = upload_archive_and_prune(
            repo=repo,
            tag=tag,
            archive_path=archive_path,
            archive_name=archive_name,
            max_assets=max_assets,
            api_call=lambda method, url, body: gh_json(token, method, url, body),
            upload_call=lambda url, data: gh_upload_binary(token, url, data),
        )

    download_cmd = f"gh release download {tag} --repo {repo} -p {archive_name}"
    print(
        f"Uploaded private artifact '{archive_name}' "
        f"({len(files)} file(s), {size_bytes / 1024:.1f} KiB) "
        f"to draft release '{tag}' in {repo}."
    )
    if result["pruned"]:
        print(f"Pruned {len(result['pruned'])} old artifact(s) exceeding retention limit ({max_assets}).")
    print(f"Download command:\n  {download_cmd}")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "")
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as sf:
                sf.write(
                    f"\n### Private Artifact Uploaded (`{job_id}`)\n\n"
                    f"- Archive: `{archive_name}` ({len(files)} file(s), {size_bytes / 1024:.1f} KiB)\n"
                    f"- Download:\n\n```sh\n{download_cmd}\n```\n"
                )
        except Exception:
            pass


if __name__ == "__main__":
    main()
