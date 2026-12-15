#!/usr/bin/env python3
"""Resolve inputs and optional env_preset for the cross-platform live-devbox / live-desktop workflow.

Guardrails:
- NEVER writes GitHub Commit Statuses to TARGET_REPO.
- Supports both Linux (ubuntu-24.04) and Windows (windows-2025) runners.
- Enforces CARGO_INCREMENTAL=1 with layered sccache coexistence (third-party crates hit sccache while workspace crates use local incremental builds).
- Enforces bounded idle timeout (15..180 min, default 45; values <15 clamped to 15) and soft max duration (5..345 min, default 330).
- Rejects any non-empty startup_cmd so warm DevBox stays a thin-entry fast boot (all builds/tests run inside the session via `acquire -> exec`).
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

DEFAULT_LINUX_RUNNER = "ubuntu-24.04"
DEFAULT_WINDOWS_RUNNER = "windows-2025"
DEFAULT_DESKTOP_RUNNER = DEFAULT_WINDOWS_RUNNER
DEFAULT_IDLE_TIMEOUT_MINUTES = 45
MIN_IDLE_TIMEOUT_MINUTES = 15
MAX_IDLE_TIMEOUT_MINUTES = 180

DEFAULT_MAX_DURATION_MINUTES = 330
MIN_MAX_DURATION_MINUTES = 5
MAX_MAX_DURATION_MINUTES = 345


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


def validate_startup_cmd(startup_cmd: str) -> str:
    """Reject any non-empty startup_cmd; Live DevBox must remain a thin-entry fast boot."""
    text = (startup_cmd or "").strip()
    if text:
        raise ValueError(
            "startup_cmd has been removed from Live DevBox boot. "
            "Keep the warm DevBox workflow as a thin fast-boot entry: start the worker without "
            "build/test commands, then acquire it via live_desktop_client.py and run all builds, "
            "setup, and tests inside the session via `git-sync` + `exec`, returning it with `release`."
        )
    return ""


def infer_os_from_runner(runner: str) -> str:
    low = (runner or "").strip().lower()
    if low.startswith(("ubuntu", "linux")):
        return "linux"
    if low.startswith("windows"):
        return "windows"
    raise ValueError(
        f"Unsupported runner OS for live-devbox: {runner!r} (expected linux/ubuntu-* or windows-*)"
    )


def resolve_live_desktop_plan(
    cfg: dict | None,
    *,
    repo_hash: str,
    os_mode: str = "",
    enable_desktop: str | bool | None = None,
    env_preset: str = "",
    runner: str = "",
    setup_rust: str = "auto",
    enable_incremental: str | bool = True,
    enable_lavapipe: str | bool = True,
    enable_vdd: str | bool = True,
    idle_timeout_minutes: str | int | None = DEFAULT_IDLE_TIMEOUT_MINUTES,
    max_duration_minutes: str | int | None = DEFAULT_MAX_DURATION_MINUTES,
    startup_cmd: str = "",
    has_cargo_toml: bool = False,
    cache_base_repo: str = "",
    cache_base_tag: str = "",
) -> dict:
    """Resolve live-devbox / live-desktop workflow inputs and optional [[job]] preset into a run plan."""
    validate_startup_cmd(startup_cmd)
    preset_id = (env_preset or "").strip()
    preset = find_preset_job(cfg, preset_id)

    raw_os = (os_mode or "").strip().lower()
    if raw_os not in ("", "linux", "windows"):
        raise ValueError(f"Invalid os_mode: {os_mode!r} (expected 'linux' or 'windows')")

    runner_in = (runner or "").strip()
    preset_runs_on = str(preset.get("runs_on") or "").strip() if preset else ""

    # Determine os_mode first (explicit os_mode > explicit runner > preset runs_on > default windows for compat)
    if raw_os:
        resolved_os = raw_os
    elif runner_in:
        resolved_os = infer_os_from_runner(runner_in)
    elif preset_runs_on:
        resolved_os = infer_os_from_runner(preset_runs_on)
    else:
        resolved_os = "windows"

    default_runner = DEFAULT_LINUX_RUNNER if resolved_os == "linux" else DEFAULT_WINDOWS_RUNNER

    if runner_in:
        runner_os = infer_os_from_runner(runner_in)
        if raw_os and runner_os != resolved_os:
            # If caller explicitly passed os_mode=linux while leaving workflow default runner=windows-2025,
            # switch to the default runner for resolved_os instead of failing unexpectedly;
            # reject only when caller passed a non-default mismatched runner.
            if runner_in in (DEFAULT_LINUX_RUNNER, DEFAULT_WINDOWS_RUNNER):
                runs_on = default_runner
            else:
                raise ValueError(
                    f"Runner {runner_in!r} (os={runner_os}) conflicts with os_mode={resolved_os!r}"
                )
        else:
            runs_on = runner_in
    elif preset_runs_on and infer_os_from_runner(preset_runs_on) == resolved_os:
        runs_on = preset_runs_on
    else:
        runs_on = default_runner

    # Default desktop: False on Linux (headless fast-compile), True on Windows (backward compat)
    default_desktop = resolved_os == "windows"
    desktop_bool = parse_bool_flag(enable_desktop, default=default_desktop)

    setup_rust_bool = resolve_setup_rust(setup_rust, has_cargo_toml=has_cargo_toml, preset=preset)
    incremental_bool = parse_bool_flag(enable_incremental, default=True)
    lavapipe_bool = parse_bool_flag(enable_lavapipe, default=True) if desktop_bool else False
    vdd_bool = parse_bool_flag(enable_vdd, default=True) if (desktop_bool and resolved_os == "windows") else False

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
    effective_min_idle = min(MIN_IDLE_TIMEOUT_MINUTES, max_dur_min)
    if idle_min < effective_min_idle:
        print(
            f"::warning::idle_timeout_minutes={idle_min} is below warm-pool floor ({effective_min_idle}m); "
            f"clamping to {effective_min_idle}m to preserve warm DevBox reuse."
        )
        idle_min = effective_min_idle
    if idle_min > max_dur_min:
        idle_min = max_dur_min

    if preset:
        cache_shared_key = resolve_cache_shared_key(
            repo_hash,
            preset_id,
            str(preset.get("cache_shared_key") or ""),
        )
    else:
        cache_shared_key = f"{repo_hash}-{resolved_os}"

    rust_cache = bool(setup_rust_bool and (preset.get("rust_cache", True) if preset else True))
    # Layered caching: third-party crates hit sccache while workspace crates keep CARGO_INCREMENTAL=1.
    # Default sccache=True whenever setup_rust is enabled, unless the preset explicitly disables it.
    if not setup_rust_bool:
        sccache = False
    elif preset and "sccache" in preset:
        sccache = parse_bool_flag(preset.get("sccache"), default=True)
    else:
        sccache = True

    resolved_cache_base_repo = (
        (cache_base_repo or "").strip()
        or (str(preset.get("cache_base_repo") or "").strip() if preset else "")
        or str((cfg or {}).get("cache_base_repo") or "").strip()
    )
    resolved_cache_base_tag = (
        (cache_base_tag or "").strip()
        or (str(preset.get("cache_base_tag") or "").strip() if preset else "")
        or str((cfg or {}).get("cache_base_tag") or "").strip()
    )
    nextest = bool(setup_rust_bool and (preset.get("nextest", False) if preset else False))
    extra_caches = resolve_extra_caches(preset.get("extra_cache") if preset else [])

    submodules_mode = str((cfg or {}).get("submodules") or "none").strip().lower()
    submodules_checkout = {
        "none": "false",
        "shallow": "true",
        "recursive": "recursive",
    }.get(submodules_mode, "false")

    # Add 15 minutes buffer to GitHub job timeout for checkout + setup + clean teardown (stay < 360m hard kill)
    job_timeout_minutes = min(max_dur_min + 15, 355)

    plan = {
        "os_mode": resolved_os,
        "enable_desktop": desktop_bool,
        "cargo_incremental": incremental_bool,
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
        "cache_base_repo": resolved_cache_base_repo,
        "cache_base_tag": resolved_cache_base_tag,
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
    in_os_mode = os.environ.get("IN_OS_MODE", "").strip()
    in_enable_desktop = os.environ.get("IN_ENABLE_DESKTOP", "").strip()
    in_env_preset = os.environ.get("IN_ENV_PRESET", "").strip()
    in_runner = os.environ.get("IN_RUNNER", "").strip()
    in_setup_rust = os.environ.get("IN_SETUP_RUST", "auto").strip()
    in_enable_incremental = os.environ.get("IN_ENABLE_INCREMENTAL", "true").strip()
    in_enable_lavapipe = os.environ.get("IN_ENABLE_LAVAPIPE", "true").strip()
    in_enable_vdd = os.environ.get("IN_ENABLE_VDD", "true").strip()
    in_idle_min = os.environ.get("IN_IDLE_TIMEOUT_MINUTES", "").strip()
    in_max_dur_min = os.environ.get("IN_MAX_DURATION_MINUTES", "").strip()
    in_startup_cmd = os.environ.get("IN_STARTUP_CMD", "").strip()
    in_cache_base_repo = os.environ.get("IN_CACHE_BASE_REPO", "").strip()
    in_cache_base_tag = os.environ.get("IN_CACHE_BASE_TAG", "").strip()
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
        os_mode=in_os_mode,
        enable_desktop=in_enable_desktop if in_enable_desktop != "" else None,
        env_preset=in_env_preset,
        runner=in_runner,
        setup_rust=in_setup_rust,
        enable_incremental=in_enable_incremental,
        enable_lavapipe=in_enable_lavapipe,
        enable_vdd=in_enable_vdd,
        idle_timeout_minutes=in_idle_min or DEFAULT_IDLE_TIMEOUT_MINUTES,
        max_duration_minutes=in_max_dur_min or DEFAULT_MAX_DURATION_MINUTES,
        startup_cmd=in_startup_cmd,
        has_cargo_toml=has_cargo_toml,
        cache_base_repo=in_cache_base_repo,
        cache_base_tag=in_cache_base_tag,
    )

    toolchain = detect_toolchain(token, repo, sha, cfg or {}) if plan["setup_rust"] else ""

    outputs = {
        "sha": sha,
        "ref": ref,
        "repo_hash": repo_hash,
        "os_mode": plan["os_mode"],
        "enable_desktop": "true" if plan["enable_desktop"] else "false",
        "cargo_incremental": "true" if plan["cargo_incremental"] else "false",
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
        "cache_base_repo": plan["cache_base_repo"],
        "cache_base_tag": plan["cache_base_tag"],
        "sccache": "true" if plan["sccache"] else "false",
        "nextest": "true" if plan["nextest"] else "false",
        "run_url": run_url,
    }
    for idx in range(MAX_EXTRA_CACHES):
        outputs[f"extra_cache_{idx}_path"] = plan[f"extra_cache_{idx}_path"]
        outputs[f"extra_cache_{idx}_key"] = plan[f"extra_cache_{idx}_key"]

    write_outputs(outputs)
    print(
        f"Resolved live-devbox {sha[:8]} ref={ref} os={plan['os_mode']} desktop={plan['enable_desktop']} "
        f"runner={plan['runs_on']} preset={plan['env_preset'] or '-'} rust={plan['setup_rust']} "
        f"incremental={plan['cargo_incremental']} lavapipe={plan['enable_lavapipe']} vdd={plan['enable_vdd']} "
        f"idle={plan['idle_timeout_minutes']}m max={plan['max_duration_minutes']}m"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
