#!/usr/bin/env python3
"""Resolve target commit, release version, and `[release]` manifest into dynamic GHA matrices."""
import base64
import hashlib
import json
import os
import re
import sys
import tomllib
import urllib.error

from resolve_worker import (
    MAX_EXTRA_CACHES,
    detect_toolchain,
    fetch_repo_text,
    gh,
    parse_optional_bool,
    resolve_cache_shared_key,
    resolve_extra_caches,
)
from sanitize_release_notes import (
    assert_public_notes_clean,
    encode_notes_config,
    encode_release_notes,
    is_safe_relative_path,
    render_curated_path,
    resolve_notes_config,
)

VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]*$")
SEMVER_CORE_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
MANIFEST_PREFIX_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]*$")
DEFAULT_INITIAL_VERSION = "0.1.0"

DEFAULT_DELTA_WINDOW = 3
DEFAULT_DELTA_PATCH_THRESHOLD = 0.70
DEFAULT_DELTA_COMPRESSION = "lz"
DEFAULT_DELTA_MANIFEST_PREFIX = "update-manifest"
DEFAULT_DELTA_UPDATER_REPO = "https://github.com/unbound-ui/unbound-updater.git"
DEFAULT_DELTA_UPDATER_REV = "main"



def encode_public_release_repo(repo: str) -> str:
    """Base64-encode public_release_repo for GHA job outputs.

    GitHub Actions silently drops any job output whose plaintext value contains a
    registered secret as a substring (e.g. TARGET_REPO='org/app' inside
    public_release_repo='org/app-releases'). Base64 encoding prevents false-positive
    secret masking across job boundaries.
    """
    cleaned = (repo or "").strip()
    if not cleaned:
        return ""
    return base64.b64encode(cleaned.encode("utf-8")).decode("ascii")


def decode_public_release_repo(raw_plain: str = "", raw_b64: str = "") -> str:
    """Resolve public_release_repo from plaintext or Base64-encoded env value."""
    plain = (raw_plain or "").strip()
    if plain:
        return plain
    encoded = (raw_b64 or "").strip()
    if not encoded:
        return ""
    return base64.b64decode(encoded.encode("ascii")).decode("utf-8").strip()


def _extract_cargo_version(cargo_toml_text: str | None) -> str:
    """Extract [package].version or [workspace.package].version from root Cargo.toml."""
    if not cargo_toml_text:
        return ""
    cargo_doc = tomllib.loads(cargo_toml_text)
    pkg_ver = str((cargo_doc.get("package") or {}).get("version") or "").strip()
    if pkg_ver:
        return pkg_ver
    ws_pkg = (cargo_doc.get("workspace") or {}).get("package") or {}
    return str(ws_pkg.get("version") or "").strip()


def compute_next_patch_version(
    existing_tags: list[str] | tuple[str, ...] | set[str] | None,
    tag_prefix: str = "v",
    cargo_toml_text: str | None = None,
) -> str:
    """Compute the next patch version X.Y.(Z+1) from existing stable SemVer tags.

    Ignores prerelease tags (e.g. v0.1.0-rc.1) and non-SemVer tags (e.g. ci-live-sessions).
    When no existing stable SemVer tags are found, falls back to Cargo.toml version or '0.1.0'.
    """
    parsed: list[tuple[int, int, int]] = []
    for raw_tag in existing_tags or []:
        tag = str(raw_tag or "").strip()
        if not tag:
            continue
        if tag_prefix:
            if not tag.startswith(tag_prefix):
                continue
            ver_part = tag[len(tag_prefix):]
        else:
            ver_part = tag
        m = SEMVER_CORE_RE.match(ver_part)
        if m:
            parsed.append((int(m.group(1)), int(m.group(2)), int(m.group(3))))

    if parsed:
        major, minor, patch = max(parsed)
        return f"{major}.{minor}.{patch + 1}"

    cargo_ver = _extract_cargo_version(cargo_toml_text)
    if cargo_ver:
        return cargo_ver
    return DEFAULT_INITIAL_VERSION


