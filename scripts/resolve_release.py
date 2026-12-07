#!/usr/bin/env python3
"""Resolve target commit, release version, and `[release]` manifest into dynamic GHA matrices."""
import hashlib
import json
import os
import re
import sys
import tomllib
import urllib.error

from resolve_worker import (
    detect_toolchain,
    fetch_repo_text,
    gh,
    parse_optional_bool,
    resolve_cache_shared_key,
)

VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]*$")


def normalize_version(raw_version: str, tag_prefix: str, cargo_toml_text: str | None = None) -> tuple[str, str]:
    """Normalize input version (or 'auto' from Cargo.toml) into (semver_version, tag_name)."""
    raw = (raw_version or "").strip()
    if not raw or raw.lower() == "auto":
        if not cargo_toml_text:
            raise ValueError("version='auto' requires root Cargo.toml with [package].version")
        cargo_doc = tomllib.loads(cargo_toml_text)
        pkg_ver = str((cargo_doc.get("package") or {}).get("version") or "").strip()
        if not pkg_ver:
            raise ValueError("version='auto' could not find [package].version in Cargo.toml")
        version = pkg_ver
    else:
        version = raw
        if tag_prefix and version.startswith(tag_prefix):
            version = version[len(tag_prefix):]

    if not VERSION_RE.match(version):
        raise ValueError(
            f"Invalid release version '{version}'. Expected semver-like string (e.g. 0.2.0 or 0.2.0-beta.1)."
        )

    tag = f"{tag_prefix}{version}" if tag_prefix else version
    return version, tag


def resolve_prerelease(raw_prerelease: str | bool | None, version: str) -> bool:
    """Resolve prerelease flag ('auto' -> True if '-' is present in version)."""
    if isinstance(raw_prerelease, bool):
        return raw_prerelease
    raw = str(raw_prerelease or "auto").strip().lower()
    if not raw or raw == "auto":
        return "-" in version
    parsed = parse_optional_bool(raw)
    if parsed is None:
        raise ValueError(f"Invalid prerelease option '{raw_prerelease}'; expected auto, true, or false.")
    return parsed


