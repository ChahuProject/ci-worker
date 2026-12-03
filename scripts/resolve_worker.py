#!/usr/bin/env python3
"""Resolve target commit and `.pengj-templates/ci-worker.toml` into dynamic GHA matrices."""
import base64
import hashlib
import json
import os
import re
import sys
import tomllib
import urllib.error
import urllib.request


def gh(token: str, method: str, url: str, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=25) as r:
        raw = r.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else {}


def fetch_repo_text(token: str, repo: str, path: str, sha: str):
    try:
        f = gh(token, "GET", f"https://api.github.com/repos/{repo}/contents/{path}?ref={sha}")
        return base64.b64decode(f["content"]).decode("utf-8")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def post_status(token: str, repo: str, sha: str, state: str, context: str, desc: str, url: str):
    try:
        gh(
            token,
            "POST",
            f"https://api.github.com/repos/{repo}/statuses/{sha}",
            {
                "state": state,
                "context": context,
                "description": desc[:140],
                "target_url": url,
            },
        )
    except Exception as e:
        print(f"Warn: failed to post status {context}={state}: {e}", file=sys.stderr)


def detect_toolchain(token: str, repo: str, sha: str, cfg: dict) -> str:
    explicit = (cfg.get("toolchain") or "").strip()
    if explicit:
        return explicit
    tc_raw = fetch_repo_text(token, repo, "rust-toolchain.toml", sha)
    if tc_raw:
        try:
            tc_doc = tomllib.loads(tc_raw)
            ch = (tc_doc.get("toolchain", {}).get("channel") or "").strip()
            if ch:
                return ch
        except Exception:
            m = re.search(r'channel\s*=\s*"([^"]+)"', tc_raw)
            if m:
                return m.group(1)
    return "stable"


def default_suites_for_runner(runs_on: str) -> list[str]:
    lower = runs_on.lower()
    if lower.startswith("windows"):
        return ["all", "windows"]
    return ["all", "linux"]


