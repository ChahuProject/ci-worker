#!/usr/bin/env python3
"""Execute a declared job (or dep_guard) from `.pengj-templates/ci-worker.toml`."""
import os
import subprocess
import sys
import tomllib


def load_github_env_updates(env: dict[str, str], env_offset: int, path_offset: int) -> tuple[int, int]:
    """Read newly appended lines from GITHUB_ENV and GITHUB_PATH into env."""
    gh_env = env.get("GITHUB_ENV", "")
    if gh_env and os.path.isfile(gh_env):
        with open(gh_env, "r", encoding="utf-8", errors="replace") as f:
            f.seek(env_offset)
            chunk = f.read()
            env_offset = f.tell()
        lines = chunk.splitlines()
        i = 0
        while i < len(lines):
            line = lines[i]
            if "<<" in line and "=" not in line.split("<<", 1)[0]:
                key, delim = line.split("<<", 1)
                val_lines = []
                i += 1
                while i < len(lines) and lines[i] != delim:
                    val_lines.append(lines[i])
                    i += 1
                env[key.strip()] = "\n".join(val_lines)
            elif "=" in line:
                key, val = line.split("=", 1)
                if key.strip():
                    env[key.strip()] = val
            i += 1

    gh_path = env.get("GITHUB_PATH", "")
    if gh_path and os.path.isfile(gh_path):
        with open(gh_path, "r", encoding="utf-8", errors="replace") as f:
            f.seek(path_offset)
            chunk = f.read()
            path_offset = f.tell()
        new_paths = [p.strip() for p in chunk.splitlines() if p.strip()]
        if new_paths:
            sep = os.pathsep
            cur = env.get("PATH", "")
            env["PATH"] = sep.join(new_paths + ([cur] if cur else []))

    return env_offset, path_offset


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

    gh_env = env.get("GITHUB_ENV", "")
    gh_path = env.get("GITHUB_PATH", "")
    env_offset = os.path.getsize(gh_env) if gh_env and os.path.isfile(gh_env) else 0
    path_offset = os.path.getsize(gh_path) if gh_path and os.path.isfile(gh_path) else 0

    for cmd in job.get("setup_commands") or []:
        if str(cmd).strip():
            run_cmd(str(cmd), env)
            env_offset, path_offset = load_github_env_updates(env, env_offset, path_offset)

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
