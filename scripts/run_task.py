#!/usr/bin/env python3
"""Execute a named [[task]] from `.pengj-templates/ci-worker.toml` inside the target workspace.

Guardrails:
- Scrubs authentication remnants from `.git/config` before running any setup or task commands.
- Strips TARGET_TOKEN from the child process environment.
- Injects validated TASK_PARAM_<UPPER_KEY> environment variables from TASK_PARAMS_ENV_JSON.
- Writes structured execution summary to $GITHUB_STEP_SUMMARY.
"""
import json
import os
import subprocess
import sys
import time
import tomllib

from run_adhoc import apply_preset_setup, sanitize_git_config, write_step_summary
from run_worker_job import load_github_env_updates, run_cmd

_SENSITIVE_ENV_KEYS = ("TARGET_TOKEN",)


def load_task_params_env(raw_json: str) -> dict[str, str]:
    text = (raw_json or "").strip()
    if not text:
        return {}
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("TASK_PARAMS_ENV_JSON must be a JSON object.")
    result: dict[str, str] = {}
    for k, v in parsed.items():
        key = str(k).strip()
        if not key.startswith("TASK_PARAM_"):
            raise ValueError(f"Refusing to inject non-TASK_PARAM_ env key: {key!r}")
        result[key] = str(v)
    return result


def format_task_summary(
    *,
    task_id: str,
    task_name: str,
    exit_code: int,
    duration_sec: float,
    sha: str = "",
    ref: str = "",
    runner: str = "",
    env_preset: str = "",
    params_env: dict[str, str] | None = None,
) -> str:
    status = "success" if exit_code == 0 else "failure"
    param_keys = ", ".join(sorted((params_env or {}).keys())) or "none"
    lines = [
        f"### Task Run Summary (`{task_name or task_id}`)",
        "",
        "| Field | Value |",
        "| :--- | :--- |",
        f"| Task ID | `{task_id}` |",
        f"| Status | `{status}` |",
        f"| Exit Code | `{exit_code}` |",
        f"| Duration | `{duration_sec:.2f}s` |",
        f"| Runner | `{runner or '-'}` |",
        f"| Ref | `{ref or '-'}` |",
        f"| Commit | `{sha[:12] if sha else '-'}` |",
        f"| Env Preset | `{env_preset or 'none'}` |",
        f"| Params | `{param_keys}` |",
        "| Commit Status | `disabled (on-demand task)` |",
        "",
    ]
    return "\n".join(lines)


def execute_task_commands(
    task: dict,
    env: dict[str, str],
    *,
    env_preset: str = "",
    params_env: dict[str, str] | None = None,
    workspace_dir: str = ".",
) -> int:
    """Apply preset setup, task env, validated TASK_PARAM_* env, setup_commands, and commands."""
    if env_preset:
        print(f"==> Applying env_preset '{env_preset}'", flush=True)
        apply_preset_setup(env, env_preset, workspace_dir)

    for k, v in (task.get("env") or {}).items():
        key = str(k)
        if key not in _SENSITIVE_ENV_KEYS:
            env[key] = str(v)

    if params_env:
        env.update(params_env)

    gh_env = env.get("GITHUB_ENV", "")
    gh_path = env.get("GITHUB_PATH", "")
    env_offset = os.path.getsize(gh_env) if gh_env and os.path.isfile(gh_env) else 0
    path_offset = os.path.getsize(gh_path) if gh_path and os.path.isfile(gh_path) else 0

    for setup_cmd in task.get("setup_commands") or []:
        if str(setup_cmd).strip():
            run_cmd(str(setup_cmd), env)
            env_offset, path_offset = load_github_env_updates(env, env_offset, path_offset)

    commands = [str(c) for c in (task.get("commands") or []) if str(c).strip()]
    for cmd in commands:
        print(f"\n==> {cmd}", flush=True)
        res = subprocess.run(cmd, shell=True, env=env)
        if res.returncode != 0:
            return res.returncode
    return 0


def main():
    workspace_dir = os.getcwd()
    sanitize_git_config(os.path.join(workspace_dir, ".git", "config"))

    manifest_path = os.path.join(workspace_dir, ".pengj-templates", "ci-worker.toml")
    if not os.path.isfile(manifest_path):
        print(f"Error: Missing worker manifest: {manifest_path}", file=sys.stderr)
        sys.exit(1)

    with open(manifest_path, "rb") as f:
        cfg = tomllib.load(f)

    env = os.environ.copy()
    for sensitive in _SENSITIVE_ENV_KEYS:
        env.pop(sensitive, None)

    task_id = (sys.argv[1] if len(sys.argv) > 1 else env.get("TASK_ID", "")).strip()
    if not task_id:
        print("Usage: run_task.py <task_id>", file=sys.stderr)
        sys.exit(2)

    task = None
    for t in cfg.get("task") or []:
        if str(t.get("id") or "").strip() == task_id:
            task = t
            break

    if task is None:
        print(f"Error: Task '{task_id}' not found in {manifest_path}", file=sys.stderr)
        sys.exit(1)

    try:
        params_env = load_task_params_env(env.get("TASK_PARAMS_ENV_JSON", ""))
    except Exception as exc:
        print(f"Error loading task params: {exc}", file=sys.stderr)
        sys.exit(1)

    env_preset = (env.get("TASK_ENV_PRESET") or str(task.get("env_preset") or "")).strip()
    task_name = str(task.get("name") or task_id).strip()
    sha = env.get("TASK_SHA", "").strip()
    ref = env.get("TASK_REF", "").strip()
    runner = env.get("TASK_RUNNER", "").strip()

    start = time.monotonic()
    exit_code = 1
    try:
        exit_code = execute_task_commands(
            task,
            env,
            env_preset=env_preset,
            params_env=params_env,
            workspace_dir=workspace_dir,
        )
    except SystemExit as exc:
        exit_code = exc.code if isinstance(exc.code, int) else 1
    finally:
        duration = time.monotonic() - start
        summary = format_task_summary(
            task_id=task_id,
            task_name=task_name,
            exit_code=exit_code,
            duration_sec=duration,
            sha=sha,
            ref=ref,
            runner=runner,
            env_preset=env_preset,
            params_env=params_env,
        )
        write_step_summary(summary)
        print(f"==> Task '{task_id}' finished with exit_code={exit_code} in {duration:.2f}s", flush=True)

    if exit_code != 0:
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
