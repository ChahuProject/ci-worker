#!/usr/bin/env python3
"""Generate unified SHA256SUMS.txt and publish GitHub Release + assets to TARGET_REPO.

Supports five execution modes via `--mode` implementing a Draft -> Preview -> Latest lifecycle:
  - `open`:            Idempotently create (or reuse) private + public mirror releases initially as Draft (`draft=true`).
  - `upload`:          Immediately upload newly produced assets for a build target and record SHA-256 metadata.
  - `promote-preview`: Idempotently promote Draft releases to Preview (`draft=false, prerelease=true`) once the first platform completes.
  - `finalize`:        Merge per-target SHA-256 metadata, upload unified SHA256SUMS.txt, promote to Latest if all targets succeeded, and write summary.
  - `full`:            Legacy single-shot mode (create releases, compute SHA256SUMS.txt, upload all assets).
"""
import argparse
import base64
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
        if name == "SHA256SUMS.txt" or name.endswith(".sha256") or name.startswith("."):
            continue
        digest = compute_sha256(full)
        size = os.path.getsize(full)
        entries.append((name, size, digest))

    if not entries:
        raise ValueError(f"No release deliverable files found in '{assets_dir}'")

    sums_path = os.path.join(assets_dir, "SHA256SUMS.txt")
    write_sha256sums_file(sums_path, entries)
    return sums_path, entries


