#!/usr/bin/env python3
"""Resolve inputs and optional env_preset for the live-desktop interactive session workflow.

Guardrails:
- NEVER writes GitHub Commit Statuses to TARGET_REPO.
- Enforces bounded idle timeout (1..30 min) and hard max duration (5..90 min).
"""
import hashlib
import os
import sys
import tomllib

from resolve_adhoc import find_preset_job, resolve_setup_rust
from resolve_worker import (
    MAX_EXTRA_CACHES,
    detect_toolchain,
    fetch_default_branch,
    fetch_repo_text,
    gh,
    resolve_cache_shared_key,
    resolve_extra_caches,
)

DEFAULT_DESKTOP_RUNNER = "windows-2025"
DEFAULT_IDLE_TIMEOUT_MINUTES = 10
MAX_IDLE_TIMEOUT_MINUTES = 30
DEFAULT_MAX_DURATION_MINUTES = 45
MIN_MAX_DURATION_MINUTES = 5
MAX_MAX_DURATION_MINUTES = 90


def parse_bool_flag(raw: str | bool | None, *, default: bool = True) -> bool:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text == "":
        return default
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean flag: {raw!r}")


def parse_bounded_minutes(
    raw: str | int | None,
    *,
    name: str,
    default: int,
    min_val: int,
    max_val: int,
) -> int:
    if raw is None or str(raw).strip() == "":
        return default
    try:
        val = int(str(raw).strip())
    except ValueError as exc:
        raise ValueError(f"Invalid {name}: {raw!r}") from exc
    if val < min_val or val > max_val:
        raise ValueError(f"{name} must be between {min_val} and {max_val}, got {val}")
    return val


def resolve_live_desktop_plan(
    cfg: dict | None,
    *,
    repo_hash: str,
    env_preset: str = "",
    runner: str = "",
    setup_rust: str = "auto",
    enable_lavapipe: str | bool = True,
    enable_vdd: str | bool = True,
    idle_timeout_minutes: str | int | None = DEFAULT_IDLE_TIMEOUT_MINUTES,
    max_duration_minutes: str | int | None = DEFAULT_MAX_DURATION_MINUTES,
    has_cargo_toml: bool = False,
) -> dict:
    """Resolve live-desktop workflow inputs and optional [[job]] preset into a run plan."""
    preset_id = (env_preset or "").strip()
    preset = find_preset_job(cfg, preset_id)

    runner_in = (runner or "").strip()
    preset_runs_on = str(preset.get("runs_on") or "").strip() if preset else ""
    if runner_in and runner_in != DEFAULT_DESKTOP_RUNNER:
        runs_on = runner_in
    elif preset_runs_on and preset_runs_on.lower().startswith("windows"):
        runs_on = preset_runs_on
    else:
        runs_on = runner_in or DEFAULT_DESKTOP_RUNNER

    if not runs_on.lower().startswith("windows"):
        raise ValueError(
            f"live-desktop requires a Windows runner (e.g., windows-2025), got {runs_on!r}"
        )

    setup_rust_bool = resolve_setup_rust(setup_rust, has_cargo_toml=has_cargo_toml, preset=preset)
    lavapipe_bool = parse_bool_flag(enable_lavapipe, default=True)
    vdd_bool = parse_bool_flag(enable_vdd, default=True)
    idle_min = parse_bounded_minutes(
        idle_timeout_minutes,
        name="idle_timeout_minutes",
        default=DEFAULT_IDLE_TIMEOUT_MINUTES,
        min_val=1,
        max_val=MAX_IDLE_TIMEOUT_MINUTES,
    )
    max_dur_min = parse_bounded_minutes(
        max_duration_minutes,
        name="max_duration_minutes",
        default=DEFAULT_MAX_DURATION_MINUTES,
        min_val=MIN_MAX_DURATION_MINUTES,
        max_val=MAX_MAX_DURATION_MINUTES,
    )
    if idle_min > max_dur_min:
        idle_min = max_dur_min

    if preset:
        cache_shared_key = resolve_cache_shared_key(
            repo_hash,
            preset_id,
            str(preset.get("cache_shared_key") or ""),
        )
    else:
        cache_shared_key = f"{repo_hash}-live-desktop"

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

    # Add 10 minutes buffer to GitHub job timeout for checkout + desktop setup + clean teardown
    job_timeout_minutes = min(max_dur_min + 10, 120)

    plan = {
        "env_preset": preset_id,
        "runs_on": runs_on,
        "setup_rust": setup_rust_bool,
        "enable_lavapipe": lavapipe_bool,
        "enable_vdd": vdd_bool,
        "idle_timeout_minutes": idle_min,
        "max_duration_minutes": max_dur_min,
        "job_timeout_minutes": job_timeout_minutes,
        "rust_cache": rust_cache,
        "cache_shared_key": cache_shared_key,
        "sccache": sccache,
        "nextest": nextest,
        "submodules": submodules_checkout,
    }
    plan.update(extra_caches)
    return plan


