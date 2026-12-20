#!/usr/bin/env python3
"""Execute a declared `[[release.target]]` from `.pengj-templates/ci-worker.toml` and collect assets."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import glob
import os
import re
import shutil
import subprocess
import time
import sys
import tomllib

from resolve_release import resolve_build_preset_env
from run_worker_job import load_github_env_updates


def stamp_cargo_toml_version(cargo_toml_path: str, new_version: str) -> tuple[str | None, bool]:
    """Update `[package].version` in root Cargo.toml in place. Returns (old_version, changed)."""
    if not os.path.isfile(cargo_toml_path):
        return None, False

    with open(cargo_toml_path, "r", encoding="utf-8") as f:
        lines = f.readlines()

    in_package = False
    old_version = None
    changed = False
    ver_re = re.compile(r'^(\s*version\s*=\s*")([^"]+)(".*)$')
    sec_re = re.compile(r"^\s*\[([^\]]+)\]\s*$")

    for idx, line in enumerate(lines):
        m_sec = sec_re.match(line)
        if m_sec:
            in_package = m_sec.group(1).strip() == "package"
            continue
        if in_package:
            m_ver = ver_re.match(line)
            if m_ver:
                old_version = m_ver.group(2)
                if old_version != new_version:
                    lines[idx] = f"{m_ver.group(1)}{new_version}{m_ver.group(3)}\n"
                    changed = True
                break

    if changed:
        with open(cargo_toml_path, "w", encoding="utf-8", newline="") as f:
            f.writelines(lines)
    return old_version, changed


def collect_assets(base_dir: str, patterns: list[str], out_dir: str) -> list[str]:
    """Resolve asset glob patterns relative to base_dir and copy matched files into out_dir."""
    os.makedirs(out_dir, exist_ok=True)
    collected: list[str] = []
    seen_names: set[str] = set()

    for raw_pat in patterns:
        pat = str(raw_pat).strip()
        if not pat:
            continue
        full_pat = pat if os.path.isabs(pat) else os.path.join(base_dir, pat)
        matches = sorted(p for p in glob.glob(full_pat, recursive=True) if os.path.isfile(p))
        if not matches:
            raise FileNotFoundError(f"Release asset pattern matched 0 files: '{pat}' (searched: {full_pat})")
        for src in matches:
            name = os.path.basename(src)
            if name in seen_names:
                raise ValueError(f"Duplicate release asset filename '{name}' from pattern '{pat}'")
            seen_names.add(name)
            dst = os.path.join(out_dir, name)
            shutil.copy2(src, dst)
            size_mb = os.path.getsize(dst) / (1024 * 1024)
            print(f"  [asset] {name} ({size_mb:.2f} MiB)", flush=True)
            collected.append(dst)

    if not collected:
        raise ValueError("No release assets collected; check [[release.target]].assets configuration.")
    return collected


def _safe_print(text: str, *, file=None) -> None:
    stream = file if file is not None else sys.stdout
    try:
        print(text, file=stream, flush=True)
    except UnicodeEncodeError:
        enc = getattr(stream, "encoding", None) or "utf-8"
        safe_text = text.encode(enc, errors="replace").decode(enc, errors="replace")
        print(safe_text, file=stream, flush=True)


def _exec_shell(cmd: str, env: dict[str, str], *, capture_output: bool = False) -> subprocess.CompletedProcess:
    child_env = env.copy()
    child_env.setdefault("PYTHONIOENCODING", "utf-8")
    child_env.setdefault("PYTHONUTF8", "1")
    kwargs: dict = {"env": child_env}
    if capture_output:
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.STDOUT
        kwargs["text"] = True
        kwargs["encoding"] = "utf-8"
        kwargs["errors"] = "replace"
    if os.name == "nt" and shutil.which("pwsh"):
        return subprocess.run(["pwsh", "-NoProfile", "-Command", cmd], **kwargs)
    return subprocess.run(cmd, shell=True, **kwargs)


_CARGO_LOCKED_RE = re.compile(r"(?:^|[;&|]\s*)cargo\b.*\s--locked(?:\s|$)")
_CARGO_LOCK_DRIFT_RE = re.compile(
    r"(?:cannot update the lock file\b.*--locked|lock file\b.*needs to be updated\b.*--locked|needs to be updated but --locked was passed)",
    re.IGNORECASE,
)


def is_cargo_locked_cmd(cmd: str) -> bool:
    return bool(_CARGO_LOCKED_RE.search(cmd or ""))


def is_cargo_lock_drift_output(output: str) -> bool:
    return bool(_CARGO_LOCK_DRIFT_RE.search(output or ""))


def _exec_shell_streaming_with_tail(cmd: str, env: dict[str, str], *, tail_chars: int = 32768) -> tuple[int, str]:
    child_env = env.copy()
    child_env.setdefault("PYTHONIOENCODING", "utf-8")
    child_env.setdefault("PYTHONUTF8", "1")
    popen_kwargs: dict = {
        "env": child_env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt" and shutil.which("pwsh"):
        proc = subprocess.Popen(["pwsh", "-NoProfile", "-Command", cmd], **popen_kwargs)
    else:
        proc = subprocess.Popen(cmd, shell=True, **popen_kwargs)
    tail = ""
    assert proc.stdout is not None
    for line in proc.stdout:
        _safe_print(line.rstrip("\r\n"))
        tail = (tail + line)[-tail_chars:]
    rc = proc.wait()
    return rc, tail


def repair_cargo_lockfile(env: dict[str, str]) -> bool:
    """Attempt to bring Cargo.lock in sync with Cargo.toml/submodules before retrying a --locked build."""
    repair_cmds = [
        "cargo update --workspace --offline",
        "cargo generate-lockfile --offline",
        "cargo generate-lockfile",
    ]
    for rcmd in repair_cmds:
        print(f"==> [lock-repair] {rcmd}", flush=True)
        res = _exec_shell(rcmd, env, capture_output=True)
        if res.stdout:
            _safe_print(res.stdout.rstrip())
        if res.returncode == 0:
            print("==> [lock-repair] Cargo.lock refreshed successfully.", flush=True)
            return True
        print(f"==> [lock-repair] command exited {res.returncode}, trying next fallback...", flush=True)
    return False


def run_shell_cmd(cmd: str, env: dict[str, str]):
    auto_repair = (
        env.get("RELEASE_AUTO_REPAIR_LOCKFILE", "true").strip().lower() not in ("false", "0", "no")
        and is_cargo_locked_cmd(cmd)
    )
    print(f"\n==> {cmd}", flush=True)
    t0 = time.monotonic()
    if auto_repair:
        rc, tail = _exec_shell_streaming_with_tail(cmd, env)
        elapsed = time.monotonic() - t0
        if rc != 0 and is_cargo_lock_drift_output(tail):
            print(
                "::warning::Cargo.lock is out of sync with Cargo.toml/submodules; "
                "auto-repairing Cargo.lock and retrying release build "
                "(scheduled-full-sweep still enforces --locked).",
                flush=True,
            )
            if repair_cargo_lockfile(env):
                print(f"\n==> [retry] {cmd}", flush=True)
                t_retry = time.monotonic()
                res_retry = _exec_shell(cmd, env)
                retry_elapsed = time.monotonic() - t_retry
                if res_retry.returncode != 0:
                    print(f"==> [failed] exit={res_retry.returncode} ({retry_elapsed:.1f}s)", file=sys.stderr, flush=True)
                    sys.exit(res_retry.returncode)
                print(f"==> [ok] ({retry_elapsed:.1f}s after lock-repair)", flush=True)
                return
        if rc != 0:
            print(f"==> [failed] exit={rc} ({elapsed:.1f}s)", file=sys.stderr, flush=True)
            sys.exit(rc)
        print(f"==> [ok] ({elapsed:.1f}s)", flush=True)
        return

    res = _exec_shell(cmd, env)
    elapsed = time.monotonic() - t0
    if res.returncode != 0:
        print(f"==> [failed] exit={res.returncode} ({elapsed:.1f}s)", file=sys.stderr, flush=True)
        sys.exit(res.returncode)
    print(f"==> [ok] ({elapsed:.1f}s)", flush=True)


def run_parallel_shell_cmds(commands: list[str], env: dict[str, str]) -> None:
    """Execute independent post-build packaging/verification commands concurrently."""
    clean_cmds = [str(c).strip() for c in commands if str(c).strip()]
    if not clean_cmds:
        return
    if len(clean_cmds) == 1:
        run_shell_cmd(clean_cmds[0], env)
        return

    print(f"\n==> Running {len(clean_cmds)} parallel commands concurrently...", flush=True)
    t_all = time.monotonic()

    def _run_one(idx: int, cmd: str) -> tuple[int, str, int, float, str]:
        t0 = time.monotonic()
        res = _exec_shell(cmd, env, capture_output=True)
        return idx, cmd, res.returncode, time.monotonic() - t0, res.stdout or ""

    results: list[tuple[int, str, int, float, str]] = []
    with ThreadPoolExecutor(max_workers=min(len(clean_cmds), 4)) as pool:
        futures = [pool.submit(_run_one, idx, cmd) for idx, cmd in enumerate(clean_cmds)]
        for fut in as_completed(futures):
            results.append(fut.result())

    results.sort(key=lambda item: item[0])
    first_rc = 0
    for _, cmd, rc, elapsed, out in results:
        print(f"\n==> [parallel] {cmd}", flush=True)
        if out:
            _safe_print(out.rstrip())
        if rc != 0:
            print(f"==> [parallel failed] exit={rc} ({elapsed:.1f}s)", file=sys.stderr, flush=True)
            if first_rc == 0:
                first_rc = rc
        else:
            print(f"==> [parallel ok] ({elapsed:.1f}s)", flush=True)

    print(f"==> Parallel batch finished in {time.monotonic() - t_all:.1f}s", flush=True)
    if first_rc != 0:
        sys.exit(first_rc)


def _start_delta_prefetch(target_id: str, cwd: str, env: dict[str, str]) -> subprocess.Popen | None:
    """Optionally spawn delta_release.py --prefetch in background while cargo build runs."""
    if env.get("DELTA_PREFETCH_ENABLED", "").strip().lower() != "true":
        return None
    prefetch_dir = env.get("DELTA_PREFETCH_DIR", "").strip()
    if not prefetch_dir:
        return None
    delta_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "delta_release.py")
    if not os.path.isfile(delta_script):
        return None
    try:
        print(f"==> Starting background delta baseline prefetch into {prefetch_dir}", flush=True)
        return subprocess.Popen(
            [sys.executable, delta_script, "--prefetch", target_id, "--prefetch-dir", prefetch_dir],
            cwd=cwd,
            env=env,
        )
    except Exception as exc:
        print(f"Warn: failed to start background delta prefetch ({exc}); continuing.", file=sys.stderr)
        return None


def _finish_delta_prefetch(proc: subprocess.Popen | None, *, timeout: float = 15.0) -> None:
    if proc is None:
        return
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        print(
            f"Warn: background delta prefetch still running after {timeout:.0f}s; terminating cleanly.",
            file=sys.stderr,
        )
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
    except Exception:
        pass


def main():
    if len(sys.argv) < 2:
        print("Usage: run_release_target.py <target_id>", file=sys.stderr)
        sys.exit(2)

    target_id = sys.argv[1].strip()
    cwd = os.getcwd()
    manifest_path = os.path.join(cwd, ".pengj-templates", "ci-worker.toml")
    if not os.path.isfile(manifest_path):
        print(f"Missing worker manifest: {manifest_path}", file=sys.stderr)
        sys.exit(1)

    with open(manifest_path, "rb") as f:
        cfg = tomllib.load(f)

    release_cfg = cfg.get("release") or {}
    target = None
    for t in release_cfg.get("target") or []:
        if str(t.get("id") or "").strip() == target_id:
            target = t
            break

    if target is None:
        print(f"Release target '{target_id}' not found in {manifest_path}", file=sys.stderr)
        sys.exit(1)

    env = os.environ.copy()
    env.setdefault("CARGO_TERM_QUIET", "true")
    env.setdefault("CARGO_TERM_PROGRESS_WHEN", "never")
    preset_name, preset_env = resolve_build_preset_env(
        release_cfg.get("build_preset"),
        target.get("build_preset"),
    )
    if preset_name:
        print(f"==> Applying release build_preset='{preset_name}'", flush=True)
    for k, v in preset_env.items():
        env[str(k)] = str(v)
    explicit_env_keys: set[str] = set()
    for k, v in (release_cfg.get("env") or {}).items():
        ks = str(k)
        env[ks] = str(v)
        explicit_env_keys.add(ks)
    for k, v in (target.get("env") or {}).items():
        ks = str(k)
        env[ks] = str(v)
        explicit_env_keys.add(ks)
    if (
        "CARGO_INCREMENTAL" not in explicit_env_keys
        and env.get("CARGO_PROFILE_RELEASE_INCREMENTAL", "").strip().lower() in ("true", "1")
    ):
        env["CARGO_INCREMENTAL"] = "1"
        print("==> Enabled CARGO_INCREMENTAL=1 (CARGO_PROFILE_RELEASE_INCREMENTAL=true)", flush=True)
    if env.get("RELEASE_AUTO_CHECKSUM_FRESHNESS", "").strip().lower() == "true":
        injected: list[str] = []
        if "CARGO_UNSTABLE_CHECKSUM_FRESHNESS" not in env:
            env["CARGO_UNSTABLE_CHECKSUM_FRESHNESS"] = "true"
            injected.append("CARGO_UNSTABLE_CHECKSUM_FRESHNESS=true")
        if "CARGO_BUILD_FINGERPRINT" not in env:
            env["CARGO_BUILD_FINGERPRINT"] = "content"
            injected.append("CARGO_BUILD_FINGERPRINT=content")
        if injected:
            print(f"==> Auto-enabled {' '.join(injected)} (nightly workspace cache)", flush=True)

    version = env.get("RELEASE_VERSION", "").strip()
    stamp = env.get("STAMP_CARGO_VERSION", "true").strip().lower() == "true"
    if stamp and version:
        cargo_toml = os.path.join(cwd, "Cargo.toml")
        old_ver, changed = stamp_cargo_toml_version(cargo_toml, version)
        if changed:
            print(f"==> Stamped Cargo.toml [package].version: {old_ver} -> {version}", flush=True)
        elif old_ver:
            print(f"==> Cargo.toml [package].version already matches {version}", flush=True)

    gh_env = env.get("GITHUB_ENV", "")
    gh_path = env.get("GITHUB_PATH", "")
    env_offset = os.path.getsize(gh_env) if gh_env and os.path.isfile(gh_env) else 0
    path_offset = os.path.getsize(gh_path) if gh_path and os.path.isfile(gh_path) else 0

    for cmd in target.get("setup_commands") or []:
        if str(cmd).strip():
            run_shell_cmd(str(cmd), env)
            env_offset, path_offset = load_github_env_updates(env, env_offset, path_offset)

    commands = [str(c).strip() for c in (target.get("commands") or []) if str(c).strip()]
    if not commands:
        print(f"Release target '{target_id}' has no commands configured.", file=sys.stderr)
        sys.exit(1)

    prefetch_proc = _start_delta_prefetch(target_id, cwd, env)
    try:
        for cmd in commands:
            run_shell_cmd(cmd, env)

        parallel_commands = [
            str(c).strip() for c in (target.get("parallel_commands") or []) if str(c).strip()
        ]
        if parallel_commands:
            run_parallel_shell_cmds(parallel_commands, env)

        out_dir = env.get("RELEASE_OUT_DIR", "").strip()
        if not out_dir:
            out_dir = os.path.join(cwd, "..", "release-out", target_id)
        assets = [str(a).strip() for a in (target.get("assets") or []) if str(a).strip()]
        print(f"\n==> Collecting release assets into {out_dir}", flush=True)
        collected = collect_assets(cwd, assets, out_dir)
        print(f"==> Collected {len(collected)} release asset(s).", flush=True)
    finally:
        _finish_delta_prefetch(prefetch_proc)


if __name__ == "__main__":
    main()
