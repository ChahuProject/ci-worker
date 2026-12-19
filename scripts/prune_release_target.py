#!/usr/bin/env python3
"""Prune stale workspace crate artifacts and old incremental sessions before saving release-target cache."""
from __future__ import annotations

import os
import re
import shutil
import sys
import time
import tomllib
from pathlib import Path

_DEP_ARTIFACT_RE = re.compile(r"^(lib)?([A-Za-z0-9_]+)-([0-9a-f]{16})(?:\..+)?$")
_FP_DIR_RE = re.compile(r"^([A-Za-z0-9_-]+)-([0-9a-f]{16})$")
_INC_CRATE_RE = re.compile(r"^([A-Za-z0-9_-]+)-([a-z0-9]{10,16})$")


def discover_workspace_crates(workspace_root: Path) -> set[str]:
    """Return normalized crate names (both hyphen and underscore forms) for workspace members."""
    names: set[str] = set()
    root_toml = workspace_root / "Cargo.toml"
    if not root_toml.is_file():
        return names

    try:
        data = tomllib.loads(root_toml.read_text(encoding="utf-8"))
    except Exception:
        return names

    def add_name(raw: str | None) -> None:
        if not raw:
            return
        s = str(raw).strip()
        if s:
            names.add(s)
            names.add(s.replace("-", "_"))
            names.add(s.replace("_", "-"))

    pkg = data.get("package")
    if isinstance(pkg, dict):
        add_name(pkg.get("name"))

    ws = data.get("workspace")
    if isinstance(ws, dict):
        for member in ws.get("members") or []:
            member_str = str(member).strip()
            if not member_str:
                continue
            member_toml = workspace_root / member_str / "Cargo.toml"
            if member_toml.is_file():
                try:
                    m_data = tomllib.loads(member_toml.read_text(encoding="utf-8"))
                    m_pkg = m_data.get("package")
                    if isinstance(m_pkg, dict):
                        add_name(m_pkg.get("name"))
                except Exception:
                    pass
            else:
                # Glob or directory fallback: use basename
                add_name(Path(member_str).name)

    return names


def _path_size(p: Path) -> int:
    if p.is_symlink():
        return 0
    if p.is_file():
        try:
            return p.stat().st_size
        except OSError:
            return 0
    total = 0
    for root, _, files in os.walk(p):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total


def _safe_mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def _fingerprint_kind(fp_dir: Path) -> str:
    """Classify a .fingerprint/<pkg>-<hash> dir by its inner target marker files."""
    markers: list[str] = []
    try:
        for child in fp_dir.iterdir():
            name = child.name
            if name.startswith(("lib-", "bin-", "build-script-", "example-", "test-", "bench-")):
                if not name.endswith(".json"):
                    markers.append(name)
    except OSError:
        pass
    if markers:
        markers.sort()
        return "+".join(markers)
    return "unknown"


