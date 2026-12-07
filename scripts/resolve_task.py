#!/usr/bin/env python3
"""Resolve a named [[task]] from `.pengj-templates/ci-worker.toml` and validate its params.

Guardrail: This script NEVER writes GitHub Commit Statuses to TARGET_REPO.
"""
import hashlib
import json
import os
import re
import sys
import tomllib

from resolve_adhoc import (
    DEFAULT_ADHOC_RUNNER,
    find_preset_job,
    parse_apt_packages,
    parse_timeout_minutes,
)
from resolve_worker import (
    MAX_EXTRA_CACHES,
    _normalize_str_list,
    detect_toolchain,
    fetch_default_branch,
    fetch_repo_text,
    gh,
    resolve_cache_shared_key,
    resolve_extra_caches,
)

DEFAULT_TASK_TIMEOUT_MINUTES = 30
_PARAM_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")


def find_task_def(cfg: dict | None, task_id: str) -> dict:
    tid = (task_id or "").strip()
    if not tid:
        raise ValueError("Task 'task' input is required and cannot be empty.")
    if not cfg:
        raise ValueError(
            f"Task '{tid}' requested, but .pengj-templates/ci-worker.toml was not found."
        )
    for task in cfg.get("task") or []:
        if str(task.get("id") or "").strip() == tid:
            return task
    raise ValueError(f"Task '{tid}' not found in .pengj-templates/ci-worker.toml.")


def _parse_params_spec(raw_spec) -> dict[str, dict]:
    """Normalize [[task]].params declaration into {param_name: {required, default, choices}}."""
    if not raw_spec:
        return {}
    specs: dict[str, dict] = {}
    if isinstance(raw_spec, list):
        for item in raw_spec:
            key = str(item).strip()
            if not key:
                continue
            if not _PARAM_KEY_RE.match(key):
                raise ValueError(f"Invalid declared task param name: {key!r}")
            specs[key] = {"required": False, "default": None, "choices": None}
        return specs
    if isinstance(raw_spec, dict):
        for raw_key, cfg_val in raw_spec.items():
            key = str(raw_key).strip()
            if not _PARAM_KEY_RE.match(key):
                raise ValueError(f"Invalid declared task param name: {key!r}")
            if isinstance(cfg_val, dict):
                required = bool(cfg_val.get("required", False))
                default = cfg_val.get("default")
                if default is not None:
                    default = str(default)
                raw_choices = cfg_val.get("choices")
                choices = [str(c) for c in raw_choices] if isinstance(raw_choices, list) and raw_choices else None
                specs[key] = {"required": required, "default": default, "choices": choices}
            else:
                specs[key] = {
                    "required": False,
                    "default": "" if cfg_val is None else str(cfg_val),
                    "choices": None,
                }
        return specs
    raise ValueError("Task 'params' declaration must be a table or list of param names.")


def to_task_param_env_key(param_name: str) -> str:
    return "TASK_PARAM_" + param_name.replace("-", "_").upper()


def validate_and_resolve_params(task_def: dict, raw_params: str | dict | None) -> dict[str, str]:
    """Validate incoming params JSON against [[task]].params and return {TASK_PARAM_*: value}."""
    specs = _parse_params_spec(task_def.get("params"))

    if raw_params is None or (isinstance(raw_params, str) and not raw_params.strip()):
        provided: dict = {}
    elif isinstance(raw_params, dict):
        provided = raw_params
    else:
        try:
            provided = json.loads(str(raw_params))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid params JSON: {exc}") from exc
        if not isinstance(provided, dict):
            raise ValueError("Task params must be a JSON object (key-value map).")

    normalized_provided: dict[str, str] = {}
    for raw_k, raw_v in provided.items():
        key = str(raw_k).strip()
        if not _PARAM_KEY_RE.match(key):
            raise ValueError(f"Invalid task param key: {key!r}")
        if key not in specs:
            allowed = ", ".join(sorted(specs.keys())) or "none"
            raise ValueError(f"Unknown task param {key!r} (allowed: {allowed})")
        if isinstance(raw_v, (dict, list)):
            normalized_provided[key] = json.dumps(raw_v, separators=(",", ":"))
        elif isinstance(raw_v, bool):
            normalized_provided[key] = "true" if raw_v else "false"
        elif raw_v is None:
            normalized_provided[key] = ""
        else:
            normalized_provided[key] = str(raw_v)

    env_map: dict[str, str] = {}
    for key, spec in specs.items():
        if key in normalized_provided:
            val = normalized_provided[key]
        elif spec["default"] is not None:
            val = spec["default"]
        elif spec["required"]:
            raise ValueError(f"Missing required task param: {key!r}")
        else:
            continue

        choices = spec["choices"]
        if choices is not None and val not in choices:
            raise ValueError(f"Invalid value {val!r} for task param {key!r} (expected one of {choices})")

        env_map[to_task_param_env_key(key)] = val

    return env_map