def fetch_existing_release_tags(token: str, repo: str, tag_prefix: str = "v") -> list[str]:
    """Fetch existing Git tags (matching tag_prefix) and published GitHub Release tag names."""
    tags: list[str] = []
    seen: set[str] = set()

    def _add(tag_name: str):
        cleaned = str(tag_name or "").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            tags.append(cleaned)

    ref_suffix = f"tags/{tag_prefix}" if tag_prefix else "tags"
    try:
        refs = gh(token, "GET", f"https://api.github.com/repos/{repo}/git/matching-refs/{ref_suffix}")
        if isinstance(refs, list):
            for item in refs:
                ref = str((item or {}).get("ref") or "")
                if ref.startswith("refs/tags/"):
                    _add(ref[len("refs/tags/"):])
    except urllib.error.HTTPError as e:
        if e.code not in (404, 409):
            raise

    try:
        releases = gh(token, "GET", f"https://api.github.com/repos/{repo}/releases?per_page=100")
        if isinstance(releases, list):
            for rel in releases:
                if not isinstance(rel, dict) or rel.get("draft", False):
                    continue
                _add(str(rel.get("tag_name") or ""))
    except urllib.error.HTTPError as e:
        if e.code not in (404, 409):
            raise

    return tags


def normalize_version(
    raw_version: str,
    tag_prefix: str,
    cargo_toml_text: str | None = None,
    existing_tags: list[str] | tuple[str, ...] | set[str] | None = None,
) -> tuple[str, str]:
    """Normalize input version (or 'auto' -> next patch X.Y.(Z+1)) into (semver_version, tag_name)."""
    raw = (raw_version or "").strip()
    if not raw or raw.lower() == "auto":
        version = compute_next_patch_version(
            existing_tags,
            tag_prefix=tag_prefix,
            cargo_toml_text=cargo_toml_text,
        )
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


def _normalize_string_list(raw: object, field_name: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"[release.delta].{field_name} must be a list of strings")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        val = str(item).strip()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def resolve_delta_config(raw_delta: object) -> dict:
    """Validate and normalize optional `[release.delta]` configuration."""
    if raw_delta is None:
        raw: dict = {}
    elif isinstance(raw_delta, dict):
        raw = raw_delta
    else:
        raise ValueError("[release.delta] must be a TOML table")

    enabled = bool(raw.get("enabled", False))

    raw_window = raw.get("window", DEFAULT_DELTA_WINDOW)
    if isinstance(raw_window, bool):
        raise ValueError("[release.delta].window must be an integer >= 0")
    try:
        window = int(raw_window)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid [release.delta].window '{raw_window}': expected integer >= 0") from exc
    if window < 0:
        raise ValueError(f"Invalid [release.delta].window '{window}': expected integer >= 0")

    raw_threshold = raw.get("patch_threshold", DEFAULT_DELTA_PATCH_THRESHOLD)
    if isinstance(raw_threshold, bool):
        raise ValueError("[release.delta].patch_threshold must be a float in [0.0, 1.0]")
    try:
        patch_threshold = float(raw_threshold)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Invalid [release.delta].patch_threshold '{raw_threshold}': expected float in [0.0, 1.0]"
        ) from exc
    if not (0.0 <= patch_threshold <= 1.0):
        raise ValueError(
            f"Invalid [release.delta].patch_threshold '{patch_threshold}': expected float in [0.0, 1.0]"
        )

    compression = str(raw.get("compression") or DEFAULT_DELTA_COMPRESSION).strip().lower()
    if compression not in ("none", "lz"):
        raise ValueError(
            f"Invalid [release.delta].compression '{compression}': expected 'none' or 'lz'"
        )

    immutable_components = _normalize_string_list(raw.get("immutable_components"), "immutable_components")
    delta_targets = _normalize_string_list(raw.get("delta_targets"), "delta_targets")

    manifest_prefix = str(raw.get("manifest_prefix") or DEFAULT_DELTA_MANIFEST_PREFIX).strip()
    if not MANIFEST_PREFIX_RE.match(manifest_prefix):
        raise ValueError(
            f"Invalid [release.delta].manifest_prefix '{manifest_prefix}': expected safe filename prefix"
        )

    updater_repo = str(raw.get("updater_repo") or DEFAULT_DELTA_UPDATER_REPO).strip()
    if not updater_repo:
        raise ValueError("[release.delta].updater_repo must not be empty")

    updater_rev = str(raw.get("updater_rev") or DEFAULT_DELTA_UPDATER_REV).strip()
    if not updater_rev:
        raise ValueError("[release.delta].updater_rev must not be empty")

    channel = str(raw.get("channel") or "").strip()

    return {
        "enabled": enabled,
        "window": window,
        "patch_threshold": patch_threshold,
        "compression": compression,
        "immutable_components": immutable_components,
        "delta_targets": delta_targets,
        "manifest_prefix": manifest_prefix,
        "updater_repo": updater_repo,
        "updater_rev": updater_rev,
        "channel": channel,
    }