def main():
    repo = os.environ["TARGET_REPO"].strip()
    token = os.environ["TARGET_TOKEN"].strip()
    sha = os.environ.get("IN_SHA", "").strip()
    base_sha = os.environ.get("IN_BASE_SHA", "").strip()
    ref = os.environ.get("IN_REF", "").strip() or "main"
    suite = os.environ.get("IN_SUITE", "").strip() or "all"
    run_url = os.environ["RUN_URL"].strip()
    repo_hash = hashlib.sha256(repo.encode("utf-8")).hexdigest()[:8]

    if not sha:
        c = gh(token, "GET", f"https://api.github.com/repos/{repo}/commits/{ref}")
        sha = c["sha"]
        if not base_sha and c.get("parents"):
            base_sha = c["parents"][0]["sha"]

    manifest_raw = fetch_repo_text(token, repo, ".pengj-templates/ci-worker.toml", sha)
    if not manifest_raw:
        print(
            f"Error: {repo}@{sha[:8]} does not contain .pengj-templates/ci-worker.toml",
            file=sys.stderr,
        )
        post_status(
            token,
            repo,
            sha,
            "failure",
            "ci/resolve",
            "Missing .pengj-templates/ci-worker.toml in target repo",
            run_url,
        )
        sys.exit(1)

    cfg = tomllib.loads(manifest_raw)
    toolchain = detect_toolchain(token, repo, sha, cfg)
    submodules_mode = (cfg.get("submodules") or "none").strip().lower()
    submodules_checkout = {
        "none": "false",
        "shallow": "true",
        "recursive": "recursive",
    }.get(submodules_mode, "false")

    gate_cfg = cfg.get("gate") or {}
    gate_enabled = bool(gate_cfg.get("enabled", True))
    gate_rustfmt = bool(gate_cfg.get("rustfmt", True))
    dep_guard_cmd = (cfg.get("dep_guard") or "").strip()
    has_dep_guard = bool(dep_guard_cmd)

    # Optionally load test-partitions.toml if any job sets use_test_partitions = true
    partitions_doc = None
    linux_jobs = []
    windows_jobs = []
    pending_contexts = []

    if gate_enabled:
        pending_contexts.append("ci/gate")
    if has_dep_guard:
        pending_contexts.append("ci/dep-guard")

    for job in cfg.get("job") or []:
        job_id = str(job["id"]).strip()
        runs_on = str(job["runs_on"]).strip()
        job_suites = job.get("suite") or default_suites_for_runner(runs_on)
        if suite not in job_suites:
            continue

        is_windows = runs_on.lower().startswith("windows")
        extra_caches = job.get("extra_cache") or []
        cache0 = extra_caches[0] if extra_caches else {}
        raw_cache_path = str(cache0.get("path") or "").strip()
        if raw_cache_path and not raw_cache_path.startswith(("/", "~", "$")):
            resolved_cache_path = f"target/{raw_cache_path}"
        else:
            resolved_cache_path = raw_cache_path

        base_entry = {
            "id": job_id,
            "name": str(job.get("name") or job_id),
            "runs_on": runs_on,
            "timeout_minutes": int(job.get("timeout_minutes") or 30),
            "apt_packages": " ".join(job.get("apt_packages") or []),
            "rust_cache": bool(job.get("rust_cache", True)),
            "sccache": bool(job.get("sccache", False)),
            "nextest": bool(job.get("nextest", False)),
            "extra_cache_path": resolved_cache_path,
            "extra_cache_key": str(cache0.get("key_prefix") or ""),
            "partition": "",
        }

        entries = []
        if job.get("use_test_partitions", False):
            if partitions_doc is None:
                part_raw = fetch_repo_text(
                    token, repo, ".pengj-templates/test-partitions.toml", sha
                )
                partitions_doc = tomllib.loads(part_raw) if part_raw else {}
            parts = partitions_doc.get("partition") or [{"name": "default"}]
            for p in parts:
                p_name = str(p["name"]).strip()
                e = dict(base_entry)
                e["id"] = f"{job_id}-{p_name}" if len(parts) > 1 else job_id
                e["name"] = f"{base_entry['name']} ({p_name})" if len(parts) > 1 else base_entry["name"]
                p_apts = list(job.get("apt_packages") or []) + list(p.get("apt_packages") or [])
                e["apt_packages"] = " ".join(dict.fromkeys(p_apts))
                e["partition"] = p_name
                e["source_job_id"] = job_id
                entries.append(e)
        else:
            base_entry["source_job_id"] = job_id
            entries.append(base_entry)

        for e in entries:
            pending_contexts.append(f"ci/{e['id']}")
            if is_windows:
                windows_jobs.append(e)
            else:
                linux_jobs.append(e)

    post_status(
        token,
        repo,
        sha,
        "success",
        "ci/proxy-dispatch",
        f"Dispatched ({suite})",
        run_url,
    )
    for ctx in pending_contexts:
        post_status(token, repo, sha, "pending", ctx, "Queued in cloud CI worker", run_url)

    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"sha={sha}\n")
        out.write(f"base_sha={base_sha}\n")
        out.write(f"ref={ref}\n")
        out.write(f"suite={suite}\n")
        out.write(f"toolchain={toolchain}\n")
        out.write(f"submodules={submodules_checkout}\n")
        out.write(f"repo_hash={repo_hash}\n")
        out.write(f"gate_enabled={'true' if gate_enabled else 'false'}\n")
        out.write(f"gate_rustfmt={'true' if gate_rustfmt else 'false'}\n")
        out.write(f"has_dep_guard={'true' if has_dep_guard else 'false'}\n")
        out.write(f"linux_count={len(linux_jobs)}\n")
        out.write(f"windows_count={len(windows_jobs)}\n")
        out.write(f"linux_matrix={json.dumps(linux_jobs, separators=(',', ':'))}\n")
        out.write(f"windows_matrix={json.dumps(windows_jobs, separators=(',', ':'))}\n")
        out.write(f"run_url={run_url}\n")

    print(
        f"Resolved {repo}@{sha[:8]} suite={suite} toolchain={toolchain} "
        f"submodules={submodules_checkout} linux={len(linux_jobs)} windows={len(windows_jobs)}"
    )


if __name__ == "__main__":
    main()
