#!/usr/bin/env python3
"""Manifest-driven sweep runner for multi-target private repositories.

Reads `.pengj-templates/ci-worker.toml` in the checked-out target directory and
executes Linux-compatible `[[job]]` entries (suite containing `all` or `linux`)
plus any `[gate].commands` with scrubbed credentials.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

_SCRUB_ENV_KEYS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "TARGET_TOKEN",
    "PROXY_TOKEN",
    "TARGET_APP_ID",
    "TARGET_APP_PRIVATE_KEY",
    "SYNC_FORKS_TOKEN",
)


def clean_child_env(extra: dict[str, Any] | None = None) -> dict[str, str]:
    """Build a subprocess environment stripped of GitHub credentials."""
    env = {k: v for k, v in os.environ.items() if k not in _SCRUB_ENV_KEYS}
    if extra:
        for k, v in extra.items():
            env[str(k)] = str(v)
    return env


def load_manifest(target_dir: Path) -> dict[str, Any]:
    manifest_path = target_dir / ".pengj-templates" / "ci-worker.toml"
    if not manifest_path.is_file():
        return {}
    with manifest_path.open("rb") as fh:
        data = tomllib.load(fh)
    return data if isinstance(data, dict) else {}


def select_linux_jobs(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    jobs = manifest.get("job")
    if not isinstance(jobs, list):
        return []
    selected: list[dict[str, Any]] = []
    for job in jobs:
        if not isinstance(job, dict):
            continue
        runs_on = str(job.get("runs_on") or "ubuntu-latest").lower()
        if "windows" in runs_on or "macos" in runs_on:
            continue
        suite = job.get("suite")
        if isinstance(suite, list) and suite:
            suites_lower = {str(s).lower() for s in suite}
            if not (suites_lower & {"all", "linux", "fast"}):
                continue
        selected.append(job)
    return selected


def run_shell_commands(
    commands: list[str],
    cwd: Path,
    env: dict[str, str],
    label: str,
) -> bool:
    for cmd in commands:
        cmd_str = str(cmd).strip()
        if not cmd_str:
            continue
        print(f"==> [{label}] {cmd_str}", flush=True)
        proc = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", cmd_str],
            cwd=str(cwd),
            env=env,
            check=False,
        )
        if proc.returncode != 0:
            print(f"::error::[{label}] command failed (rc={proc.returncode}): {cmd_str}", flush=True)
            return False
    return True


def run_manifest_sweep(target_dir: Path) -> int:
    manifest = load_manifest(target_dir)
    base_env = clean_child_env()
    failed = False

    cli = shutil.which("pengj-templates-cli")
    gate_cfg = manifest.get("gate") if isinstance(manifest.get("gate"), dict) else {}
    if cli and gate_cfg.get("enabled", True) is not False:
        cli_checks: list[tuple[str, list[str]]] = [("adr", [cli, "gate", "check-adr"])]
        if (target_dir / "Cargo.toml").is_file() or (target_dir / "Cargo.lock").is_file():
            cli_checks.append(("cargo-lock", [cli, "gate", "check-cargo-lock"]))
        if (target_dir / ".pengj-templates" / "gate.toml").is_file():
            cli_checks.append(("lang-guard", [cli, "gate", "check"]))
            cli_checks.append(("copy-lang", [cli, "check-lang", "--dir", "."]))
        for name, cmd in cli_checks:
            print(f"==> [gate:{name}] {' '.join(cmd)}", flush=True)
            proc = subprocess.run(cmd, cwd=str(target_dir), env=base_env, check=False)
            if proc.returncode != 0:
                print(f"::error::[gate:{name}] failed with rc={proc.returncode}", flush=True)
                failed = True

    gate_commands = gate_cfg.get("commands")
    if isinstance(gate_commands, list) and gate_commands:
        if not run_shell_commands([str(c) for c in gate_commands], target_dir, base_env, "gate"):
            failed = True

    jobs = select_linux_jobs(manifest)
    for job in jobs:
        job_id = str(job.get("id") or "job")
        job_env = clean_child_env(job.get("env") if isinstance(job.get("env"), dict) else None)
        setup_cmds = job.get("setup_commands")
        if isinstance(setup_cmds, list) and setup_cmds:
            if not run_shell_commands([str(c) for c in setup_cmds], target_dir, job_env, f"{job_id}:setup"):
                failed = True
                continue
        cmds = job.get("commands")
        if isinstance(cmds, list) and cmds:
            if not run_shell_commands([str(c) for c in cmds], target_dir, job_env, job_id):
                failed = True

    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run manifest-driven sweep for a target repo.")
    parser.add_argument("--target-dir", default="target", help="Checked-out target repository path")
    args = parser.parse_args(argv)
    target_dir = Path(args.target_dir).resolve()
    if not target_dir.is_dir():
        print(f"::error::Target directory not found: {target_dir}", file=sys.stderr)
        return 1
    return run_manifest_sweep(target_dir)


if __name__ == "__main__":
    raise SystemExit(main())