def parse_target_selectors(raw: str | None) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in str(raw).split(","):
        item = part.strip()
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def resolve_release_plan(
    cfg: dict,
    *,
    repo_hash: str,
    version_raw: str,
    prerelease_raw: str | bool = "auto",
    draft_raw: str | bool = False,
    dry_run_raw: str | bool = False,
    targets_raw: str = "",
    cargo_toml_text: str | None = None,
) -> dict:
    """Resolve `[release]` manifest section and inputs into a deterministic execution plan."""
    release_cfg = cfg.get("release")
    if not isinstance(release_cfg, dict):
        raise ValueError("Missing [release] section in .pengj-templates/ci-worker.toml")

    tag_prefix = str(release_cfg.get("tag_prefix", "v"))
    name_template = str(release_cfg.get("name_template", "{tag}")).strip() or "{tag}"
    stamp_cargo_version = bool(release_cfg.get("stamp_cargo_version", True))
    public_release_repo = str(release_cfg.get("public_release_repo") or "").strip()

    version, tag = normalize_version(version_raw, tag_prefix, cargo_toml_text=cargo_toml_text)
    release_name = name_template.replace("{version}", version).replace("{tag}", tag)
    is_prerelease = resolve_prerelease(prerelease_raw, version)
    is_draft = bool(parse_optional_bool(draft_raw))
    is_dry_run = bool(parse_optional_bool(dry_run_raw))

    submodules_mode = (cfg.get("submodules") or "none").strip().lower()
    submodules_checkout = {
        "none": "false",
        "shallow": "true",
        "recursive": "recursive",
    }.get(submodules_mode, "false")

    raw_targets = release_cfg.get("target") or []
    if not isinstance(raw_targets, list) or not raw_targets:
        raise ValueError("No [[release.target]] entries defined in .pengj-templates/ci-worker.toml")

    selectors = parse_target_selectors(targets_raw)
    linux_entries: list[dict] = []
    windows_entries: list[dict] = []
    seen_ids: set[str] = set()

    for t in raw_targets:
        tid = str(t.get("id") or "").strip()
        if not tid:
            raise ValueError("Every [[release.target]] must define a non-empty 'id'")
        if tid in seen_ids:
            raise ValueError(f"Duplicate [[release.target]] id '{tid}'")
        seen_ids.add(tid)

        if selectors and tid not in selectors:
            continue

        runs_on = str(t.get("runs_on") or "ubuntu-latest").strip()
        name = str(t.get("name") or tid).strip()
        timeout_minutes = int(t.get("timeout_minutes") or 45)
        apt_pkgs = " ".join(str(p).strip() for p in (t.get("apt_packages") or []) if str(p).strip())
        rust_cache = bool(t.get("rust_cache", True))
        sccache = bool(t.get("sccache", True))
        explicit_shared = str(t.get("cache_shared_key") or f"release-{tid}").strip()
        cache_shared_key = resolve_cache_shared_key(repo_hash, tid, explicit_shared)

        extra_caches = t.get("extra_cache") or []
        extra_cache_path = ""
        extra_cache_key = ""
        if extra_caches:
            first_ec = extra_caches[0]
            raw_path = str(first_ec.get("path") or "").strip()
            if raw_path:
                extra_cache_path = raw_path if raw_path.startswith("target/") else f"target/{raw_path}"
                extra_cache_key = str(first_ec.get("key_prefix") or tid).strip()

        entry = {
            "id": tid,
            "name": name,
            "runs_on": runs_on,
            "timeout_minutes": timeout_minutes,
            "apt_packages": apt_pkgs,
            "rust_cache": rust_cache,
            "cache_shared_key": cache_shared_key,
            "sccache": sccache,
            "extra_cache_path": extra_cache_path,
            "extra_cache_key": extra_cache_key,
        }
        if runs_on.lower().startswith("windows"):
            windows_entries.append(entry)
        else:
            linux_entries.append(entry)

    if not linux_entries and not windows_entries:
        raise ValueError(
            f"No [[release.target]] matched selector '{targets_raw}'. Available: {sorted(seen_ids)}"
        )

    return {
        "version": version,
        "tag": tag,
        "release_name": release_name,
        "is_prerelease": is_prerelease,
        "draft": is_draft,
        "dry_run": is_dry_run,
        "stamp_cargo_version": stamp_cargo_version,
        "public_release_repo": public_release_repo,
        "submodules": submodules_checkout,
        "linux_entries": linux_entries,
        "windows_entries": windows_entries,
    }


def write_outputs(outputs: dict[str, str]):
    out_path = os.environ.get("GITHUB_OUTPUT")
    lines: list[str] = []
    for k, v in outputs.items():
        if "\n" in v:
            delim = "EOF_RELEASE_OUTPUT_9A7C"
            lines.append(f"{k}<<{delim}\n{v}\n{delim}\n")
        else:
            lines.append(f"{k}={v}\n")
    if out_path:
        with open(out_path, "a", encoding="utf-8") as f:
            f.writelines(lines)
    else:
        for k, v in outputs.items():
            preview = v if len(v) < 200 else v[:200] + "..."
            print(f"{k}={preview}")