def resolve_task_plan(
    cfg: dict | None,
    *,
    repo_hash: str,
    task_id: str,
    params_raw: str | dict | None = "{}",
    has_cargo_toml: bool = False,
) -> dict:
    """Resolve a [[task]] definition and optional env_preset into a concrete execution plan."""
    task = find_task_def(cfg, task_id)
    tid = str(task["id"]).strip()
    tname = str(task.get("name") or tid).strip()

    commands = _normalize_str_list(task.get("commands"))
    if not commands:
        raise ValueError(f"Task '{tid}' defines no commands in .pengj-templates/ci-worker.toml.")

    params_env = validate_and_resolve_params(task, params_raw)

    preset_id = str(task.get("env_preset") or "").strip()
    preset = find_preset_job(cfg, preset_id) if preset_id else None

    task_runs_on = str(task.get("runs_on") or "").strip()
    preset_runs_on = str(preset.get("runs_on") or "").strip() if preset else ""
    runs_on = task_runs_on or preset_runs_on or DEFAULT_ADHOC_RUNNER
    is_windows = runs_on.lower().startswith("windows")

    raw_timeout = task.get("timeout_minutes")
    if raw_timeout is None:
        raw_timeout = preset.get("timeout_minutes") if preset else DEFAULT_TASK_TIMEOUT_MINUTES
    timeout = parse_timeout_minutes(raw_timeout)

    preset_apts = parse_apt_packages(preset.get("apt_packages") if preset else None)
    task_apts = parse_apt_packages(task.get("apt_packages"))
    merged_apts = list(dict.fromkeys(preset_apts + task_apts))

    def _bool_opt(field: str, default: bool) -> bool:
        if field in task and task[field] is not None:
            return bool(task[field])
        if preset is not None and field in preset and preset[field] is not None:
            return bool(preset[field])
        return default

    rust_cache_pref = _bool_opt("rust_cache", True)
    rust_cache_targets = _bool_opt("rust_cache_targets", True)
    sccache_pref = _bool_opt("sccache", False)
    nextest_pref = _bool_opt("nextest", False)

    setup_rust = bool(
        has_cargo_toml
        or task.get("rust_cache") is True
        or task.get("sccache") is True
        or task.get("nextest") is True
        or (preset is not None and preset.get("rust_cache") is True)
    )
    rust_cache = bool(setup_rust and rust_cache_pref)
    sccache = bool(setup_rust and sccache_pref)
    nextest = bool(setup_rust and nextest_pref)

    if preset:
        cache_shared_key = resolve_cache_shared_key(
            repo_hash,
            preset_id,
            str(preset.get("cache_shared_key") or ""),
        )
    else:
        cache_shared_key = f"{repo_hash}-task-{tid}"

    extra_caches = resolve_extra_caches(preset.get("extra_cache") if preset else [])

    submodules_mode = str((cfg or {}).get("submodules") or "none").strip().lower()
    submodules_checkout = {
        "none": "false",
        "shallow": "true",
        "recursive": "recursive",
    }.get(submodules_mode, "false")

    artifacts = _normalize_str_list(task.get("artifacts"))
    artifacts_on_failure = _normalize_str_list(task.get("artifacts_on_failure"))

    plan = {
        "task_id": tid,
        "task_name": tname,
        "env_preset": preset_id,
        "runs_on": runs_on,
        "is_windows": is_windows,
        "setup_rust": setup_rust,
        "apt_packages": " ".join(merged_apts),
        "rust_cache": rust_cache,
        "rust_cache_targets": rust_cache_targets,
        "cache_shared_key": cache_shared_key,
        "save_cache": False,
        "sccache": sccache,
        "nextest": nextest,
        "submodules": submodules_checkout,
        "timeout_minutes": timeout,
        "params_env": params_env,
        "artifacts": artifacts,
        "artifacts_on_failure": artifacts_on_failure,
    }
    plan.update(extra_caches)
    return plan


