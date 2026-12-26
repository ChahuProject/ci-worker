#!/usr/bin/env python3
"""Shared fixed-cadence throttle, run-log cleanup, and self-chaining helper.

Used by `scheduled-auto-release.yml` (both public direct repos and `ci-worker`
proxies) and `scheduled-full-sweep.yml` to run on a reliable fixed interval
(default 30 minutes) without depending solely on GitHub Actions' best-effort
`on.schedule` cron.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Callable

UA = "pengj-templates-cadence/1.0"
MAX_DELAY_SECONDS = 3600


def gh_request(
    method: str, path: str, token: str, payload: dict[str, Any] | None = None
) -> tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": UA,
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        f"https://api.github.com{path}",
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:300]
        return exc.code, body


def clamp_delay_seconds(
    raw_seconds: int | str | None, *, max_seconds: int = MAX_DELAY_SECONDS
) -> int:
    try:
        val = int(str(raw_seconds or "0").strip())
    except ValueError:
        return 0
    if val <= 0:
        return 0
    return min(val, max_seconds)


def sleep_with_heartbeat(
    seconds: int,
    *,
    chunk_seconds: int = 300,
    sleep_fn: Callable[[float], None] = time.sleep,
    log_fn: Callable[[str], None] = print,
) -> int:
    total = clamp_delay_seconds(seconds)
    if total <= 0:
        return 0
    remaining = total
    log_fn(
        f"[cadence] sleeping {total}s ({total / 60:.1f}m) until next fixed-cadence check..."
    )
    while remaining > 0:
        step = min(remaining, max(1, chunk_seconds))
        sleep_fn(step)
        remaining -= step
        if remaining > 0:
            log_fn(f"[cadence] {remaining}s ({remaining / 60:.1f}m) remaining...")
    log_fn("[cadence] wait complete; proceeding with check.")
    return total


def select_runs_to_delete(
    runs: list[dict[str, Any]],
    *,
    current_run_id: int | str | None = None,
    keep_recent: int = 10,
    keep_failures: int = 3,
) -> list[int]:
    """Return completed run IDs eligible for deletion (newest-first input order)."""
    cur_id = str(current_run_id or "").strip()
    keep_ids: set[str] = set()
    kept_any = 0
    kept_fail = 0
    deletable: list[int] = []

    for run in runs:
        rid = str(run.get("id") or "")
        if not rid or rid == cur_id:
            continue
        if str(run.get("status") or "") != "completed":
            continue
        conclusion = str(run.get("conclusion") or "")
        if kept_any < keep_recent:
            keep_ids.add(rid)
            kept_any += 1
            if conclusion == "failure":
                kept_fail += 1
            continue
        if conclusion == "failure" and kept_fail < keep_failures:
            keep_ids.add(rid)
            kept_fail += 1
            continue
        if rid not in keep_ids:
            deletable.append(int(rid))
    return deletable


def cleanup_old_runs(
    *,
    proxy_repo: str,
    workflow: str,
    token: str,
    current_run_id: int | str | None = None,
    keep_recent: int = 10,
    keep_failures: int = 3,
    request_fn: Callable[..., tuple[int, Any]] = gh_request,
    log_fn: Callable[[str], None] = print,
) -> int:
    if not proxy_repo or not workflow or not token:
        log_fn("[cadence] cleanup skipped (missing repo/workflow/token).")
        return 0
    status, data = request_fn(
        "GET",
        f"/repos/{proxy_repo}/actions/workflows/{workflow}/runs?per_page=50",
        token,
    )
    if status != 200 or not isinstance(data, dict):
        log_fn(f"[cadence] cleanup skipped (GET runs HTTP {status}).")
        return 0
    runs = data.get("workflow_runs") or []
    to_delete = select_runs_to_delete(
        runs,
        current_run_id=current_run_id,
        keep_recent=keep_recent,
        keep_failures=keep_failures,
    )
    deleted = 0
    for rid in to_delete:
        d_status, _ = request_fn(
            "DELETE",
            f"/repos/{proxy_repo}/actions/runs/{rid}",
            token,
        )
        if d_status in (200, 204):
            deleted += 1
        elif d_status == 403:
            log_fn(
                "[cadence] cleanup stopped (HTTP 403: missing actions write permission)."
            )
            break
    log_fn(
        f"[cadence] cleanup removed {deleted}/{len(to_delete)} old run(s) from {workflow}."
    )
    return deleted


def dispatch_next_run(
    *,
    proxy_repo: str,
    workflow: str,
    token: str,
    target_repo: str,
    interval_seconds: int,
    ref: str = "main",
    paused: bool = False,
    chain_enabled: bool = True,
    request_fn: Callable[..., tuple[int, Any]] = gh_request,
    log_fn: Callable[[str], None] = print,
) -> bool:
    if not chain_enabled:
        log_fn("[cadence] chaining disabled for this run.")
        return False
    if paused:
        log_fn("[cadence] paused flag is true; stopping self-chain.")
        return False
    if not target_repo:
        log_fn("[cadence] TARGET_REPO is empty; skipping self-chain on template repo.")
        return False
    if not proxy_repo or not workflow or not token:
        log_fn("[cadence] missing proxy_repo/workflow/token; cannot chain next run.")
        return False

    # Avoid stacking duplicate active (non-stale) queued/waiting runs for the same workflow.
    stale_cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=6)
    for state in ("queued", "waiting"):
        st, data = request_fn(
            "GET",
            f"/repos/{proxy_repo}/actions/workflows/{workflow}/runs?status={state}&per_page=10",
            token,
        )
        if st != 200 or not isinstance(data, dict) or int(data.get("total_count") or 0) <= 0:
            continue
        workflow_runs = data.get("workflow_runs")
        if not isinstance(workflow_runs, list):
            log_fn(
                f"[cadence] {workflow} already has a {state} run; skipping duplicate chain."
            )
            return False
        fresh = False
        for run in workflow_runs:
            if not isinstance(run, dict):
                continue
            raw_ts = run.get("updated_at") or run.get("created_at")
            parsed_ts: dt.datetime | None = None
            if isinstance(raw_ts, str) and raw_ts.strip():
                t = raw_ts.strip()
                if t.endswith("Z"):
                    t = t[:-1] + "+00:00"
                try:
                    parsed_ts = dt.datetime.fromisoformat(t)
                    if parsed_ts.tzinfo is None:
                        parsed_ts = parsed_ts.replace(tzinfo=dt.timezone.utc)
                    else:
                        parsed_ts = parsed_ts.astimezone(dt.timezone.utc)
                except ValueError:
                    parsed_ts = None
            if parsed_ts is None or parsed_ts >= stale_cutoff:
                fresh = True
                break
        if fresh:
            log_fn(
                f"[cadence] {workflow} already has a {state} run; skipping duplicate chain."
            )
            return False
        log_fn(
            f"[cadence] warning: ignoring stale {state} run(s) older than 6h on {workflow}."
        )

    delay = clamp_delay_seconds(max(60, interval_seconds))
    st, body = request_fn(
        "POST",
        f"/repos/{proxy_repo}/actions/workflows/{workflow}/dispatches",
        token,
        payload={
            "ref": ref,
            "inputs": {
                "delay_seconds": str(delay),
                "chain": "true",
            },
        },
    )
    if st in (200, 204):
        log_fn(
            f"[cadence] chained next {workflow} run in {delay}s ({delay / 60:.1f}m)."
        )
        return True
    log_fn(
        f"[cadence] warning: failed to chain {workflow} (HTTP {st}): {body}. "
        "Falling back to on.schedule / on.push triggers."
    )
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Shared fixed-cadence helper for scheduled auto-release workflows."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sleep = sub.add_parser("sleep")
    p_sleep.add_argument("--seconds", default=os.environ.get("DELAY_SECONDS", "0"))
    p_sleep.add_argument("--chunk-seconds", type=int, default=300)

    p_clean = sub.add_parser("cleanup")
    p_clean.add_argument("--proxy-repo", default=os.environ.get("PROXY_REPO", ""))
    p_clean.add_argument("--workflow", required=True)
    p_clean.add_argument("--keep-recent", type=int, default=10)
    p_clean.add_argument("--keep-failures", type=int, default=3)

    p_chain = sub.add_parser("chain")
    p_chain.add_argument("--proxy-repo", default=os.environ.get("PROXY_REPO", ""))
    p_chain.add_argument("--workflow", required=True)
    p_chain.add_argument("--ref", default=os.environ.get("DEFAULT_REF", "main"))
    p_chain.add_argument("--interval-seconds", type=int, default=1800)

    args = parser.parse_args(argv)

    if args.cmd == "sleep":
        sleep_with_heartbeat(
            clamp_delay_seconds(args.seconds),
            chunk_seconds=args.chunk_seconds,
        )
        return 0

    if args.cmd == "cleanup":
        cleanup_old_runs(
            proxy_repo=args.proxy_repo.strip(),
            workflow=args.workflow.strip(),
            token=os.environ.get("PROXY_TOKEN", "").strip(),
            current_run_id=os.environ.get("GITHUB_RUN_ID", ""),
            keep_recent=args.keep_recent,
            keep_failures=args.keep_failures,
        )
        return 0

    if args.cmd == "chain":
        chain_raw = os.environ.get("CHAIN_ENABLED", "true").strip().lower()
        paused_raw = os.environ.get("PAUSED", "false").strip().lower()
        dispatch_next_run(
            proxy_repo=args.proxy_repo.strip(),
            workflow=args.workflow.strip(),
            token=os.environ.get("PROXY_TOKEN", "").strip(),
            target_repo=os.environ.get("TARGET_REPO", "").strip(),
            interval_seconds=args.interval_seconds,
            ref=args.ref.strip() or "main",
            paused=paused_raw == "true",
            chain_enabled=chain_raw not in ("false", "0", "no"),
        )
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
