#!/usr/bin/env python3
"""Prune stale workspace/submodule crate artifacts, dead binaries, and old incremental sessions before saving release-target cache."""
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

# Extensions that belong to reusable library/metadata/dependency artifacts in target/release/deps/.
_KEEP_DEP_SUFFIXES = (".rlib", ".rmeta", ".so", ".dll", ".dylib", ".a", ".d")


def _add_crate_variants(names: set[str], raw: str | None) -> None:
    if not raw:
        return
    s = str(raw).strip()
    if s:
        names.add(s)
        names.add(s.replace("-", "_"))
        names.add(s.replace("_", "-"))


def _read_cargo_pkg_and_bins(toml_path: Path) -> tuple[str | None, list[str]]:
    """Extract package name and explicit [[bin]] names from a Cargo.toml."""
    if not toml_path.is_file():
        return None, []
    try:
        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except Exception:
        return None, []
    pkg_name = None
    pkg = data.get("package")
    if isinstance(pkg, dict) and pkg.get("name"):
        pkg_name = str(pkg.get("name")).strip() or None
    bins: list[str] = []
    for b in data.get("bin") or []:
        if isinstance(b, dict) and b.get("name"):
            bn = str(b.get("name")).strip()
            if bn:
                bins.append(bn)
    if (toml_path.parent / "src" / "main.rs").is_file() and pkg_name:
        bins.append(pkg_name)
    return pkg_name, bins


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

    pkg = data.get("package")
    if isinstance(pkg, dict):
        _add_crate_variants(names, pkg.get("name"))

    ws = data.get("workspace")
    if isinstance(ws, dict):
        for member in ws.get("members") or []:
            member_str = str(member).strip()
            if not member_str:
                continue
            member_toml = workspace_root / member_str / "Cargo.toml"
            if member_toml.is_file():
                m_name, _ = _read_cargo_pkg_and_bins(member_toml)
                _add_crate_variants(names, m_name)
            else:
                _add_crate_variants(names, Path(member_str).name)

    return names


def discover_local_and_bin_crates(workspace_root: Path) -> tuple[set[str], set[str], set[str]]:
    """Discover (workspace_crates, all_local_crates_including_submodules, workspace_bin_names)."""
    ws_crates = discover_workspace_crates(workspace_root)
    local_crates = set(ws_crates)
    bin_names: set[str] = set()

    root_toml = workspace_root / "Cargo.toml"
    if not root_toml.is_file():
        return ws_crates, local_crates, bin_names

    try:
        data = tomllib.loads(root_toml.read_text(encoding="utf-8"))
    except Exception:
        return ws_crates, local_crates, bin_names

    # Collect bin names from root and workspace members
    _, root_bins = _read_cargo_pkg_and_bins(root_toml)
    for bn in root_bins:
        _add_crate_variants(bin_names, bn)

    ws = data.get("workspace")
    if isinstance(ws, dict):
        for member in ws.get("members") or []:
            member_str = str(member).strip()
            if not member_str:
                continue
            member_toml = workspace_root / member_str / "Cargo.toml"
            _, m_bins = _read_cargo_pkg_and_bins(member_toml)
            for bn in m_bins:
                _add_crate_variants(bin_names, bn)

    # Collect local path-dep crates declared in [patch.*] sections (e.g. submodules/unbound-ui)
    patch = data.get("patch")
    if isinstance(patch, dict):
        for source_tbl in patch.values():
            if not isinstance(source_tbl, dict):
                continue
            for dep_key, dep_val in source_tbl.items():
                if isinstance(dep_val, dict) and dep_val.get("path"):
                    _add_crate_variants(local_crates, dep_key)
                    p_toml = workspace_root / str(dep_val["path"]) / "Cargo.toml"
                    p_name, _ = _read_cargo_pkg_and_bins(p_toml)
                    _add_crate_variants(local_crates, p_name)

    # Also scan submodules/* for Cargo.toml and submodules/*/crates/*/Cargo.toml
    submodules_dir = workspace_root / "submodules"
    if submodules_dir.is_dir():
        for sub in submodules_dir.iterdir():
            if not sub.is_dir():
                continue
            sub_toml = sub / "Cargo.toml"
            if sub_toml.is_file():
                s_name, _ = _read_cargo_pkg_and_bins(sub_toml)
                _add_crate_variants(local_crates, s_name)
                try:
                    sub_data = tomllib.loads(sub_toml.read_text(encoding="utf-8"))
                    sub_ws = sub_data.get("workspace")
                    if isinstance(sub_ws, dict):
                        for sm in sub_ws.get("members") or []:
                            sm_toml = sub / str(sm).strip() / "Cargo.toml"
                            sm_name, _ = _read_cargo_pkg_and_bins(sm_toml)
                            _add_crate_variants(local_crates, sm_name)
                except Exception:
                    pass
            crates_dir = sub / "crates"
            if crates_dir.is_dir():
                for cdir in crates_dir.iterdir():
                    if cdir.is_dir():
                        c_name, _ = _read_cargo_pkg_and_bins(cdir / "Cargo.toml")
                        _add_crate_variants(local_crates, c_name)

    return ws_crates, local_crates, bin_names