def write_sha256sums_file(sums_path: str, entries: list[tuple[str, int, str]]) -> str:
    parent = os.path.dirname(os.path.abspath(sums_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(sums_path, "w", encoding="utf-8", newline="\n") as f:
        for name, _, digest in entries:
            f.write(f"{digest}  {name}\n")
    return sums_path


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
_CONTENT_ADDRESSED_ASSET_RE = re.compile(
    r"^(?:file-.+-[0-9a-f]{12}\.pjlz|delta-.+-[0-9a-f]{8}-to-[0-9a-f]{8}\.pjdelta)$",
    re.IGNORECASE,
)


def is_content_addressed_asset_name(name: str) -> bool:
    """Return True if an asset filename embeds a content hash (safe to deduplicate on HTTP 422)."""
    return bool(_CONTENT_ADDRESSED_ASSET_RE.match(os.path.basename(str(name or "").strip())))


def build_upload_base_url(repo: str, release_id: str | int) -> str:
    return f"https://uploads.github.com/repos/{repo}/releases/{release_id}/assets"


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
                    if is_content_addressed_asset_name(name):
                        print(
                            f"Info: content-addressed asset '{name}' already exists on release; "
                            "skipping duplicate upload.",
                            flush=True,
                        )
                        return {"name": name, "state": "uploaded", "deduplicated": True}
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


def find_existing_release(token: str, repo: str, tag: str, *, include_drafts: bool = True) -> dict | None:
    """Locate an existing GitHub Release for `tag` (published or draft)."""
    quoted_tag = urllib.parse.quote(tag, safe="")
    try:
        rel = gh(token, "GET", f"https://api.github.com/repos/{repo}/releases/tags/{quoted_tag}")
        if isinstance(rel, dict) and rel.get("id") is not None:
            return rel
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
    except Exception:
        pass

    if include_drafts:
        try:
            releases = gh(token, "GET", f"https://api.github.com/repos/{repo}/releases?per_page=30")
            if isinstance(releases, list):
                for rel in releases:
                    if isinstance(rel, dict) and str(rel.get("tag_name") or "").strip() == tag:
                        return rel
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
    return None


def ensure_release(token: str, repo: str, payload: dict) -> tuple[dict, bool]:
    """Ensure a GitHub Release exists for `payload['tag_name']`; return (release_obj, created)."""
    tag = str(payload["tag_name"]).strip()
    existing = find_existing_release(token, repo, tag, include_drafts=True)
    if existing is not None:
        return existing, False
    created = gh(token, "POST", f"https://api.github.com/repos/{repo}/releases", payload)
    return created, True


def promote_release_to_preview(
    token: str,
    repo: str,
    release_id: str | int,
    *,
    label: str = "private",
) -> bool:
    """Idempotently promote a Draft GitHub Release to Preview (draft=False, prerelease=True).

    Returns True if the release was patched from draft to preview, or False if it was already non-draft.
    """
    url = f"https://api.github.com/repos/{repo}/releases/{release_id}"
    current = gh(token, "GET", url)
    if not isinstance(current, dict):
        raise RuntimeError(f"Unexpected response querying {label} release {repo}#{release_id}")
    if not bool(current.get("draft")):
        print(
            f"{label.capitalize()} release (id={release_id}) on {repo} is already published "
            f"(draft=False, prerelease={bool(current.get('prerelease'))}); skipping promote-preview."
        )
        return False
    gh(token, "PATCH", url, {"draft": False, "prerelease": True})
    print(
        f"Promoted {label} release (id={release_id}) on {repo} from Draft to Preview "
        "(draft=False, prerelease=True)."
    )
    return True


def promote_release_to_latest(
    token: str,
    repo: str,
    release_id: str | int,
    *,
    label: str = "private",
) -> dict:
    """Promote a GitHub Release to official Latest (draft=False, prerelease=False, make_latest='true')."""
    url = f"https://api.github.com/repos/{repo}/releases/{release_id}"
    patched = gh(
        token,
        "PATCH",
        url,
        {"draft": False, "prerelease": False, "make_latest": "true"},
    )
    print(
        f"Promoted {label} release (id={release_id}) on {repo} to Latest "
        "(draft=False, prerelease=False, make_latest='true')."
    )
    return patched if isinstance(patched, dict) else {}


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


def _write_github_outputs(outputs: dict[str, str]) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT", "").strip()
    if not out_path:
        return
    with open(out_path, "a", encoding="utf-8", newline="\n") as f:
        for key, value in outputs.items():
            clean = str(value).replace("\r", "").replace("\n", "")
            f.write(f"{key}={clean}\n")


def _encode_b64_utf8(text: str) -> str:
    if not text:
        return ""
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _decode_b64_utf8(encoded: str) -> str:
    raw = (encoded or "").strip()
    if not raw:
        return ""
    return base64.b64decode(raw.encode("ascii")).decode("utf-8")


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
    partial_failure: bool = False,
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
    if partial_failure:
        lines.append("- **Status**: `⚠️ Partial release (one or more build targets failed; succeeded assets are already live)`")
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


def _load_target_meta(meta_file: str) -> dict[str, dict]:
    if not os.path.isfile(meta_file):
        return {}
    with open(meta_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict) and isinstance(data.get("assets"), dict):
        return dict(data["assets"])
    return {}


def _save_target_meta(meta_file: str, target_id: str, assets_map: dict[str, dict]) -> None:
    parent = os.path.dirname(os.path.abspath(meta_file))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{meta_file}.tmp"
    payload = {
        "target_id": target_id,
        "assets": assets_map,
    }
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(payload, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp_path, meta_file)


def collect_merged_meta_entries(meta_dir: str) -> list[tuple[str, int, str]]:
    """Collect and merge per-target asset metadata JSON files into sorted (name, size, sha256) tuples."""
    merged: dict[str, tuple[int, str]] = {}
    if not os.path.isdir(meta_dir):
        return []
    for root, _, filenames in os.walk(meta_dir):
        for fname in sorted(filenames):
            if not (fname.startswith("assets-") and fname.endswith(".json")):
                continue
            fpath = os.path.join(root, fname)
            with open(fpath, "r", encoding="utf-8") as f:
                doc = json.load(f)
            assets = doc.get("assets") if isinstance(doc, dict) else None
            if not isinstance(assets, dict):
                continue
            for name, info in assets.items():
                if not isinstance(info, dict):
                    continue
                size = int(info.get("size", 0))
                sha256 = str(info.get("sha256") or "").strip()
                if name and sha256:
                    merged[name] = (size, sha256)
    return [(name, merged[name][0], merged[name][1]) for name in sorted(merged.keys())]


def run_open() -> None:
    """Create (or reuse) private + public mirror GitHub Releases before target builds start."""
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
    public_release_repo = decode_public_release_repo(
        os.environ.get("PUBLIC_RELEASE_REPO", ""),
        os.environ.get("PUBLIC_RELEASE_REPO_B64", ""),
    )
    has_public_mirror = bool(public_release_repo and public_release_repo.lower() != repo.lower())

    if dry_run:
        public_notes_preview = ""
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
        _write_github_outputs({
            "release_id": "",
            "mirror_release_id": "",
            "public_notes_preview_b64": _encode_b64_utf8(public_notes_preview),
        })
        print("Dry-run: skipped opening GitHub Release (notes sanitization verified).")
        return

    # Always create releases initially as Draft (draft=True) so clients never see an empty shell
    # before the first platform finishes uploading its primary + delta assets.
    payload = build_release_payload(
        tag=tag,
        sha=sha,
        name=release_name,
        draft=True,
        prerelease=is_prerelease,
        release_notes=release_notes,
    )
    print(
        f"Ensuring GitHub Release {tag} on {repo} "
        f"(initial draft=True, requested_draft={is_draft}, prerelease={is_prerelease})..."
    )
    release, created = ensure_release(token, repo, payload)
    release_id = str(release.get("id") or "").strip()
    if not release_id:
        raise RuntimeError(f"GitHub Release response for {tag} missing numeric id")
    action_label = "Created" if created else "Reusing existing"
    print(f"{action_label} Release (id={release_id}): {release.get('html_url', '')}")

    mirror_release_id = ""
    public_notes_preview = ""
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
            draft=True,
            prerelease=is_prerelease,
            release_notes=mirror_notes,
            allow_auto_generate=False,
        )
        print(
            f"Ensuring Public Mirror Release {tag} on {public_release_repo} "
            f"(initial draft=True, requested_draft={is_draft}, prerelease={is_prerelease})..."
        )
        mirror_release, mirror_created = ensure_release(token, public_release_repo, mirror_payload)
        mirror_release_id = str(mirror_release.get("id") or "").strip()
        if not mirror_release_id:
            raise RuntimeError(f"Public Mirror Release response for {tag} missing numeric id")
        m_label = "Created" if mirror_created else "Reusing existing"
        print(f"{m_label} Public Mirror Release (id={mirror_release_id}): {mirror_release.get('html_url', '')}")

    # Only emit numeric IDs and sanitized base64 preview to GITHUB_OUTPUT (never leak private TARGET_REPO).
    _write_github_outputs({
        "release_id": release_id,
        "mirror_release_id": mirror_release_id,
        "public_notes_preview_b64": _encode_b64_utf8(public_notes_preview),
    })


def run_upload() -> None:
    """Immediately upload any newly produced assets in ASSETS_DIR and persist target SHA-256 metadata."""
    repo = os.environ["TARGET_REPO"].strip()
    token = os.environ["TARGET_TOKEN"].strip()
    dry_run = os.environ.get("DRY_RUN", "false").strip().lower() == "true"
    assets_dir = os.environ.get("ASSETS_DIR", "release-assets").strip()
    target_id = os.environ.get("TARGET_ID", "default").strip() or "default"
    meta_dir = os.environ.get("META_DIR", "release-meta").strip() or "release-meta"
    stage_label = os.environ.get("UPLOAD_STAGE", "assets").strip() or "assets"
    release_id = os.environ.get("RELEASE_ID", "").strip()
    mirror_release_id = os.environ.get("MIRROR_RELEASE_ID", "").strip()
    public_release_repo = decode_public_release_repo(
        os.environ.get("PUBLIC_RELEASE_REPO", ""),
        os.environ.get("PUBLIC_RELEASE_REPO_B64", ""),
    )
    has_public_mirror = bool(public_release_repo and public_release_repo.lower() != repo.lower())

    if not os.path.isdir(assets_dir):
        raise ValueError(f"Assets directory does not exist: '{assets_dir}'")

    meta_file = os.path.join(meta_dir, f"assets-{target_id}.json")
    recorded = _load_target_meta(meta_file)

    new_files: list[tuple[str, str, int, str]] = []
    for name in sorted(os.listdir(assets_dir)):
        full = os.path.join(assets_dir, name)
        if not os.path.isfile(full):
            continue
        if name == "SHA256SUMS.txt" or name.endswith(".sha256") or name.startswith("."):
            continue
        size = os.path.getsize(full)
        digest = compute_sha256(full)
        prev = recorded.get(name)
        if prev and prev.get("sha256") == digest and int(prev.get("size", -1)) == size:
            continue
        new_files.append((name, full, size, digest))

    if not new_files:
        print(f"No new files to upload for target '{target_id}' stage '{stage_label}'.")
        _save_target_meta(meta_file, target_id, recorded)
        return

    if not dry_run:
        if not release_id:
            raise ValueError("RELEASE_ID is required for immediate upload when DRY_RUN=false")
        upload_base = build_upload_base_url(repo, release_id)
        mirror_upload_base = (
            build_upload_base_url(public_release_repo, mirror_release_id)
            if (has_public_mirror and mirror_release_id)
            else None
        )
        upload_tasks: list[dict] = []
        for fname, fp, fsize, _ in new_files:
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
        print(
            f"Immediately uploaded {len(new_files)} {stage_label} file(s) for '{target_id}' "
            f"(before post-job cache save)."
        )
    else:
        print(f"Dry-run: recorded {len(new_files)} {stage_label} file(s) for '{target_id}' (upload skipped).")

    for fname, _, fsize, digest in new_files:
        recorded[fname] = {"name": fname, "size": fsize, "sha256": digest}
    _save_target_meta(meta_file, target_id, recorded)


def run_promote_preview() -> None:
    """Idempotently promote Draft releases to Preview (draft=False, prerelease=True) after platform upload."""
    repo = os.environ["TARGET_REPO"].strip()
    token = os.environ["TARGET_TOKEN"].strip()
    is_draft = os.environ.get("IS_DRAFT", "false").strip().lower() == "true"
    dry_run = os.environ.get("DRY_RUN", "false").strip().lower() == "true"
    release_id = os.environ.get("RELEASE_ID", "").strip()
    mirror_release_id = os.environ.get("MIRROR_RELEASE_ID", "").strip()
    target_id = os.environ.get("TARGET_ID", "default").strip() or "default"
    public_release_repo = decode_public_release_repo(
        os.environ.get("PUBLIC_RELEASE_REPO", ""),
        os.environ.get("PUBLIC_RELEASE_REPO_B64", ""),
    )
    has_public_mirror = bool(public_release_repo and public_release_repo.lower() != repo.lower())

    if dry_run:
        print(f"Dry-run: skipping promote-preview for target '{target_id}'.")
        return
    if is_draft:
        print(f"Draft mode requested (IS_DRAFT=true): keeping release as Draft for target '{target_id}'.")
        return
    if not release_id:
        raise ValueError("RELEASE_ID is required for promote-preview when DRY_RUN=false")

    promote_release_to_preview(token, repo, release_id, label="private")
    if has_public_mirror and mirror_release_id:
        promote_release_to_preview(token, public_release_repo, mirror_release_id, label="mirror")


def run_finalize() -> None:
    """Merge per-target SHA-256 metadata, upload SHA256SUMS.txt, and render release summary."""
    repo = os.environ["TARGET_REPO"].strip()
    token = os.environ["TARGET_TOKEN"].strip()
    tag = os.environ["RELEASE_TAG"].strip()
    sha = os.environ["RELEASE_SHA"].strip()
    is_prerelease = os.environ.get("IS_PRERELEASE", "false").strip().lower() == "true"
    is_draft = os.environ.get("IS_DRAFT", "false").strip().lower() == "true"
    dry_run = os.environ.get("DRY_RUN", "false").strip().lower() == "true"
    release_id = os.environ.get("RELEASE_ID", "").strip()
    mirror_release_id = os.environ.get("MIRROR_RELEASE_ID", "").strip()
    notes_source = os.environ.get("RELEASE_NOTES_SOURCE", "").strip() or "auto_fallback"
    public_notes_preview = _decode_b64_utf8(os.environ.get("PUBLIC_NOTES_PREVIEW_B64", "")) or None
    meta_dir = os.environ.get("META_DIR", "release-meta").strip() or "release-meta"
    out_dir = os.environ.get("FINALIZE_OUT_DIR", "release-finalize").strip() or "release-finalize"
    partial_failure = os.environ.get("BUILD_FAILED", "false").strip().lower() == "true"
    public_release_repo = decode_public_release_repo(
        os.environ.get("PUBLIC_RELEASE_REPO", ""),
        os.environ.get("PUBLIC_RELEASE_REPO_B64", ""),
    )
    has_public_mirror = bool(public_release_repo and public_release_repo.lower() != repo.lower())

    entries = collect_merged_meta_entries(meta_dir)
    if not entries:
        if partial_failure:
            print("Error: no build targets succeeded and no release assets were produced.", file=sys.stderr)
            sys.exit(1)
        raise ValueError(f"No release asset metadata found in '{meta_dir}'")

    sums_path = os.path.join(out_dir, "SHA256SUMS.txt")
    write_sha256sums_file(sums_path, entries)
    print(f"Generated {sums_path} covering {len(entries)} deliverable(s) from per-target metadata.")

    release_url: str | None = None
    mirror_release_url: str | None = None
    if not dry_run:
        if not release_id:
            raise ValueError("RELEASE_ID is required to finalize release when DRY_RUN=false")
        sums_size = os.path.getsize(sums_path)
        upload_tasks: list[dict] = [
            {
                "label": "private",
                "repo": repo,
                "release_id": release_id,
                "upload_base_url": build_upload_base_url(repo, release_id),
                "file_path": sums_path,
                "name": "SHA256SUMS.txt",
                "size": sums_size,
            }
        ]
        release_url = f"https://github.com/{repo}/releases/tag/{tag}"
        if has_public_mirror and mirror_release_id:
            upload_tasks.append(
                {
                    "label": "mirror",
                    "repo": public_release_repo,
                    "release_id": mirror_release_id,
                    "upload_base_url": build_upload_base_url(public_release_repo, mirror_release_id),
                    "file_path": sums_path,
                    "name": "SHA256SUMS.txt",
                    "size": sums_size,
                }
            )
            mirror_release_url = f"https://github.com/{public_release_repo}/releases/tag/{tag}"
        upload_assets_concurrently(token, upload_tasks, max_workers=UPLOAD_MAX_WORKERS)
        if not partial_failure and not is_draft and not is_prerelease:
            promote_release_to_latest(token, repo, release_id, label="private")
            if has_public_mirror and mirror_release_id:
                promote_release_to_latest(token, public_release_repo, mirror_release_id, label="mirror")

    write_summary(
        repo=repo,
        tag=tag,
        sha=sha,
        dry_run=dry_run,
        draft=is_draft,
        prerelease=is_prerelease,
        release_url=release_url,
        entries=entries,
        mirror_release_url=mirror_release_url,
        notes_source=notes_source,
        public_notes_preview=public_notes_preview,
        partial_failure=partial_failure,
    )
    if partial_failure:
        print(
            f"Release {tag} finalized with {len(entries)} succeeded asset(s), "
            "but at least one build target failed.",
            file=sys.stderr,
        )
        sys.exit(1)
    print(f"Release {tag} finalized successfully with {len(entries)} asset(s) + SHA256SUMS.txt.")


def run_full() -> None:
    """Legacy single-shot publish: create releases, compute SHA256SUMS.txt, and upload all assets."""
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


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(description="Publish GitHub Release assets (progressive or single-shot).")
    parser.add_argument(
        "--mode",
        choices=("full", "open", "upload", "promote-preview", "finalize"),
        default="full",
        help=(
            "Execution phase: open draft release early, upload target assets immediately, "
            "promote-preview on first completed platform, finalize SHA256SUMS & promote to Latest, or full."
        ),
    )
    args = parser.parse_args(argv if argv is not None else [])
    if args.mode == "open":
        run_open()
    elif args.mode == "upload":
        run_upload()
    elif args.mode == "promote-preview":
        run_promote_preview()
    elif args.mode == "finalize":
        run_finalize()
    else:
        run_full()


if __name__ == "__main__":
    main(sys.argv[1:])
