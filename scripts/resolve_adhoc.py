#!/usr/bin/env python3
"""Resolve inputs and optional env_preset for the isolated Ad-hoc runner workflow.

Guardrail: This script NEVER writes GitHub Commit Statuses to TARGET_REPO.
"""
import hashlib
import os
import re
import sys
import tomllib

from resolve_worker import (
    MAX_EXTRA_CACHES,
    detect_toolchain,
    fetch_default_branch,
    fetch_repo_text,
    gh,
    resolve_cache_shared_key,
    resolve_extra_caches,
)

DEFAULT_ADHOC_RUNNER = "ubuntu-24.04"
DEFAULT_TIMEOUT_MINUTES = 20
MAX_TIMEOUT_MINUTES = 180


def parse_apt_packages(raw: str | list[str] | None) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        tokens = [str(item).strip() for item in raw]
    else:
        tokens = re.split(r"[\s,]+", str(raw).strip())
    result: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        if tok and tok not in seen:
            seen.add(tok)
            result.append(tok)
    return result


def parse_timeout_minutes(raw: str | int | None) -> int:
    if raw is None or str(raw).strip() == "":
        return DEFAULT_TIMEOUT_MINUTES
    try:
        val = int(str(raw).strip())
    except ValueError as exc:
        raise ValueError(f"Invalid timeout_minutes: {raw!r}") from exc
    if val < 1 or val > MAX_TIMEOUT_MINUTES:
        raise ValueError(f"timeout_minutes must be between 1 and {MAX_TIMEOUT_MINUTES}, got {val}")
    return val


def resolve_setup_rust(mode_raw: str | None, *, has_cargo_toml: bool, preset: dict | None) -> bool:
    mode = (mode_raw or "auto").strip().lower()
    if mode in ("true", "1", "yes", "on"):
        return True
    if mode in ("false", "0", "no", "off"):
        return False
    if mode in ("auto", ""):
        if has_cargo_toml:
            return True
        if preset is not None and preset.get("rust_cache") is True:
            return True
        return False
    raise ValueError(f"Invalid setup_rust mode: {mode_raw!r} (expected auto, true, or false)")


def find_preset_job(cfg: dict | None, env_preset: str) -> dict | None:
    preset_id = (env_preset or "").strip()
    if not preset_id:
        return None
    if not cfg:
        raise ValueError(
            f"env_preset '{preset_id}' requested, but .pengj-templates/ci-worker.toml was not found."
        )
    for job in cfg.get("job") or []:
        if str(job.get("id") or "").strip() == preset_id:
            return job
    raise ValueError(f"env_preset '{preset_id}' not found in .pengj-templates/ci-worker.toml.")


def resolve_adhoc_plan(
    cfg: dict | None,
    *,
    repo_hash: str,
    cmd: str,
    env_preset: str = "",
    runner: str = "",
    setup_rust: str = "auto",
    extra_apt_packages: str = "",
    upload_paths: str = "",
    timeout_minutes: str | int | None = DEFAULT_TIMEOUT_MINUTES,
    has_cargo_toml: bool = False,
) -> dict:
    """Resolve ad-hoc workflow inputs and optional [[job]] preset into a concrete run plan."""
    if not (cmd or "").strip():
        raise ValueError("Ad-hoc 'cmd' input is required and cannot be empty.")

    preset_id = (env_preset or "").strip()
    preset = find_preset_job(cfg, preset_id)

    runner_in = (runner or "").strip()
    preset_runs_on = str(preset.get("runs_on") or "").strip() if preset else ""
    if preset_runs_on and (not runner_in or runner_in == DEFAULT_ADHOC_RUNNER):
        runs_on = preset_runs_on
    else:
        runs_on = runner_in or DEFAULT_ADHOC_RUNNER

    is_windows = runs_on.lower().startswith("windows")
    setup_rust_bool = resolve_setup_rust(setup_rust, has_cargo_toml=has_cargo_toml, preset=preset)
    timeout = parse_timeout_minutes(timeout_minutes)

    preset_apts = parse_apt_packages(preset.get("apt_packages") if preset else None)
    extra_apts = parse_apt_packages(extra_apt_packages)
    merged_apts = list(dict.fromkeys(preset_apts + extra_apts))

    if preset:
        cache_shared_key = resolve_cache_shared_key(
            repo_hash,
            preset_id,
            str(preset.get("cache_shared_key") or ""),
        )
    else:
        cache_shared_key = f"{repo_hash}-adhoc"

    rust_cache = bool(setup_rust_bool and (preset.get("rust_cache", True) if preset else True))
    sccache = bool(setup_rust_bool and (preset.get("sccache", False) if preset else False))
    nextest = bool(setup_rust_bool and (preset.get("nextest", False) if preset else False))
    extra_caches = resolve_extra_caches(preset.get("extra_cache") if preset else [])

    submodules_mode = str((cfg or {}).get("submodules") or "none").strip().lower()
    submodules_checkout = {
        "none": "false",
        "shallow": "true",
        "recursive": "recursive",
    }.get(submodules_mode, "false")

    normalized_upload_paths = ",".join(
        p.strip() for p in re.split(r"[\r\n,]+", upload_paths or "") if p.strip()
    )

    plan = {
        "env_preset": preset_id,
        "runs_on": runs_on,
        "is_windows": is_windows,
        "setup_rust": setup_rust_bool,
        "apt_packages": " ".join(merged_apts),
        "rust_cache": rust_cache,
        "cache_shared_key": cache_shared_key,
        "sccache": sccache,
        "nextest": nextest,
        "submodules": submodules_checkout,
        "upload_paths": normalized_upload_paths,
        "timeout_minutes": timeout,
    }
    plan.update(extra_caches)
    return plan


