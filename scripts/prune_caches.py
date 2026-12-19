#!/usr/bin/env python3
"""Prune stale GitHub Actions caches with 7-day TTL eviction, per-prefix cap, and soft byte cap."""
from datetime import datetime, timedelta, timezone
import json
import os
import re
import urllib.error
import urllib.request

DEFAULT_TTL_DAYS = 7
DEFAULT_KEEP_PER_PREFIX = 3
DEFAULT_MAX_BYTES = 8 * 1024 * 1024 * 1024  # 8 GiB soft cap

_SCCACHE_KEY_RE = re.compile(r"^sccache(?:[-_/]|$)", re.IGNORECASE)


def is_sccache_key(key: str) -> bool:
    """Return True if a GitHub Actions cache key belongs to sccache."""
    return bool(_SCCACHE_KEY_RE.match((key or "").strip()))


def prefix_of(key: str) -> str:
    """Group Swatinem/rust-cache, release-target/cargo, and sccache keys into logical cache prefixes."""
    raw = (key or "").strip()
    m = re.match(r"^(v0-rust-.+?-(?:Linux|Windows_NT|macOS)-[a-zA-Z0-9_]+)", raw)
    if m:
        return m.group(1)
    m_rel_target = re.match(r"^(release-target-(?:Linux|Windows|macOS)-.+?)-[0-9a-f]{64}(?:-|$)", raw)
    if m_rel_target:
        return m_rel_target.group(1)
    m_rel_cargo = re.match(r"^(release-cargo-(?:Linux|Windows|macOS)-[0-9a-f]{8})-[0-9a-f]{64}$", raw)
    if m_rel_cargo:
        return m_rel_cargo.group(1)
    if is_sccache_key(raw):
        return "sccache"
    return raw


def parse_utc_timestamp(ts: str | None) -> datetime | None:
    if not ts or not str(ts).strip():
        return None
    raw = str(ts).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def select_caches_to_delete(
    caches: list[dict],
    *,
    now: datetime | None = None,
    ttl_days: int = DEFAULT_TTL_DAYS,
    keep_per_prefix: int = DEFAULT_KEEP_PER_PREFIX,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> list[dict]:
    """Select stale caches to delete:
    1. Force-evict any cache whose last_accessed_at (fallback created_at) is older than ttl_days
       (even if it is the sole entry for a renamed/abandoned prefix).
    2. For non-sccache prefixes, keep at most keep_per_prefix newest entries per prefix among
       remaining active caches. Active sccache entries are kept intact unless total bytes exceed
       max_bytes, since sccache stores many fine-grained object entries.
    3. If remaining kept bytes still exceed max_bytes, trim oldest trimmable entries (LRU)
       across both non-newest rust-cache entries and all sccache entries until <= max_bytes.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    cutoff = now - timedelta(days=ttl_days)
    to_delete: list[dict] = []
    active: list[dict] = []

    for c in caches:
        ts = parse_utc_timestamp(c.get("last_accessed_at") or c.get("created_at"))
        if ts is not None and ts <= cutoff:
            to_delete.append(c)
        else:
            active.append(c)

    groups: dict[str, list[dict]] = {}
    sccache_entries: list[dict] = []
    for c in active:
        key = c.get("key", "")
        if is_sccache_key(key):
            sccache_entries.append(c)
        else:
            groups.setdefault(prefix_of(key), []).append(c)

    kept: list[dict] = list(sccache_entries)
    for items in groups.values():
        items.sort(key=lambda x: x.get("last_accessed_at") or x.get("created_at") or "", reverse=True)
        kept.extend(items[:keep_per_prefix])
        to_delete.extend(items[keep_per_prefix:])

    kept_bytes = sum(c.get("size_in_bytes", 0) for c in kept)
    if kept_bytes > max_bytes:
        trimmable: list[dict] = list(sccache_entries)
        for items in groups.values():
            items.sort(key=lambda x: x.get("last_accessed_at") or x.get("created_at") or "", reverse=True)
            trimmable.extend(items[1:keep_per_prefix])
        trimmable.sort(key=lambda x: x.get("last_accessed_at") or x.get("created_at") or "")
        for c in trimmable:
            if kept_bytes <= max_bytes:
                break
            to_delete.append(c)
            kept_bytes -= c.get("size_in_bytes", 0)

    return to_delete


def main():
    token = os.environ["WORKER_TOKEN"]
    repo = os.environ["WORKER_REPO"]
    ttl_days = int(os.environ.get("CACHE_TTL_DAYS", str(DEFAULT_TTL_DAYS)))
    keep_per_prefix = int(os.environ.get("CACHE_KEEP_PER_PREFIX", str(DEFAULT_KEEP_PER_PREFIX)))
    max_bytes = int(os.environ.get("CACHE_MAX_BYTES", str(DEFAULT_MAX_BYTES)))

    def gh(method: str, url: str):
        req = urllib.request.Request(
            url,
            method=method,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read().decode("utf-8")
            return r.status, json.loads(raw) if raw.strip() else {}

    caches: list[dict] = []
    page = 1
    while True:
        _, data = gh("GET", f"https://api.github.com/repos/{repo}/actions/caches?per_page=100&page={page}")
        batch = data.get("actions_caches", [])
        if not batch:
            break
        caches.extend(batch)
        if len(batch) < 100:
            break
        page += 1

    only_prefixes = [
        x.strip() for x in os.environ.get("CACHE_ONLY_PREFIXES", "").split(",") if x.strip()
    ]
    if only_prefixes:
        caches = [c for c in caches if any((c.get("key") or "").startswith(pf) for pf in only_prefixes)]

    if not caches:
        print("No active caches found.")
        return

    total_bytes = sum(c.get("size_in_bytes", 0) for c in caches)
    to_delete = select_caches_to_delete(
        caches,
        ttl_days=ttl_days,
        keep_per_prefix=keep_per_prefix,
        max_bytes=max_bytes,
    )

    deleted = 0
    freed = 0
    for c in to_delete:
        cid = c["id"]
        try:
            gh("DELETE", f"https://api.github.com/repos/{repo}/actions/caches/{cid}")
            deleted += 1
            freed += c.get("size_in_bytes", 0)
            print(
                f"Deleted stale cache: {c.get('key')} "
                f"({c.get('size_in_bytes', 0)/1024/1024:.1f} MB, "
                f"last_accessed={c.get('last_accessed_at') or c.get('created_at') or '-'})"
            )
        except urllib.error.HTTPError as e:
            print(f"Failed to delete cache {cid}: HTTP {e.code}")

    print(
        f"Cache prune complete. Before={total_bytes/1024/1024/1024:.2f} GB ({len(caches)} entries), "
        f"Deleted={deleted} ({freed/1024/1024/1024:.2f} GB), "
        f"Remaining~={(total_bytes - freed)/1024/1024/1024:.2f} GB."
    )


if __name__ == "__main__":
    main()