RELEASE_BUILD_PRESETS: dict[str, dict[str, str]] = {
    "fast-incremental": {
        "CARGO_PROFILE_RELEASE_LTO": "off",
        "CARGO_PROFILE_RELEASE_CODEGEN_UNITS": "256",
        "CARGO_PROFILE_RELEASE_INCREMENTAL": "true",
        "CARGO_PROFILE_RELEASE_STRIP": "true",
    },
    "dist": {
        "CARGO_PROFILE_RELEASE_LTO": "thin",
        "CARGO_PROFILE_RELEASE_CODEGEN_UNITS": "16",
        "CARGO_PROFILE_RELEASE_INCREMENTAL": "false",
        "CARGO_PROFILE_RELEASE_STRIP": "true",
    },
}


def resolve_build_preset_env(release_preset: object, target_preset: object) -> tuple[str, dict[str, str]]:
    """Resolve optional release/target build_preset into (preset_name, default_env_dict)."""
    raw = target_preset if target_preset is not None and str(target_preset).strip() != "" else release_preset
    name = str(raw or "").strip().lower()
    if not name or name == "none":
        return "", {}
    if name not in RELEASE_BUILD_PRESETS:
        valid = ", ".join(sorted([*RELEASE_BUILD_PRESETS.keys(), "none"]))
        raise ValueError(f"Invalid release build_preset '{raw}': expected one of {valid}")
    return name, dict(RELEASE_BUILD_PRESETS[name])


def resolve_target_release_env(
    release_env: object,
    target_env: object,
    *,
    rust_cache: bool,
    cache_workspace_crates: bool,
    toolchain: str,
    release_preset: object = None,
    target_preset: object = None,
) -> tuple[dict[str, str], bool]:
    """Merge preset/release/target env and auto-enable CARGO_UNSTABLE_CHECKSUM_FRESHNESS for nightly workspace cache.

    Returns (merged_env, auto_checksum_freshness_enabled).
    """
    _, preset_env = resolve_build_preset_env(release_preset, target_preset)
    merged: dict[str, str] = {}
    for raw in (preset_env, release_env, target_env):
        if not isinstance(raw, dict):
            continue
        for k, v in raw.items():
            ks = str(k).strip()
            if ks:
                merged[ks] = str(v)

    auto_enabled = False
    is_nightly = str(toolchain or "").strip().lower().startswith("nightly")
    if rust_cache and cache_workspace_crates and is_nightly:
        if "CARGO_UNSTABLE_CHECKSUM_FRESHNESS" not in merged:
            merged["CARGO_UNSTABLE_CHECKSUM_FRESHNESS"] = "true"
            auto_enabled = True
            if "CARGO_BUILD_FINGERPRINT" not in merged:
                merged["CARGO_BUILD_FINGERPRINT"] = "content"
    return merged, auto_enabled


def compute_rust_env_cache_tag(release_env: object, target_env: object) -> str:
    """Compute deterministic `env-<sha8>` cache tag from sorted CARGO_*/RUST* env vars.

    Merges `[release.env]` with `[[release.target]].env` (target overrides release).
    Returns empty string when no CARGO_*/RUST* variables are declared so existing
    cache keys without Rust/Cargo env overrides remain backward-compatible.
    """
    merged: dict[str, str] = {}
    for raw in (release_env, target_env):
        if not isinstance(raw, dict):
            continue
        for k, v in raw.items():
            ks = str(k).strip()
            if ks.startswith("CARGO_") or ks.startswith("RUST"):
                merged[ks] = str(v)
    if not merged:
        return ""
    canonical = "\n".join(f"{k}={merged[k]}" for k in sorted(merged))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:8]
    return f"env-{digest}"