def prune_release_target(release_dir: Path, workspace_root: Path | None = None) -> tuple[int, int]:
    """Prune stale artifacts inside target/release. Returns (removed_entries, freed_bytes)."""
    if not release_dir.is_dir():
        return 0, 0

    ws_crates = discover_workspace_crates(workspace_root) if workspace_root else set()
    removed = 0
    freed = 0

    # 1. Prune deps/: drop .pdb/.dwp debug files and deduplicate stale workspace crate hashes
    deps_dir = release_dir / "deps"
    if deps_dir.is_dir():
        ws_groups: dict[tuple[str, str], dict[str, list[Path]]] = {}
        for entry in list(deps_dir.iterdir()):
            if not entry.is_file():
                continue
            name = entry.name
            if name.endswith((".pdb", ".dwp")):
                sz = _path_size(entry)
                try:
                    entry.unlink()
                    removed += 1
                    freed += sz
                except OSError:
                    pass
                continue
            if ws_crates:
                m = _DEP_ARTIFACT_RE.match(name)
                if m:
                    prefix = m.group(1) or ""
                    crate = m.group(2)
                    h = m.group(3)
                    if crate in ws_crates:
                        ws_groups.setdefault((prefix, crate), {}).setdefault(h, []).append(entry)

        for hash_map in ws_groups.values():
            if len(hash_map) <= 1:
                continue
            # Keep only the single newest hash (by max mtime of its files)
            newest_hash = max(
                hash_map.keys(),
                key=lambda h: max((_safe_mtime(p) for p in hash_map[h]), default=0.0),
            )
            for h, paths in hash_map.items():
                if h == newest_hash:
                    continue
                for p in paths:
                    sz = _path_size(p)
                    try:
                        p.unlink()
                        removed += 1
                        freed += sz
                    except OSError:
                        pass

    # 2. Prune .fingerprint/: deduplicate stale workspace crate hashes per (crate, target_kind)
    fp_root = release_dir / ".fingerprint"
    if fp_root.is_dir() and ws_crates:
        fp_groups: dict[tuple[str, str], list[Path]] = {}
        for entry in list(fp_root.iterdir()):
            if not entry.is_dir():
                continue
            m = _FP_DIR_RE.match(entry.name)
            if not m:
                continue
            crate = m.group(1)
            if crate in ws_crates:
                kind = _fingerprint_kind(entry)
                if kind != "unknown":
                    fp_groups.setdefault((crate, kind), []).append(entry)

        for dirs in fp_groups.values():
            if len(dirs) <= 1:
                continue
            dirs.sort(key=_safe_mtime, reverse=True)
            for stale_dir in dirs[1:]:
                sz = _path_size(stale_dir)
                try:
                    shutil.rmtree(stale_dir)
                    removed += 1
                    freed += sz
                except OSError:
                    pass

    # 3. Prune incremental/: keep only newest hash dir per crate and newest session dir inside each
    inc_root = release_dir / "incremental"
    if inc_root.is_dir():
        crate_dirs: dict[str, list[Path]] = {}
        for entry in list(inc_root.iterdir()):
            if not entry.is_dir():
                continue
            m = _INC_CRATE_RE.match(entry.name)
            if m:
                crate_name = m.group(1)
                # Third-party crates rarely change between releases; drop their incremental caches
                # so the release-target archive stays lean and fast to restore/save.
                if ws_crates and crate_name not in ws_crates:
                    sz = _path_size(entry)
                    try:
                        shutil.rmtree(entry)
                        removed += 1
                        freed += sz
                    except OSError:
                        pass
                    continue
                crate_dirs.setdefault(crate_name, []).append(entry)

        kept_inc_dirs: list[Path] = []
        for dirs in crate_dirs.values():
            dirs.sort(key=_safe_mtime, reverse=True)
            kept_inc_dirs.append(dirs[0])
            for stale_dir in dirs[1:]:
                sz = _path_size(stale_dir)
                try:
                    shutil.rmtree(stale_dir)
                    removed += 1
                    freed += sz
                except OSError:
                    pass

        for cdir in kept_inc_dirs:
            sessions: list[Path] = []
            for child in list(cdir.iterdir()):
                if not child.is_dir():
                    continue
                if child.name.endswith("-working"):
                    sz = _path_size(child)
                    try:
                        shutil.rmtree(child)
                        removed += 1
                        freed += sz
                    except OSError:
                        pass
                elif child.name.startswith("s-"):
                    sessions.append(child)
            if len(sessions) > 1:
                sessions.sort(key=_safe_mtime, reverse=True)
                for old_sess in sessions[1:]:
                    sz = _path_size(old_sess)
                    try:
                        shutil.rmtree(old_sess)
                        removed += 1
                        freed += sz
                    except OSError:
                        pass

    return removed, freed


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args:
        print("Usage: prune_release_target.py <target_release_dir> [workspace_root]", file=sys.stderr)
        return 2
    release_dir = Path(args[0])
    workspace_root = Path(args[1]) if len(args) > 1 else None
    t0 = time.monotonic()
    removed, freed = prune_release_target(release_dir, workspace_root)
    elapsed = time.monotonic() - t0
    print(
        f"Pruned release target cache ({release_dir}): removed {removed} stale entry(s), "
        f"freed {freed / (1024 * 1024):.1f} MiB in {elapsed:.2f}s.",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