def main():
    repo = os.environ["TARGET_REPO"].strip()
    token = os.environ["TARGET_TOKEN"].strip()
    task_id = os.environ.get("IN_TASK", "").strip()
    params_raw = os.environ.get("IN_PARAMS", "").strip()
    sha = os.environ.get("IN_SHA", "").strip()
    in_ref = os.environ.get("IN_REF", "").strip()
    run_url = os.environ["RUN_URL"].strip()
    repo_hash = hashlib.sha256(repo.encode("utf-8")).hexdigest()[:8]

    detected_default_branch = fetch_default_branch(token, repo)
    ref = in_ref or detected_default_branch

    if not sha:
        c = gh(token, "GET", f"https://api.github.com/repos/{repo}/commits/{ref}")
        sha = c["sha"]

    manifest_raw = fetch_repo_text(token, repo, ".pengj-templates/ci-worker.toml", sha)
    cfg = tomllib.loads(manifest_raw) if manifest_raw else None
    has_cargo_toml = fetch_repo_text(token, repo, "Cargo.toml", sha) is not None

    try:
        plan = resolve_task_plan(
            cfg,
            repo_hash=repo_hash,
            task_id=task_id,
            params_raw=params_raw,
            has_cargo_toml=has_cargo_toml,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    toolchain = detect_toolchain(token, repo, sha, cfg or {}) if plan["setup_rust"] else ""

    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"task_id={plan['task_id']}\n")
        out.write(f"task_name={plan['task_name']}\n")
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
        out.write(f"rust_cache_targets={'true' if plan['rust_cache_targets'] else 'false'}\n")
        out.write(f"cache_shared_key={plan['cache_shared_key']}\n")
        out.write(f"sccache={'true' if plan['sccache'] else 'false'}\n")
        out.write(f"nextest={'true' if plan['nextest'] else 'false'}\n")
        out.write(f"timeout_minutes={plan['timeout_minutes']}\n")
        out.write(f"params_env_json={json.dumps(plan['params_env'], separators=(',', ':'))}\n")
        out.write(f"artifacts_json={json.dumps(plan['artifacts'], separators=(',', ':'))}\n")
        out.write(
            f"artifacts_on_failure_json={json.dumps(plan['artifacts_on_failure'], separators=(',', ':'))}\n"
        )
        out.write(f"run_url={run_url}\n")
        for idx in range(MAX_EXTRA_CACHES):
            out.write(f"extra_cache_{idx}_path={plan[f'extra_cache_{idx}_path']}\n")
            out.write(f"extra_cache_{idx}_key={plan[f'extra_cache_{idx}_key']}\n")

    print(
        f"Resolved task '{plan['task_id']}' for {repo}@{sha[:8]} ref={ref} "
        f"preset={plan['env_preset'] or '-'} runner={plan['runs_on']} "
        f"params={sorted(plan['params_env'].keys()) or '-'} "
        f"timeout={plan['timeout_minutes']}m (no Commit Status posted)"
    )


if __name__ == "__main__":
    main()
