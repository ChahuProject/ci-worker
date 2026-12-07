#!/usr/bin/env python3
"""Execute an isolated Ad-hoc command inside the checked-out target workspace.

Guardrails:
- Scrubs authentication remnants from `.git/config` before running any user command.
- Strips TARGET_TOKEN from the child process environment.
- Runs user command from env `ADHOC_CMD` (never shell-interpolated in YAML) with strict
  error handling (`set -euo pipefail` on POSIX, `$ErrorActionPreference = "Stop"` on Windows).
- Writes structured execution summary (exit_code, duration, metadata) to `$GITHUB_STEP_SUMMARY`.
"""
import os
import re
import subprocess
import sys
import time
import tomllib

from run_worker_job import load_github_env_updates, run_cmd

_SENSITIVE_ENV_KEYS = ("TARGET_TOKEN",)
_EXTRAHEADER_RE = re.compile(r"^\s*extraheader\s*=.*$", re.IGNORECASE)
_CRED_URL_RE = re.compile(r"(https?://)([^/@\s]+@)")


def sanitize_git_config(git_config_path: str) -> bool:
    """Remove auth extraheader lines and embedded URL credentials from a git config file."""
    if not os.path.isfile(git_config_path):
        return False
    with open(git_config_path, "r", encoding="utf-8", errors="replace") as f:
        original = f.read()

    cleaned_lines: list[str] = []
    for line in original.splitlines(keepends=True):
        if _EXTRAHEADER_RE.match(line):
            continue
        cleaned_lines.append(_CRED_URL_RE.sub(r"\1", line))

    cleaned = "".join(cleaned_lines)
    if cleaned != original:
        with open(git_config_path, "w", encoding="utf-8") as f:
            f.write(cleaned)
        return True
    return False


def build_adhoc_command_argv(cmd: str, *, is_windows: bool) -> list[str]:
    """Build strict-error-handling argv for executing an ad-hoc command."""
    if is_windows:
        script = (
            "$ErrorActionPreference = 'Stop'\n"
            "$PSNativeCommandUseErrorActionPreference = $true\n"
            f"{cmd}"
        )
        return ["pwsh", "-NoProfile", "-Command", script]
    return ["bash", "-euo", "pipefail", "-c", cmd]


def format_step_summary(
    *,
    exit_code: int,
    duration_sec: float,
    cmd: str,
    sha: str = "",
    ref: str = "",
    runner: str = "",
    env_preset: str = "",
) -> str:
    """Format a structured Markdown summary for $GITHUB_STEP_SUMMARY."""
    status = "success" if exit_code == 0 else "failure"
    cmd_preview = cmd.strip()
    if len(cmd_preview) > 1000:
        cmd_preview = cmd_preview[:1000] + "\n... (truncated)"
    lines = [
        "### Ad-hoc Run Summary",
        "",
        "| Field | Value |",
        "| :--- | :--- |",
        f"| Status | `{status}` |",
        f"| Exit Code | `{exit_code}` |",
        f"| Duration | `{duration_sec:.2f}s` |",
        f"| Runner | `{runner or '-'}` |",
        f"| Ref | `{ref or '-'}` |",
        f"| Commit | `{sha[:12] if sha else '-'}` |",
        f"| Env Preset | `{env_preset or 'none'}` |",
        "| Commit Status | `disabled (isolated ad-hoc)` |",
        "",
        "<details>",
        "<summary>Command</summary>",
        "",
        "```sh",
        cmd_preview,
        "```",
        "</details>",
        "",
    ]
    return "\n".join(lines)


def write_step_summary(summary_markdown: str, summary_path: str | None = None) -> None:
    path = summary_path if summary_path is not None else os.environ.get("GITHUB_STEP_SUMMARY", "")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        f.write(summary_markdown)
        if not summary_markdown.endswith("\n"):
            f.write("\n")


def apply_preset_setup(env: dict[str, str], env_preset: str, workspace_dir: str) -> None:
    """Apply `env` and execute `setup_commands` from a named [[job]] preset."""
    preset_id = (env_preset or "").strip()
    if not preset_id:
        return
    manifest_path = os.path.join(workspace_dir, ".pengj-templates", "ci-worker.toml")
    if not os.path.isfile(manifest_path):
        print(f"Error: Missing worker manifest for env_preset '{preset_id}': {manifest_path}", file=sys.stderr)
        sys.exit(1)

    with open(manifest_path, "rb") as f:
        cfg = tomllib.load(f)

    job = None
    for j in cfg.get("job") or []:
        if str(j.get("id", "")).strip() == preset_id:
            job = j
            break

    if job is None:
        print(f"Error: env_preset '{preset_id}' not found in {manifest_path}", file=sys.stderr)
        sys.exit(1)

    for k, v in (job.get("env") or {}).items():
        key = str(k)
        if key not in _SENSITIVE_ENV_KEYS:
            env[key] = str(v)

    gh_env = env.get("GITHUB_ENV", "")
    gh_path = env.get("GITHUB_PATH", "")
    env_offset = os.path.getsize(gh_env) if gh_env and os.path.isfile(gh_env) else 0
    path_offset = os.path.getsize(gh_path) if gh_path and os.path.isfile(gh_path) else 0

    for setup_cmd in job.get("setup_commands") or []:
        if str(setup_cmd).strip():
            run_cmd(str(setup_cmd), env)
            env_offset, path_offset = load_github_env_updates(env, env_offset, path_offset)


def main():
    workspace_dir = os.getcwd()
    sanitize_git_config(os.path.join(workspace_dir, ".git", "config"))

    env = os.environ.copy()
    for sensitive in _SENSITIVE_ENV_KEYS:
        env.pop(sensitive, None)

    cmd = env.get("ADHOC_CMD", "")
    if not cmd.strip():
        print("Error: ADHOC_CMD environment variable is empty.", file=sys.stderr)
        sys.exit(2)

    env_preset = env.get("ADHOC_ENV_PRESET", "").strip()
    sha = env.get("ADHOC_SHA", "").strip()
    ref = env.get("ADHOC_REF", "").strip()
    runner = env.get("ADHOC_RUNNER", "").strip()

    if env_preset:
        print(f"==> Applying env_preset '{env_preset}'", flush=True)
        apply_preset_setup(env, env_preset, workspace_dir)

    argv = build_adhoc_command_argv(cmd, is_windows=(os.name == "nt"))
    print("==> Executing ad-hoc command", flush=True)
    start = time.monotonic()
    exit_code = 1
    try:
        res = subprocess.run(argv, env=env)
        exit_code = res.returncode
    finally:
        duration = time.monotonic() - start
        summary = format_step_summary(
            exit_code=exit_code,
            duration_sec=duration,
            cmd=cmd,
            sha=sha,
            ref=ref,
            runner=runner,
            env_preset=env_preset,
        )
        write_step_summary(summary)
        print(f"==> Ad-hoc command finished with exit_code={exit_code} in {duration:.2f}s", flush=True)

    if exit_code != 0:
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