def _resolve_target_extra_caches(extra_caches: list[dict] | None, target_id: str) -> dict[str, str]:
    """Normalize up to 4 [[release.target.extra_cache]] entries with target_id fallback keys."""
    resolved = resolve_extra_caches(extra_caches, max_slots=MAX_EXTRA_CACHES)
    for idx in range(MAX_EXTRA_CACHES):
        path_key = f"extra_cache_{idx}_path"
        key_key = f"extra_cache_{idx}_key"
        if resolved[path_key] and not resolved[key_key]:
            resolved[key_key] = target_id if idx == 0 else f"{target_id}-{idx}"
    resolved["extra_cache_path"] = resolved["extra_cache_0_path"]
    resolved["extra_cache_key"] = resolved["extra_cache_0_key"]
    return resolved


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
    existing_tags: list[str] | tuple[str, ...] | set[str] | None = None,
    toolchain: str = "",
) -> dict:
    """Resolve `[release]` manifest section and inputs into a deterministic execution plan."""
    release_cfg = cfg.get("release")
    if not isinstance(release_cfg, dict):
        raise ValueError("Missing [release] section in .pengj-templates/ci-worker.toml")

    tag_prefix = str(release_cfg.get("tag_prefix", "v"))
    name_template = str(release_cfg.get("name_template", "{tag}")).strip() or "{tag}"
    stamp_cargo_version = bool(release_cfg.get("stamp_cargo_version", True))
    public_release_repo = str(release_cfg.get("public_release_repo") or "").strip()
    delta_cfg = resolve_delta_config(release_cfg.get("delta"))
    notes_cfg = resolve_notes_config(release_cfg.get("notes"))

    version, tag = normalize_version(
        version_raw,
        tag_prefix,
        cargo_toml_text=cargo_toml_text,
        existing_tags=existing_tags,
    )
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
        raw_cwc = t.get("cache_workspace_crates")
        if raw_cwc is None:
            cache_workspace_crates = True
        elif isinstance(raw_cwc, bool):
            cache_workspace_crates = raw_cwc
        else:
            parsed_cwc = parse_optional_bool(raw_cwc)
            if parsed_cwc is None:
                raise ValueError(
                    f"Invalid [[release.target]] '{tid}' cache_workspace_crates '{raw_cwc}': expected boolean"
                )
            cache_workspace_crates = parsed_cwc
        sccache = bool(t.get("sccache", True))
        eff_toolchain = (toolchain or "").strip() or str(cfg.get("toolchain") or "").strip()
        effective_env, auto_checksum_freshness = resolve_target_release_env(
            release_cfg.get("env"),
            t.get("env"),
            rust_cache=rust_cache,
            cache_workspace_crates=cache_workspace_crates,
            toolchain=eff_toolchain,
            release_preset=release_cfg.get("build_preset"),
            target_preset=t.get("build_preset"),
        )
        base_shared = str(t.get("cache_shared_key") or f"release-{tid}").strip()
        env_tag = compute_rust_env_cache_tag(effective_env, None)
        explicit_shared = f"{base_shared}-{env_tag}" if env_tag else base_shared
        cache_shared_key = resolve_cache_shared_key(repo_hash, tid, explicit_shared)
        extra_cache_fields = _resolve_target_extra_caches(t.get("extra_cache") or [], tid)

        delta_root = str(t.get("delta_root") or "").strip()
        delta_platform = str(t.get("delta_platform") or tid).strip() or tid
        delta_enabled = bool(delta_cfg["enabled"] and delta_root)

        entry = {
            "id": tid,
            "name": name,
            "runs_on": runs_on,
            "timeout_minutes": timeout_minutes,
            "apt_packages": apt_pkgs,
            "rust_cache": rust_cache,
            "cache_workspace_crates": cache_workspace_crates,
            "cargo_checksum_freshness": auto_checksum_freshness,
            "cache_shared_key": cache_shared_key,
            "sccache": sccache,
            **extra_cache_fields,
            "delta_enabled": delta_enabled,
            "delta_root": delta_root,
            "delta_platform": delta_platform,
        }
        if runs_on.lower().startswith("windows"):
            windows_entries.append(entry)
        else:
            linux_entries.append(entry)

    if not linux_entries and not windows_entries:
        raise ValueError(
            f"No [[release.target]] matched selector '{targets_raw}'. Available: {sorted(seen_ids)}"
        )

    any_delta_enabled = any(e["delta_enabled"] for e in linux_entries + windows_entries)

    return {
        "version": version,
        "tag": tag,
        "release_name": release_name,
        "is_prerelease": is_prerelease,
        "draft": is_draft,
        "dry_run": is_dry_run,
        "stamp_cargo_version": stamp_cargo_version,
        "public_release_repo": public_release_repo,
        "notes": notes_cfg,
        "delta": delta_cfg,
        "delta_enabled": any_delta_enabled,
        "submodules": submodules_checkout,
        "linux_entries": linux_entries,
        "windows_entries": windows_entries,
    }


