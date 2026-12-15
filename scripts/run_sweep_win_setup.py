#!/usr/bin/env python3
"""Run Windows setup_commands and export env vars declared in .pengj-templates/ci-worker.toml."""

from __future__ import annotations

import argparse
import os
import pathlib
import subprocess
import sys
import tomllib


def collect_windows_setup(config_path: pathlib.Path) -> tuple[list[str], dict[str, str]]:
    """Collect deduplicated setup_commands and merged env vars from Windows jobs."""
    setup_cmds: list[str] = []
    env_vars: dict[str, str] = {}

    if config_path.is_file():
        with config_path.open("rb") as f:
            data = tomllib.load(f)
        for job in data.get("job", []):
            runs_on = str(job.get("runs_on", "")).lower()
            if not runs_on.startswith("windows"):
                continue
            for cmd in job.get("setup_commands", []):
                cmd_str = str(cmd).strip()
                if cmd_str and cmd_str not in setup_cmds:
                    setup_cmds.append(cmd_str)
            for k, v in (job.get("env") or {}).items():
                env_vars.setdefault(str(k), str(v))

    env_vars.setdefault("UNBOUND_TEST_GPU", "cpu")
    return setup_cmds, env_vars


def export_github_env(env_vars: dict[str, str], github_env_path: str | None) -> None:
    """Append env vars to GITHUB_ENV if present."""
    if not github_env_path or not env_vars:
        return
    with open(github_env_path, "a", encoding="utf-8") as ef:
        for k, v in env_vars.items():
            ef.write(f"{k}={v}\n")
            print(f"Exported sweep env: {k}={v}", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run target repo Windows setup for scheduled sweep")
    parser.add_argument("--target-dir", required=True, help="Path to checked-out target repository")
    args = parser.parse_args(argv)

    target_dir = pathlib.Path(args.target_dir).resolve()
    config_path = target_dir / ".pengj-templates" / "ci-worker.toml"
    setup_cmds, env_vars = collect_windows_setup(config_path)
    export_github_env(env_vars, os.environ.get("GITHUB_ENV"))

    for cmd in setup_cmds:
        print(f"==> Running Windows setup command: {cmd}", flush=True)
        res = subprocess.run(["pwsh", "-NoProfile", "-Command", cmd], cwd=target_dir, check=False)
        if res.returncode != 0:
            print(f"Windows setup command failed (exit {res.returncode}): {cmd}", file=sys.stderr, flush=True)
            return res.returncode

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
