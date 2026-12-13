#!/usr/bin/env python3
"""Generate unified SHA256SUMS.txt and publish GitHub Release + assets to TARGET_REPO."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import email.utils
import hashlib
import json
import mimetypes
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from resolve_release import decode_public_release_repo
from resolve_worker import gh
from sanitize_release_notes import (
    PublicNotesLeakError,
    assert_public_notes_clean,
    decode_notes_config,
    decode_release_notes,
    resolve_notes_config,
    sanitize_public_notes,
)


def compute_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def generate_sha256sums(assets_dir: str) -> tuple[str, list[tuple[str, int, str]]]:
    """Generate SHA256SUMS.txt for all deliverable files in assets_dir.

    Returns (checksums_path, [(filename, size_bytes, sha256_hex), ...]).
    """
    entries: list[tuple[str, int, str]] = []
    for name in sorted(os.listdir(assets_dir)):
        full = os.path.join(assets_dir, name)
        if not os.path.isfile(full):
            continue
        if name == "SHA256SUMS.txt" or name.endswith(".sha256"):
            continue
        digest = compute_sha256(full)
        size = os.path.getsize(full)
        entries.append((name, size, digest))

    if not entries:
        raise ValueError(f"No release deliverable files found in '{assets_dir}'")

    sums_path = os.path.join(assets_dir, "SHA256SUMS.txt")
    with open(sums_path, "w", encoding="utf-8", newline="\n") as f:
        for name, _, digest in entries:
            f.write(f"{digest}  {name}\n")
    return sums_path, entries


def guess_content_type(filename: str) -> str:
    lower = filename.lower()
    if lower.endswith(".zip"):
        return "application/zip"
    if lower.endswith(".exe") or lower.endswith(".msi"):
        return "application/octet-stream"
    if lower.endswith(".tar.gz") or lower.endswith(".tgz"):
        return "application/gzip"
    if lower.endswith(".json"):
        return "application/json; charset=utf-8"
    if lower.endswith(".txt") or lower.endswith(".sha256"):
        return "text/plain; charset=utf-8"
    ctype, _ = mimetypes.guess_type(filename)
    return ctype or "application/octet-stream"


UPLOAD_MAX_WORKERS = 6
DEFAULT_UPLOAD_RETRIES = 4
_UPLOAD_URL_RE = re.compile(r"/repos/([^/]+/[^/]+)/releases/(\d+)/assets(?:/|$)")


def _parse_repo_and_release_id(upload_base_url: str) -> tuple[str, str]:
    m = _UPLOAD_URL_RE.search(str(upload_base_url or ""))
    if not m:
        return "", ""
    return m.group(1), m.group(2)


def _is_already_exists_422(err_body: str) -> bool:
    text = (err_body or "").strip()
    if not text:
        return False
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            for item in parsed.get("errors") or []:
                if isinstance(item, dict) and str(item.get("code") or "").lower() == "already_exists":
                    return True
    except (ValueError, TypeError):
        pass
    return "already_exists" in text.lower()


def _delete_existing_release_asset(token: str, repo: str, release_id: str | int, asset_name: str) -> bool:
    """Query existing assets on a release and delete any matching `asset_name` (idempotent 422 recovery)."""
    assets = gh(token, "GET", f"https://api.github.com/repos/{repo}/releases/{release_id}/assets?per_page=100")
    if not isinstance(assets, list):
        return False
    deleted = False
    for asset in assets:
        if isinstance(asset, dict) and str(asset.get("name") or "") == asset_name:
            asset_id = asset.get("id")
            if asset_id is not None:
                gh(token, "DELETE", f"https://api.github.com/repos/{repo}/releases/assets/{asset_id}")
                deleted = True
    return deleted


def _parse_retry_after(raw_header: str | None, *, max_delay: float = 60.0) -> float | None:
    raw = str(raw_header or "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
        return min(max(val, 0.5), max_delay)
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return min(max(delta, 0.5), max_delay)
    except (TypeError, ValueError):
        return None


def _compute_retry_delay(
    attempt: int,
    retry_after: str | None = None,
    *,
    base_delay: float = 2.0,
    max_delay: float = 60.0,
) -> float:
    parsed = _parse_retry_after(retry_after, max_delay=max_delay)
    if parsed is not None:
        return parsed
    exp_delay = min(base_delay * (2 ** max(attempt - 1, 0)), max_delay)
    return exp_delay + random.uniform(0.0, 1.0)


def upload_asset_with_retry(
    token: str,
    upload_base_url: str,
    file_path: str,
    retries: int = DEFAULT_UPLOAD_RETRIES,
    *,
    repo: str = "",
    release_id: str | int | None = None,
    sleep_fn=time.sleep,
):
    name = os.path.basename(file_path)
    url = f"{upload_base_url}?name={urllib.parse.quote(name)}"
    content_type = guess_content_type(name)
    parsed_repo, parsed_rid = _parse_repo_and_release_id(upload_base_url)
    eff_repo = (repo or "").strip() or parsed_repo
    eff_rid = str(release_id).strip() if release_id is not None and str(release_id).strip() else parsed_rid

    payload: bytes | None = None
    try:
        with open(file_path, "rb") as f:
            payload = f.read()
        content_length = str(len(payload))

        for attempt in range(1, retries + 1):
            req = None
            try:
                req = urllib.request.Request(
                    url,
                    data=payload,
                    method="POST",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28",
                        "Content-Type": content_type,
                        "Content-Length": content_length,
                    },
                )
                with urllib.request.urlopen(req, timeout=180) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                req = None
                err_body = ""
                try:
                    err_body = e.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                code = int(getattr(e, "code", 0) or 0)

                if code == 422 and _is_already_exists_422(err_body):
                    if attempt == retries:
                        raise
                    deleted = False
                    if eff_repo and eff_rid:
                        try:
                            deleted = _delete_existing_release_asset(token, eff_repo, eff_rid, name)
                        except Exception as del_exc:
                            print(
                                f"Warn: failed to delete existing asset '{name}' on {eff_repo}#{eff_rid} ({del_exc})",
                                file=sys.stderr,
                            )
                    wait_s = _compute_retry_delay(attempt, base_delay=1.0)
                    print(
                        f"Warn: upload '{name}' hit HTTP 422 already_exists (deleted_existing={deleted}); "
                        f"retrying attempt {attempt + 1}/{retries} in {wait_s:.1f}s...",
                        file=sys.stderr,
                    )
                    sleep_fn(wait_s)
                    continue

                if code in (429, 403) or 500 <= code < 600:
                    if attempt == retries:
                        raise
                    retry_after = e.headers.get("Retry-After") if e.headers else None
                    wait_s = _compute_retry_delay(attempt, retry_after)
                    print(
                        f"Warn: upload '{name}' attempt {attempt}/{retries} failed with HTTP {code} "
                        f"(Retry-After={retry_after or '-'}); retrying in {wait_s:.1f}s...",
                        file=sys.stderr,
                    )
                    sleep_fn(wait_s)
                    continue

                raise
            except Exception as e:
                req = None
                if attempt == retries:
                    raise
                wait_s = _compute_retry_delay(attempt)
                print(
                    f"Warn: upload '{name}' attempt {attempt}/{retries} failed ({e}); "
                    f"retrying in {wait_s:.1f}s...",
                    file=sys.stderr,
                )
                sleep_fn(wait_s)
    finally:
        payload = None


def upload_assets_concurrently(
    token: str,
    tasks: list[dict],
    *,
    max_workers: int = UPLOAD_MAX_WORKERS,
    uploader=None,
) -> list[dict]:
    """Upload release assets across private/mirror releases concurrently, largest files first."""
    if not tasks:
        return []
    ordered = sorted(
        tasks,
        key=lambda t: (
            -int(t.get("size", 0)),
            str(t.get("name") or os.path.basename(t["file_path"])),
            str(t.get("label") or ""),
        ),
    )
    upload_fn = uploader or upload_asset_with_retry
    workers = max(1, min(int(max_workers), len(ordered)))
    print(
        f"Uploading {len(ordered)} asset task(s) concurrently (max_workers={workers}, largest-first)...",
        flush=True,
    )

    def _run_one(task: dict) -> dict:
        fp = task["file_path"]
        fname = str(task.get("name") or os.path.basename(fp))
        size_mib = int(task.get("size", 0)) / (1024 * 1024)
        label = str(task.get("label") or "asset")
        print(f"Uploading {label} asset: {fname} ({size_mib:.2f} MiB)...", flush=True)
        return upload_fn(
            token,
            task["upload_base_url"],
            fp,
            repo=str(task.get("repo") or ""),
            release_id=task.get("release_id"),
        )

    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {pool.submit(_run_one, task): task for task in ordered}
        for fut in as_completed(future_map):
            task = future_map[fut]
            try:
                results.append(fut.result())
            except Exception as exc:
                fname = str(task.get("name") or os.path.basename(task["file_path"]))
                label = str(task.get("label") or "asset")
                print(f"Error: failed to upload {label} asset '{fname}': {exc}", file=sys.stderr)
                raise
    return results


def build_release_payload(
    *,
    tag: str,
    sha: str | None,
    name: str,
    draft: bool,
    prerelease: bool,
    release_notes: str,
    allow_auto_generate: bool = True,
) -> dict:
    payload: dict = {
        "tag_name": tag,
        "name": name,
        "draft": draft,
        "prerelease": prerelease,
    }
    if sha and sha.strip():
        payload["target_commitish"] = sha.strip()
    notes = (release_notes or "").strip()
    if notes:
        payload["body"] = notes
        payload["generate_release_notes"] = False
    elif allow_auto_generate:
        payload["generate_release_notes"] = True
    else:
        raise ValueError("Public mirror release notes cannot be empty when allow_auto_generate=False")
    return payload


def resolve_public_mirror_notes(
    *,
    curated_notes: str,
    notes_source: str,
    private_release_body: str,
    private_repo: str,
    notes_cfg: dict | None = None,
) -> str:
    """Produce and hard-audit public mirror release notes (dual-track isolation).

    Never passes raw private release bodies or enables GitHub auto-generated notes
    on public_release_repo. Always enforces assert_public_notes_clean before return.
    """
    eff_cfg = resolve_notes_config(notes_cfg) if notes_cfg is not None else resolve_notes_config({})
    public_mode = eff_cfg["public_mode"]
    source = (notes_source or "").strip().lower()
    curated_text = (curated_notes or "").strip()
    has_curated = bool(curated_text and source != "auto_fallback")

    if has_curated and public_mode != "sanitized_auto":
        final_notes = curated_text
    else:
        if public_mode == "curated_only":
            raise ValueError(
                "[release.notes].public_mode='curated_only' forbids auto-generated fallback notes "
                "for public_release_repo."
            )
        raw_input = curated_text if (has_curated and public_mode == "sanitized_auto") else (private_release_body or "")
        final_notes = sanitize_public_notes(raw_input, private_repo=private_repo, cfg=eff_cfg)

    assert_public_notes_clean(final_notes, private_repo=private_repo, cfg=eff_cfg)
    return final_notes


def write_summary(
    *,
    repo: str,
    tag: str,
    sha: str,
    dry_run: bool,
    draft: bool,
    prerelease: bool,
    release_url: str | None,
    entries: list[tuple[str, int, str]],
    mirror_release_url: str | None = None,
    notes_source: str | None = None,
    public_notes_preview: str | None = None,
):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    lines = [
        f"## Cloud Release Summary (`{tag}`)",
        "",
        f"- **Target Repo**: `{repo}`",
        f"- **Commit SHA**: `{sha}`",
        f"- **Mode**: `{'DRY RUN (no tag/release created)' if dry_run else ('Draft Release' if draft else 'Published Release')}`",
        f"- **Prerelease**: `{prerelease}`",
    ]
    if release_url:
        lines.append(f"- **Release URL**: {release_url}")
    if mirror_release_url:
        lines.append(f"- **Public Mirror Release URL**: {mirror_release_url}")
    lines.extend([
        "",
        "| File | Size | SHA-256 |",
        "| :--- | ---: | :--- |",
    ])
    for name, size, digest in entries:
        lines.append(f"| `{name}` | {size / (1024 * 1024):.2f} MiB | `{digest}` |")
    if notes_source:
        lines.append("")
        lines.append(f"- **Release Notes Source**: `{notes_source}`")
    if public_notes_preview:
        lines.extend([
            "",
            "### Public Mirror Release Notes Preview",
            "",
            public_notes_preview.strip(),
        ])
    text = "\n".join(lines) + "\n"
    print("\n" + text, flush=True)
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(text)


def main():
    repo = os.environ["TARGET_REPO"].strip()
    token = os.environ["TARGET_TOKEN"].strip()
    tag = os.environ["RELEASE_TAG"].strip()
    release_name = os.environ.get("RELEASE_NAME", tag).strip() or tag
    sha = os.environ["RELEASE_SHA"].strip()
    is_prerelease = os.environ.get("IS_PRERELEASE", "false").strip().lower() == "true"
    is_draft = os.environ.get("IS_DRAFT", "false").strip().lower() == "true"
    dry_run = os.environ.get("DRY_RUN", "false").strip().lower() == "true"
    release_notes = decode_release_notes(
        os.environ.get("RELEASE_NOTES", ""),
        os.environ.get("RELEASE_NOTES_B64", ""),
    )
    notes_source = os.environ.get("RELEASE_NOTES_SOURCE", "").strip() or (
        "explicit_input" if release_notes.strip() else "auto_fallback"
    )
    notes_cfg = decode_notes_config(
        os.environ.get("NOTES_CONFIG_JSON", ""),
        os.environ.get("NOTES_CONFIG_B64", ""),
    )
    assets_dir = os.environ.get("ASSETS_DIR", "release-assets").strip()
    public_release_repo = decode_public_release_repo(
        os.environ.get("PUBLIC_RELEASE_REPO", ""),
        os.environ.get("PUBLIC_RELEASE_REPO_B64", ""),
    )
    has_public_mirror = bool(public_release_repo and public_release_repo.lower() != repo.lower())

    sums_path, entries = generate_sha256sums(assets_dir)
    print(f"Generated {sums_path} covering {len(entries)} deliverable(s).")

    if dry_run:
        public_notes_preview: str | None = None
        if has_public_mirror:
            try:
                public_notes_preview = resolve_public_mirror_notes(
                    curated_notes=release_notes,
                    notes_source=notes_source,
                    private_release_body="",
                    private_repo=repo,
                    notes_cfg=notes_cfg,
                )
            except (PublicNotesLeakError, ValueError) as exc:
                print(f"Error: {exc}", file=sys.stderr)
                sys.exit(1)
        write_summary(
            repo=repo,
            tag=tag,
            sha=sha,
            dry_run=True,
            draft=is_draft,
            prerelease=is_prerelease,
            release_url=None,
            entries=entries,
            notes_source=notes_source,
            public_notes_preview=public_notes_preview,
        )
        print("Dry-run complete: skipped Git tag and GitHub Release creation.")
        return

    payload = build_release_payload(
        tag=tag,
        sha=sha,
        name=release_name,
        draft=is_draft,
        prerelease=is_prerelease,
        release_notes=release_notes,
    )
    print(f"Creating GitHub Release {tag} on {repo} (draft={is_draft}, prerelease={is_prerelease})...")
    release = gh(token, "POST", f"https://api.github.com/repos/{repo}/releases", payload)
    release_url = release.get("html_url", "")
    release_id = release.get("id")
    upload_base = str(release["upload_url"]).split("{", 1)[0]
    print(f"Created Release: {release_url}")

    mirror_release_url: str | None = None
    mirror_release_id = None
    mirror_upload_base: str | None = None
    public_notes_preview: str | None = None
    if has_public_mirror:
        try:
            mirror_notes = resolve_public_mirror_notes(
                curated_notes=release_notes,
                notes_source=notes_source,
                private_release_body=str(release.get("body") or ""),
                private_repo=repo,
                notes_cfg=notes_cfg,
            )
        except (PublicNotesLeakError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
        public_notes_preview = mirror_notes
        mirror_payload = build_release_payload(
            tag=tag,
            sha=None,
            name=release_name,
            draft=is_draft,
            prerelease=is_prerelease,
            release_notes=mirror_notes,
            allow_auto_generate=False,
        )
        print(
            f"Creating Public Mirror Release {tag} on {public_release_repo} "
            f"(draft={is_draft}, prerelease={is_prerelease})..."
        )
        mirror_release = gh(
            token,
            "POST",
            f"https://api.github.com/repos/{public_release_repo}/releases",
            mirror_payload,
        )
        mirror_release_url = mirror_release.get("html_url", "")
        mirror_release_id = mirror_release.get("id")
        mirror_upload_base = str(mirror_release["upload_url"]).split("{", 1)[0]
        print(f"Created Public Mirror Release: {mirror_release_url}")

    upload_files = sorted(
        os.path.join(assets_dir, name)
        for name in os.listdir(assets_dir)
        if os.path.isfile(os.path.join(assets_dir, name))
    )
    upload_tasks: list[dict] = []
    for fp in upload_files:
        fname = os.path.basename(fp)
        fsize = os.path.getsize(fp)
        upload_tasks.append(
            {
                "label": "private",
                "repo": repo,
                "release_id": release_id,
                "upload_base_url": upload_base,
                "file_path": fp,
                "name": fname,
                "size": fsize,
            }
        )
        if mirror_upload_base:
            upload_tasks.append(
                {
                    "label": "mirror",
                    "repo": public_release_repo,
                    "release_id": mirror_release_id,
                    "upload_base_url": mirror_upload_base,
                    "file_path": fp,
                    "name": fname,
                    "size": fsize,
                }
            )

    upload_assets_concurrently(token, upload_tasks, max_workers=UPLOAD_MAX_WORKERS)

    write_summary(
        repo=repo,
        tag=tag,
        sha=sha,
        dry_run=False,
        draft=is_draft,
        prerelease=is_prerelease,
        release_url=release_url,
        entries=entries,
        mirror_release_url=mirror_release_url,
        notes_source=notes_source,
        public_notes_preview=public_notes_preview,
    )
    print(f"Release {tag} published successfully with {len(upload_files)} asset(s).")


if __name__ == "__main__":
    main()
