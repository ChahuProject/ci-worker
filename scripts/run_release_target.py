#!/usr/bin/env python3
"""Execute a declared `[[release.target]]` from `.pengj-templates/ci-worker.toml` and collect assets."""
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


def run_shell_cmd(cmd: str, env: dict[str, str]):
    print(f"\n==> {cmd}", flush=True)
    t0 = time.monotonic()
    if os.name == "nt" and shutil.which("pwsh"):
        res = subprocess.run(["pwsh", "-NoProfile", "-Command", cmd], env=env)
    else:
        res = subprocess.run(cmd, shell=True, env=env)
    elapsed = time.monotonic() - t0
    if res.returncode != 0:
        print(f"==> [failed] exit={res.returncode} ({elapsed:.1f}s)", file=sys.stderr, flush=True)
        sys.exit(res.returncode)
    print(f"==> [ok] ({elapsed:.1f}s)", flush=True)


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

    for cmd in commands:
        run_shell_cmd(cmd, env)

    out_dir = env.get("RELEASE_OUT_DIR", "").strip()
    if not out_dir:
        out_dir = os.path.join(cwd, "..", "release-out", target_id)
    assets = [str(a).strip() for a in (target.get("assets") or []) if str(a).strip()]
    print(f"\n==> Collecting release assets into {out_dir}", flush=True)
    collected = collect_assets(cwd, assets, out_dir)
    print(f"==> Collected {len(collected)} release asset(s).", flush=True)


if __name__ == "__main__":
    main()
