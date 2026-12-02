#!/usr/bin/env python3
"""Dynamically extract and execute build/test steps from target repo's .github/workflows/core.yml.
Keeps target repo's core.yml as the single source of truth without duplicating crate lists.
"""
import os
import re
import subprocess
import sys


EXECUTABLE_PREFIXES = ("cargo ", "python3 ", "python ", "pengj-templates-cli ")
POSIX_APT_PREFIXES = ("sudo apt-get ", "apt-get ")

# Core.yml steps often inline environment variables before the real command, e.g.
# "UNBOUND_TEST_GPU=cpu UNBOUND_L3_REQUIRED=1 cargo nextest run ...".
# Such commands are still executable; strip the assignments only for prefix detection.
_INLINE_ENV_PREFIX = re.compile(
    r"^(?:env\s+)?(?:[A-Za-z_][A-Za-z0-9_]*=(?:\"[^\"]*\"|'[^']*'|\S+)\s+)+"
)


def _strip_inline_env_prefix(cmd: str) -> str:
    """Return the command without leading env assignments, for prefix matching only."""
    return _INLINE_ENV_PREFIX.sub("", cmd, count=1)


def _parse_with_pyyaml(yml_text: str, job_id: str):
    import yaml  # type: ignore

    data = yaml.safe_load(yml_text) or {}
    workflow_env = {str(k): str(v) for k, v in (data.get("env") or {}).items()}
    jobs = data.get("jobs") or {}
    job = jobs.get(job_id)
    if not isinstance(job, dict):
        return workflow_env, {} , []

    job_env = {str(k): str(v) for k, v in (job.get("env") or {}).items()}
    job_defaults = ((job.get("defaults") or {}).get("run") or {})
    default_workdir = job_defaults.get("working-directory")
    steps = []
    for st in job.get("steps") or []:
        if not isinstance(st, dict):
            continue
        name = str(st.get("name") or st.get("uses") or "(unnamed step)").strip()
        run_cmd = st.get("run")
        step_env = {str(k): str(v) for k, v in (st.get("env") or {}).items()}
        workdir = st.get("working-directory") or default_workdir
        steps.append(
            {
                "name": name,
                "run": str(run_cmd).strip() if run_cmd is not None else "",
                "env": step_env,
                "working_directory": str(workdir) if workdir else None,
            }
        )
    return workflow_env, job_env, steps


def _parse_with_regex(yml_text: str, job_id: str):
    lines = yml_text.splitlines()
    in_job = False
    job_indent = None
    in_steps = False
    steps = []
    cur = None
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        indent = len(line) - len(line.lstrip(" "))
        if not in_job:
            if re.match(rf"^\s{{2}}{re.escape(job_id)}:\s*$", line):
                in_job = True
                job_indent = indent
        else:
            if stripped and not stripped.startswith("#") and indent <= job_indent:
                break
            if re.match(r"^\s+steps:\s*$", line):
                in_steps = True
                i += 1
                continue
            if in_steps:
                m_name = re.match(r"^(\s+)-\s+name:\s*(.+)$", line)
                m_uses = re.match(r"^(\s+)-\s+uses:\s*(.+)$", line)
                if m_name:
                    cur = {"name": m_name.group(2).strip(), "run": "", "env": {}, "working_directory": None}
                    steps.append(cur)
                elif m_uses:
                    cur = None
                elif cur is not None:
                    m_run = re.match(r"^(\s+)run:\s*(.*)$", line)
                    if m_run:
                        run_indent = len(m_run.group(1))
                        val = m_run.group(2).strip()
                        if val in (">-", ">", "|", "|-"):
                            block = []
                            i += 1
                            while i < len(lines):
                                bl = lines[i]
                                if bl.strip() == "":
                                    block.append("")
                                    i += 1
                                    continue
                                bindent = len(bl) - len(bl.lstrip(" "))
                                if bindent <= run_indent:
                                    break
                                block.append(bl.strip() if val.startswith(">") else bl[run_indent + 2 :])
                                i += 1
                            cur["run"] = (" ".join(block) if val.startswith(">") else "\n".join(block)).strip()
                            continue
                        else:
                            cur["run"] = val
        i += 1
    return {}, {}, steps


def parse_job(yml_text: str, job_id: str):
    try:
        return _parse_with_pyyaml(yml_text, job_id)
    except ImportError:
        return _parse_with_regex(yml_text, job_id)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    if len(sys.argv) < 2:
        print("Usage: run_core_job.py <job_id>", file=sys.stderr)
        sys.exit(2)

    job_id = sys.argv[1]
    yml_path = os.path.join(os.getcwd(), ".github", "workflows", "core.yml")
    with open(yml_path, "r", encoding="utf-8") as f:
        text = f.read()

    m_tc = re.search(r"CI_RUST_TOOLCHAIN:\s*(\S+)", text)
    if m_tc and "CI_RUST_TOOLCHAIN" not in os.environ:
        os.environ["CI_RUST_TOOLCHAIN"] = m_tc.group(1)

    workflow_env, job_env, steps = parse_job(text, job_id)
    ran = 0
    for s in steps:
        cmd = s.get("run", "").strip()
        if not cmd:
            print(f"[skip] {s['name']} (non-run step)", flush=True)
            continue
        executable_cmd = _strip_inline_env_prefix(cmd)
        is_posix_apt = os.name == "posix" and any(
            executable_cmd.startswith(p) for p in POSIX_APT_PREFIXES
        )
        if is_posix_apt or any(executable_cmd.startswith(p) for p in EXECUTABLE_PREFIXES):
            if os.name == "nt" and executable_cmd.startswith("python3 "):
                # Keep any inline env assignments intact when swapping python3 on Windows.
                idx = cmd.index("python3 ")
                cmd = f'{cmd[:idx]}"{sys.executable}" ' + cmd[idx + len("python3 ") :]
            merged_env = os.environ.copy()
            merged_env.update(workflow_env)
            merged_env.update(job_env)
            merged_env.update(s.get("env") or {})
            cwd = s.get("working_directory") or None
            print(f"\n::group::{s['name']}", flush=True)
            if cwd:
                print(f"[cwd={cwd}]", flush=True)
            print(f"$ {cmd}", flush=True)
            res = subprocess.run(cmd, shell=True, env=merged_env, cwd=cwd)
            print("::endgroup::", flush=True)
            ran += 1
            if res.returncode != 0:
                sys.exit(res.returncode)
        else:
            first_line = cmd.splitlines()[0]
            print(f"[skip] {s['name']} (unmatched prefix: {first_line[:60]})", flush=True)

    if ran == 0:
        print(f"No executable steps found for job '{job_id}' in core.yml", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
