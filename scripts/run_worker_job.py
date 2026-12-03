#!/usr/bin/env python3
"""Execute a declared job (or dep_guard) from `.pengj-templates/ci-worker.toml`."""
import os
import subprocess
import sys
import tomllib


def run_cmd(cmd: str, env: dict[str, str]):
    print(f"\n==> {cmd}", flush=True)
    res = subprocess.run(cmd, shell=True, env=env)
    if res.returncode != 0:
        sys.exit(res.returncode)


def main():
    manifest_path = os.path.join(os.getcwd(), ".pengj-templates", "ci-worker.toml")
    if not os.path.isfile(manifest_path):
        print(f"Missing worker manifest: {manifest_path}", file=sys.stderr)
        sys.exit(1)

    with open(manifest_path, "rb") as f:
        cfg = tomllib.load(f)

    if len(sys.argv) < 2:
        print("Usage: run_worker_job.py --dep-guard | <job_id> [partition_name]", file=sys.stderr)
        sys.exit(2)

    env = os.environ.copy()

    if sys.argv[1] == "--dep-guard":
        cmd = (cfg.get("dep_guard") or "").strip()
        if not cmd:
            print("No dep_guard command configured; skipping.")
            return
        run_cmd(cmd, env)
        return

    job_id = sys.argv[1]
    partition = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2].strip() else ""

    job = None
    for j in cfg.get("job") or []:
        if str(j.get("id", "")).strip() == job_id:
            job = j
            break

    if job is None:
        print(f"Job '{job_id}' not found in {manifest_path}", file=sys.stderr)
        sys.exit(1)

    for k, v in (job.get("env") or {}).items():
        env[str(k)] = str(v)

    for cmd in job.get("setup_commands") or []:
        if str(cmd).strip():
            run_cmd(str(cmd), env)

    if partition:
        with_doc = " --with-doc" if bool(job.get("with_doc", False)) else ""
        run_cmd(
            f"pengj-templates-cli test-part run --dir . --partition {partition} --profile ci{with_doc}",
            env,
        )
        return

    for cmd in job.get("commands") or []:
        if str(cmd).strip():
            run_cmd(str(cmd), env)


if __name__ == "__main__":
    main()