def resolve_curated_release_notes(
    *,
    notes_cfg: dict,
    version: str,
    tag: str,
    explicit_notes_path: str = "",
    explicit_notes_text: str = "",
    text_fetcher=None,
    private_repo: str = "",
    public_release_repo: str = "",
) -> tuple[str, str, str]:
    """Resolve curated release notes by precedence and perform fail-fast public precheck.

    Precedence:
      1. explicit_notes_path (fetched from target SHA; missing file fails fast)
      2. explicit_notes_text (non-empty inline input)
      3. repo curated file at {curated_dir}/{filename_template}
      4. auto_fallback (empty notes -> publish_release sanitizes auto-generated notes)

    Returns (notes_text, notes_source, resolved_path).
    """
    eff_cfg = resolve_notes_config(notes_cfg)
    explicit_path = (explicit_notes_path or "").strip()
    explicit_text = (explicit_notes_text or "").strip()
    default_path = render_curated_path(eff_cfg, version=version, tag=tag)

    resolved_notes = ""
    notes_source = "auto_fallback"
    resolved_path = default_path

    if explicit_path:
        if not is_safe_relative_path(explicit_path):
            raise ValueError(
                f"Invalid release_notes_path '{explicit_path}': must be a safe relative path without '..'"
            )
        normalized_explicit = explicit_path.replace("\\", "/").strip("/")
        fetched = text_fetcher(normalized_explicit) if text_fetcher else None
        if not fetched or not str(fetched).strip():
            raise ValueError(
                f"Explicit release_notes_path '{normalized_explicit}' was not found or is empty at target commit."
            )
        resolved_notes = str(fetched).strip()
        notes_source = "explicit_path"
        resolved_path = normalized_explicit
    elif explicit_text:
        resolved_notes = explicit_text
        notes_source = "explicit_input"
        resolved_path = ""
    else:
        fetched = text_fetcher(default_path) if text_fetcher else None
        if fetched and str(fetched).strip():
            resolved_notes = str(fetched).strip()
            notes_source = "curated_file"
            resolved_path = default_path

    has_public_mirror = bool(
        public_release_repo and public_release_repo.strip().lower() != (private_repo or "").strip().lower()
    )
    if has_public_mirror:
        public_mode = eff_cfg["public_mode"]
        if public_mode == "curated_only" and notes_source == "auto_fallback":
            raise ValueError(
                f"[release.notes].public_mode='curated_only' requires curated release notes "
                f"at '{default_path}' or explicit release_notes/release_notes_path input."
            )
        if notes_source != "auto_fallback" and public_mode != "sanitized_auto":
            assert_public_notes_clean(resolved_notes, private_repo=private_repo, cfg=eff_cfg)

    return resolved_notes, notes_source, resolved_path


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
    in_release_notes_path = os.environ.get("IN_RELEASE_NOTES_PATH", "").strip()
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
    existing_tags: list[str] | None = None
    is_auto_version = not in_version or in_version.lower() == "auto"
    if is_auto_version:
        release_cfg_raw = cfg.get("release") if isinstance(cfg.get("release"), dict) else {}
        auto_tag_prefix = str(release_cfg_raw.get("tag_prefix", "v"))
        auto_pub_repo = str(release_cfg_raw.get("public_release_repo") or "").strip()
        existing_tags = fetch_existing_release_tags(token, repo, tag_prefix=auto_tag_prefix)
        if auto_pub_repo and auto_pub_repo.lower() != repo.lower():
            existing_tags.extend(fetch_existing_release_tags(token, auto_pub_repo, tag_prefix=auto_tag_prefix))
        cargo_toml_text = fetch_repo_text(token, repo, "Cargo.toml", sha)

    toolchain = detect_toolchain(token, repo, sha, cfg)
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
        existing_tags=existing_tags,
        toolchain=toolchain,
    )
    if is_auto_version:
        print(
            f"Auto-resolved next patch version: {plan['version']} "
            f"(tag={plan['tag']}, scanned_tags={len(existing_tags or [])})"
        )

    notes_cfg = plan["notes"]
    resolved_notes, notes_source, resolved_notes_path = resolve_curated_release_notes(
        notes_cfg=notes_cfg,
        version=plan["version"],
        tag=plan["tag"],
        explicit_notes_path=in_release_notes_path,
        explicit_notes_text=in_release_notes,
        text_fetcher=lambda rel_path: fetch_repo_text(token, repo, rel_path, sha),
        private_repo=repo,
        public_release_repo=plan["public_release_repo"],
    )
    print(
        f"Release notes resolution: source={notes_source} path={resolved_notes_path or '-'} "
        f"public_mode={notes_cfg['public_mode']} bytes={len(resolved_notes.encode('utf-8'))}"
    )

    is_app_token = token.startswith("ghs_")
    if not plan["dry_run"]:
        if push_perm is False and not is_app_token:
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

        pub_repo = plan["public_release_repo"]
        if pub_repo and pub_repo.lower() != repo.lower():
            pub_info = gh(token, "GET", f"https://api.github.com/repos/{pub_repo}")
            pub_perms = pub_info.get("permissions")
            pub_push = pub_perms.get("push") if isinstance(pub_perms, dict) else None
            if pub_push is False and not is_app_token:
                print(
                    f"Error: TARGET_TOKEN lacks write (Contents: Read and write) permission on "
                    f"public_release_repo '{pub_repo}'.",
                    file=sys.stderr,
                )
                sys.exit(1)
            try:
                pub_existing = gh(token, "GET", f"https://api.github.com/repos/{pub_repo}/releases/tags/{plan['tag']}")
                if pub_existing and not pub_existing.get("draft", False):
                    print(
                        f"Error: Published GitHub Release already exists on public_release_repo '{pub_repo}' "
                        f"for tag '{plan['tag']}' ({pub_existing.get('html_url')}). "
                        "Bump the version or delete the existing release first.",
                        file=sys.stderr,
                    )
                    sys.exit(1)
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise

    delta_cfg = plan["delta"]
    print(
        f"Release plan: version={plan['version']} tag={plan['tag']} name='{plan['release_name']}' "
        f"prerelease={plan['is_prerelease']} draft={plan['draft']} dry_run={plan['dry_run']} "
        f"toolchain={toolchain} public_release_repo={plan['public_release_repo'] or '-'} "
        f"delta_enabled={plan['delta_enabled']} delta_window={delta_cfg['window']} "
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
            "release_notes_b64": encode_release_notes(resolved_notes),
            "release_notes_source": notes_source,
            "notes_config_b64": encode_notes_config(notes_cfg),
            "stamp_cargo_version": "true" if plan["stamp_cargo_version"] else "false",
            "public_release_repo_b64": encode_public_release_repo(plan["public_release_repo"]),
            "delta_enabled": "true" if plan["delta_enabled"] else "false",
            "delta_updater_repo": delta_cfg["updater_repo"],
            "delta_updater_rev": delta_cfg["updater_rev"],
            "delta_config": json.dumps(delta_cfg, separators=(",", ":")),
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