def write_outputs(outputs: dict[str, str]) -> None:
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if not gh_out:
        return
    with open(gh_out, "a", encoding="utf-8") as fh:
        for k, v in outputs.items():
            fh.write(f"{k}={v}\n")


def main() -> int:
    repo = os.environ["TARGET_REPO"].strip()
    token = os.environ["TARGET_TOKEN"].strip()
    in_sha = os.environ.get("IN_SHA", "").strip()
    in_ref = os.environ.get("IN_REF", "").strip()
    in_env_preset = os.environ.get("IN_ENV_PRESET", "").strip()
    in_runner = os.environ.get("IN_RUNNER", "").strip()
    in_setup_rust = os.environ.get("IN_SETUP_RUST", "auto").strip()
    in_enable_lavapipe = os.environ.get("IN_ENABLE_LAVAPIPE", "true").strip()
    in_enable_vdd = os.environ.get("IN_ENABLE_VDD", "true").strip()
    in_idle_min = os.environ.get("IN_IDLE_TIMEOUT_MINUTES", "").strip()
    in_max_dur_min = os.environ.get("IN_MAX_DURATION_MINUTES", "").strip()
    run_url = os.environ.get("RUN_URL", "").strip()

    default_branch = fetch_default_branch(token, repo)
    ref = in_ref or default_branch
    sha = in_sha or gh(token, "GET", f"https://api.github.com/repos/{repo}/commits/{ref}")["sha"]

    raw_cfg = fetch_repo_text(token, repo, ".pengj-templates/ci-worker.toml", sha)
    cfg = tomllib.loads(raw_cfg) if raw_cfg else None

    has_cargo_toml = fetch_repo_text(token, repo, "Cargo.toml", sha) is not None
    repo_hash = hashlib.sha256(repo.encode("utf-8")).hexdigest()[:8]

    plan = resolve_live_desktop_plan(
        cfg,
        repo_hash=repo_hash,
        env_preset=in_env_preset,
        runner=in_runner,
        setup_rust=in_setup_rust,
        enable_lavapipe=in_enable_lavapipe,
        enable_vdd=in_enable_vdd,
        idle_timeout_minutes=in_idle_min or DEFAULT_IDLE_TIMEOUT_MINUTES,
        max_duration_minutes=in_max_dur_min or DEFAULT_MAX_DURATION_MINUTES,
        has_cargo_toml=has_cargo_toml,
    )

    toolchain = detect_toolchain(token, repo, sha, cfg or {}) if plan["setup_rust"] else ""

    outputs = {
        "sha": sha,
        "ref": ref,
        "repo_hash": repo_hash,
        "env_preset": plan["env_preset"],
        "runs_on": plan["runs_on"],
        "setup_rust": "true" if plan["setup_rust"] else "false",
        "enable_lavapipe": "true" if plan["enable_lavapipe"] else "false",
        "enable_vdd": "true" if plan["enable_vdd"] else "false",
        "idle_timeout_minutes": str(plan["idle_timeout_minutes"]),
        "max_duration_minutes": str(plan["max_duration_minutes"]),
        "job_timeout_minutes": str(plan["job_timeout_minutes"]),
        "toolchain": toolchain,
        "submodules": plan["submodules"],
        "rust_cache": "true" if plan["rust_cache"] else "false",
        "cache_shared_key": plan["cache_shared_key"],
        "sccache": "true" if plan["sccache"] else "false",
        "nextest": "true" if plan["nextest"] else "false",
        "run_url": run_url,
    }
    for idx in range(MAX_EXTRA_CACHES):
        outputs[f"extra_cache_{idx}_path"] = plan[f"extra_cache_{idx}_path"]
        outputs[f"extra_cache_{idx}_key"] = plan[f"extra_cache_{idx}_key"]

    write_outputs(outputs)
    print(
        f"Resolved live-desktop {sha[:8]} ref={ref} runner={plan['runs_on']} "
        f"preset={plan['env_preset'] or '-'} rust={plan['setup_rust']} "
        f"lavapipe={plan['enable_lavapipe']} vdd={plan['enable_vdd']} "
        f"idle={plan['idle_timeout_minutes']}m max={plan['max_duration_minutes']}m"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