def main():
    repo = os.environ["TARGET_REPO"].strip()
    token = os.environ["TARGET_TOKEN"].strip()
    sha = os.environ.get("IN_SHA", "").strip()
    in_ref = os.environ.get("IN_REF", "").strip()
    cmd = os.environ.get("IN_CMD", "")
    env_preset = os.environ.get("IN_ENV_PRESET", "").strip()
    runner = os.environ.get("IN_RUNNER", "").strip()
    setup_rust = os.environ.get("IN_SETUP_RUST", "auto").strip() or "auto"
    extra_apt_packages = os.environ.get("IN_EXTRA_APT_PACKAGES", "").strip()
    upload_paths = os.environ.get("IN_UPLOAD_PATHS", "").strip()
    timeout_minutes = os.environ.get("IN_TIMEOUT_MINUTES", "").strip()
    run_url = os.environ["RUN_URL"].strip()
    repo_hash = hashlib.sha256(repo.encode("utf-8")).hexdigest()[:8]

    detected_default_branch = fetch_default_branch(token, repo)
    ref = in_ref or detected_default_branch

    if not sha:
        c = gh(token, "GET", f"https://api.github.com/repos/{repo}/commits/{ref}")
        sha = c["sha"]

    manifest_raw = fetch_repo_text(token, repo, ".pengj-templates/ci-worker.toml", sha)
    cfg = tomllib.loads(manifest_raw) if manifest_raw else None

    has_cargo_toml = False
    if setup_rust.lower() in ("auto", ""):
        has_cargo_toml = fetch_repo_text(token, repo, "Cargo.toml", sha) is not None

    try:
        plan = resolve_adhoc_plan(
            cfg,
            repo_hash=repo_hash,
            cmd=cmd,
            env_preset=env_preset,
            runner=runner,
            setup_rust=setup_rust,
            extra_apt_packages=extra_apt_packages,
            upload_paths=upload_paths,
            timeout_minutes=timeout_minutes,
            has_cargo_toml=has_cargo_toml,
        )
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    toolchain = detect_toolchain(token, repo, sha, cfg or {}) if plan["setup_rust"] else ""

    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"sha={sha}\n")
        out.write(f"ref={ref}\n")
        out.write(f"repo_hash={repo_hash}\n")
        out.write(f"env_preset={plan['env_preset']}\n")
        out.write(f"runs_on={plan['runs_on']}\n")
        out.write(f"is_windows={'true' if plan['is_windows'] else 'false'}\n")
        out.write(f"setup_rust={'true' if plan['setup_rust'] else 'false'}\n")
        out.write(f"toolchain={toolchain}\n")
        out.write(f"submodules={plan['submodules']}\n")
        out.write(f"apt_packages={plan['apt_packages']}\n")
        out.write(f"rust_cache={'true' if plan['rust_cache'] else 'false'}\n")
        out.write(f"cache_shared_key={plan['cache_shared_key']}\n")
        out.write(f"sccache={'true' if plan['sccache'] else 'false'}\n")
        out.write(f"nextest={'true' if plan['nextest'] else 'false'}\n")
        out.write(f"upload_paths={plan['upload_paths']}\n")
        out.write(f"timeout_minutes={plan['timeout_minutes']}\n")
        out.write(f"run_url={run_url}\n")
        for idx in range(MAX_EXTRA_CACHES):
            out.write(f"extra_cache_{idx}_path={plan[f'extra_cache_{idx}_path']}\n")
            out.write(f"extra_cache_{idx}_key={plan[f'extra_cache_{idx}_key']}\n")

    print(
        f"Resolved ad-hoc run for {repo}@{sha[:8]} ref={ref} preset={plan['env_preset'] or '-'} "
        f"runner={plan['runs_on']} setup_rust={plan['setup_rust']} toolchain={toolchain or '-'} "
        f"timeout={plan['timeout_minutes']}m (no Commit Status posted)"
    )


if __name__ == "__main__":
    main()