def main():
    repo = os.environ["TARGET_REPO"].strip()
    token = os.environ["TARGET_TOKEN"].strip()
    in_version = os.environ.get("IN_VERSION", "auto").strip()
    in_ref = os.environ.get("IN_REF", "").strip()
    in_prerelease = os.environ.get("IN_PRERELEASE", "auto").strip()
    in_draft = os.environ.get("IN_DRAFT", "false").strip()
    in_dry_run = os.environ.get("IN_DRY_RUN", "false").strip()
    in_release_notes = os.environ.get("IN_RELEASE_NOTES", "")
    in_targets = os.environ.get("IN_TARGETS", "").strip()
    run_url = os.environ.get("RUN_URL", "").strip()

    repo_info = gh(token, "GET", f"https://api.github.com/repos/{repo}")
    default_branch = (repo_info.get("default_branch") or "main").strip()
    ref = in_ref or default_branch

    perms = repo_info.get("permissions")
    push_perm = perms.get("push") if isinstance(perms, dict) else None
    print(f"Target repo: {repo} (default_branch={default_branch}, token_push_permission={push_perm})")

    commit = gh(token, "GET", f"https://api.github.com/repos/{repo}/commits/{ref}")
    sha = commit["sha"]
    print(f"Resolved ref '{ref}' -> {sha}")

    manifest_raw = fetch_repo_text(token, repo, ".pengj-templates/ci-worker.toml", sha)
    if not manifest_raw:
        print(f"Error: .pengj-templates/ci-worker.toml not found in {repo}@{sha}", file=sys.stderr)
        sys.exit(1)

    cfg = tomllib.loads(manifest_raw)
    cargo_toml_text = None
    if not in_version or in_version.lower() == "auto":
        cargo_toml_text = fetch_repo_text(token, repo, "Cargo.toml", sha)

    repo_hash = hashlib.sha256(repo.encode("utf-8")).hexdigest()[:8]
    plan = resolve_release_plan(
        cfg,
        repo_hash=repo_hash,
        version_raw=in_version,
        prerelease_raw=in_prerelease,
        draft_raw=in_draft,
        dry_run_raw=in_dry_run,
        targets_raw=in_targets,
        cargo_toml_text=cargo_toml_text,
    )

    if not plan["dry_run"]:
        if push_perm is False:
            print(
                f"Error: TARGET_TOKEN lacks write (Contents: Read and write) permission on {repo}. "
                "Update TARGET_TOKEN in this worker repository's Actions Secrets before publishing a release "
                "(or run with dry_run=true to build & verify artifacts only).",
                file=sys.stderr,
            )
            sys.exit(1)

        # Fail fast if a published (non-draft) GitHub Release already exists for this tag.
        try:
            existing = gh(token, "GET", f"https://api.github.com/repos/{repo}/releases/tags/{plan['tag']}")
            if existing and not existing.get("draft", False):
                print(
                    f"Error: Published GitHub Release already exists for tag '{plan['tag']}' "
                    f"({existing.get('html_url')}). Bump the version or delete the existing release first.",
                    file=sys.stderr,
                )
                sys.exit(1)
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise

    toolchain = detect_toolchain(token, repo, sha, cfg)
    print(
        f"Release plan: version={plan['version']} tag={plan['tag']} name='{plan['release_name']}' "
        f"prerelease={plan['is_prerelease']} draft={plan['draft']} dry_run={plan['dry_run']} "
        f"toolchain={toolchain} public_release_repo={plan['public_release_repo'] or '-'} "
        f"linux={len(plan['linux_entries'])} windows={len(plan['windows_entries'])}"
    )

    write_outputs(
        {
            "sha": sha,
            "ref": ref,
            "default_branch": default_branch,
            "version": plan["version"],
            "tag": plan["tag"],
            "release_name": plan["release_name"],
            "is_prerelease": "true" if plan["is_prerelease"] else "false",
            "draft": "true" if plan["draft"] else "false",
            "dry_run": "true" if plan["dry_run"] else "false",
            "release_notes": in_release_notes,
            "stamp_cargo_version": "true" if plan["stamp_cargo_version"] else "false",
            "public_release_repo": plan["public_release_repo"],
            "toolchain": toolchain,
            "submodules": plan["submodules"],
            "repo_hash": repo_hash,
            "linux_count": str(len(plan["linux_entries"])),
            "windows_count": str(len(plan["windows_entries"])),
            "linux_matrix": json.dumps(plan["linux_entries"], separators=(",", ":")),
            "windows_matrix": json.dumps(plan["windows_entries"], separators=(",", ":")),
            "run_url": run_url,
        }
    )


if __name__ == "__main__":
    main()