def _is_dead_workspace_binary_artifact(name: str, prefix: str, crate: str, bin_names: set[str]) -> bool:
    """Return True if a file in target/release/deps/ is a final workspace binary executable (not a lib/rlib)."""
    if prefix or not bin_names or crate not in bin_names:
        return False
    lower = name.lower()
    if lower.endswith(_KEEP_DEP_SUFFIXES):
        return False
    # Matches `<bin>-<16hex>` (Linux/macOS ELF/Mach-O) or `<bin>-<16hex>.exe` (Windows PE)
    # as well as MSVC companion `.exp` / `.lib` for `.exe` binaries.
    return bool(re.match(r"^[A-Za-z0-9_]+-[0-9a-f]{16}(?:\.(?:exe|exp))?$", lower))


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

    if workspace_root:
        ws_crates, local_crates, bin_names = discover_local_and_bin_crates(workspace_root)
    else:
        ws_crates, local_crates, bin_names = set(), set(), set()

    removed = 0
    freed = 0

    # 1. Prune deps/: drop .pdb/.dwp/.exp debug/export files, drop dead final workspace binaries
    #    (which re-link every release), and deduplicate stale workspace + submodule crate hashes.
    deps_dir = release_dir / "deps"
    if deps_dir.is_dir():
        local_groups: dict[tuple[str, str], dict[str, list[Path]]] = {}
        for entry in list(deps_dir.iterdir()):
            if not entry.is_file():
                continue
            name = entry.name
            if name.endswith((".pdb", ".dwp", ".exp")):
                sz = _path_size(entry)
                try:
                    entry.unlink()
                    removed += 1
                    freed += sz
                except OSError:
                    pass
                continue
            m = _DEP_ARTIFACT_RE.match(name)
            if m:
                prefix = m.group(1) or ""
                crate = m.group(2)
                h = m.group(3)
                if _is_dead_workspace_binary_artifact(name, prefix, crate, bin_names):
                    sz = _path_size(entry)
                    try:
                        entry.unlink()
                        removed += 1
                        freed += sz
                    except OSError:
                        pass
                    continue
                if local_crates and crate in local_crates:
                    local_groups.setdefault((prefix, crate), {}).setdefault(h, []).append(entry)

        for hash_map in local_groups.values():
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

    # 2. Prune .fingerprint/: deduplicate stale workspace + submodule crate hashes per (crate, target_kind)
    fp_root = release_dir / ".fingerprint"
    if fp_root.is_dir() and local_crates:
        fp_groups: dict[tuple[str, str], list[Path]] = {}
        for entry in list(fp_root.iterdir()):
            if not entry.is_dir():
                continue
            m = _FP_DIR_RE.match(entry.name)
            if not m:
                continue
            crate = m.group(1)
            if crate in local_crates:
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

    # 3. Prune incremental/: keep only newest hash dir per workspace crate and newest session dir inside each
    inc_root = release_dir / "incremental"
    if inc_root.is_dir():
        crate_dirs: dict[str, list[Path]] = {}
        for entry in list(inc_root.iterdir()):
            if not entry.is_dir():
                continue
            m = _INC_CRATE_RE.match(entry.name)
            if m:
                crate_name = m.group(1)
                # Keep incremental caches for both workspace and local submodule crates (e.g. unbound-ui/unbound-3d)
                # so submodule bumps do not trigger a full cold recompile; drop only third-party crate incremental caches.
                keep_inc_crates = local_crates or ws_crates
                if keep_inc_crates and crate_name not in keep_inc_crates:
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

    # 4. Prune orphaned build/<crate>-<hash> dirs that have no matching .fingerprint/<crate>-<hash> entry.
    build_root = release_dir / "build"
    if build_root.is_dir() and fp_root.is_dir():
        active_fp_names: set[str] = set()
        try:
            for entry in fp_root.iterdir():
                if entry.is_dir() and _FP_DIR_RE.match(entry.name):
                    active_fp_names.add(entry.name)
        except OSError:
            pass
        if active_fp_names:
            for entry in list(build_root.iterdir()):
                if not entry.is_dir():
                    continue
                if _FP_DIR_RE.match(entry.name) and entry.name not in active_fp_names:
                    sz = _path_size(entry)
                    try:
                        shutil.rmtree(entry)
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
