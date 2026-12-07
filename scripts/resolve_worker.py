#!/usr/bin/env python3
"""Resolve target commit and `.pengj-templates/ci-worker.toml` into dynamic GHA matrices."""
import base64
import fnmatch
import hashlib
import json
import os
import re
import sys
import tomllib
import urllib.error
import urllib.request

MAX_EXTRA_CACHES = 4


def _normalize_cache_path(raw_path: str) -> str:
    p = str(raw_path or "").strip()
    if not p:
        return ""
    if p.startswith(("/", "~", "$", "%")) or (len(p) >= 2 and p[1] == ":" and p[0].isalpha()):
        return p
    return f"target/{p}"


def _normalize_str_list(raw) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        val = raw.strip()
        return [val] if val else []
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    return []


def resolve_extra_caches(extra_caches: list[dict] | None, max_slots: int = MAX_EXTRA_CACHES) -> dict[str, str]:
    """Normalize up to `max_slots` [[job.extra_cache]] entries into flat matrix/output fields."""
    items = [c for c in (extra_caches or []) if isinstance(c, dict)]
    if len(items) > max_slots:
        print(
            f"Warn: job defines {len(items)} extra_cache entries; only the first {max_slots} will be mounted.",
            file=sys.stderr,
        )
    result: dict[str, str] = {}
    for idx in range(max_slots):
        entry = items[idx] if idx < len(items) else {}
        result[f"extra_cache_{idx}_path"] = _normalize_cache_path(entry.get("path") or "")
        result[f"extra_cache_{idx}_key"] = str(entry.get("key_prefix") or "").strip()
    # Backward-compatible aliases for slot 0
    result["extra_cache_path"] = result["extra_cache_0_path"]
    result["extra_cache_key"] = result["extra_cache_0_key"]
    return result


DEFAULT_FULL_RUN_PATHS = [
    "Cargo.toml",
    "Cargo.lock",
    ".cargo/",
    ".config/nextest.toml",
    ".pengj-templates/ci-worker.toml",
    ".pengj-templates/test-partitions.toml",
]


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


def fetch_default_branch(token: str, repo: str) -> str:
    try:
        info = gh(token, "GET", f"https://api.github.com/repos/{repo}")
        br = (info.get("default_branch") or "").strip()
        if br:
            return br
    except Exception as e:
        print(f"Warn: failed to fetch default_branch for {repo}: {e}", file=sys.stderr)
    return "main"


def fetch_changed_files(token: str, repo: str, base_sha: str, head_sha: str) -> list[str] | None:
    """Return list of changed file paths between base_sha and head_sha, or None if indeterminate."""
    if not base_sha or not head_sha or base_sha == head_sha:
        return None
    try:
        cmp_data = gh(token, "GET", f"https://api.github.com/repos/{repo}/compare/{base_sha}...{head_sha}")
        files = cmp_data.get("files")
        if not isinstance(files, list):
            return None
        if len(files) >= 300:
            return None
        return [str(f.get("filename") or "") for f in files if f.get("filename")]
    except Exception as e:
        print(f"Warn: compare {base_sha[:8]}...{head_sha[:8]} failed: {e}", file=sys.stderr)
        return None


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


def match_path_pattern(filepath: str, pattern: str) -> bool:
    fp = filepath.strip().lstrip("./")
    pat = pattern.strip().lstrip("./")
    if not pat:
        return False
    if pat.endswith("/"):
        return fp.startswith(pat)
    if any(ch in pat for ch in ("*", "?", "[")):
        return fnmatch.fnmatch(fp, pat)
    return fp == pat or fp.startswith(pat + "/")


def any_path_matches(changed_files: list[str], patterns: list[str]) -> bool:
    return any(match_path_pattern(f, p) for f in changed_files for p in patterns)


def should_skip_job_for_paths(
    job_paths: list[str],
    changed_files: list[str] | None,
    force_full: bool,
) -> bool:
    if force_full or changed_files is None or not job_paths:
        return False
    return not any_path_matches(changed_files, job_paths)


def resolve_cache_shared_key(repo_hash: str, job_id: str, explicit_shared_key: str) -> str:
    key = (explicit_shared_key or "").strip()
    if key:
        return f"{repo_hash}-{key}"
    return f"{repo_hash}-{job_id}"


def resolve_save_cache(ref: str, default_branch: str, save_cache_branches: list[str] | None, job_override=None) -> bool:
    if job_override is not None:
        return bool(job_override)
    allowed = save_cache_branches if save_cache_branches is not None else [default_branch]
    normalized_ref = ref.removeprefix("refs/heads/")
    return normalized_ref in [str(b).strip().removeprefix("refs/heads/") for b in allowed]


def parse_optional_bool(raw: str | bool | None) -> bool | None:
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return None
    val = str(raw).strip().lower()
    if not val:
        return None
    if val in ("true", "1", "yes", "on"):
        return True
    if val in ("false", "0", "no", "off"):
        return False
    return None


def parse_job_selectors(raw: str | None) -> list[str]:
    if not raw:
        return []
    selectors: list[str] = []
    seen: set[str] = set()
    for part in str(raw).split(","):
        item = part.strip().removeprefix("ci/")
        if item and item not in seen:
            seen.add(item)
            selectors.append(item)
    return selectors


def is_adhoc_mode(job_selectors: list[str], test_filter: str) -> bool:
    return bool(job_selectors) or bool((test_filter or "").strip())


def resolve_skip_gate(raw_skip_gate: str | bool | None, adhoc: bool) -> bool:
    explicit = parse_optional_bool(raw_skip_gate)
    if explicit is not None:
        return explicit
    return adhoc


def resolve_report_status(raw_report_status: str | bool | None, adhoc: bool) -> bool:
    explicit = parse_optional_bool(raw_report_status)
    if explicit is not None:
        return explicit
    return not adhoc


def entry_matches_selectors(entry: dict, selectors: list[str]) -> bool:
    if not selectors:
        return True
    candidates = {entry["id"], entry["source_job_id"]}
    if entry.get("partition"):
        candidates.add(entry["partition"])
    return any(sel in candidates for sel in selectors)


def resolve_plan(
    cfg: dict,
    *,
    repo_hash: str,
    ref: str,
    default_branch: str,
    suite: str = "all",
    jobs_raw: str = "",
    test_filter: str = "",
    skip_gate_raw: str | bool | None = "",
    report_status_raw: str | bool | None = "",
    changed_files: list[str] | None = None,
    has_base_sha: bool = True,
    partitions_loader=None,
) -> dict:
    """Resolve manifest configuration and dispatch inputs into an execution plan."""
    suite = (suite or "").strip() or "all"
    test_filter = (test_filter or "").strip()
    job_selectors = parse_job_selectors(jobs_raw)
    adhoc = is_adhoc_mode(job_selectors, test_filter)
    skip_gate = resolve_skip_gate(skip_gate_raw, adhoc)
    report_status = resolve_report_status(report_status_raw, adhoc)

    submodules_mode = (cfg.get("submodules") or "none").strip().lower()
    submodules_checkout = {
        "none": "false",
        "shallow": "true",
        "recursive": "recursive",
    }.get(submodules_mode, "false")

    gate_cfg = cfg.get("gate") or {}
    gate_enabled = bool(gate_cfg.get("enabled", True)) and not skip_gate
    gate_rustfmt = bool(gate_cfg.get("rustfmt", True))
    dep_guard_cmd = (cfg.get("dep_guard") or "").strip()
    has_dep_guard = bool(dep_guard_cmd) and not skip_gate

    save_cache_branches = cfg.get("save_cache_branches")
    full_run_paths = cfg.get("full_run_paths")
    if full_run_paths is None:
        full_run_paths = DEFAULT_FULL_RUN_PATHS

    normalized_ref = ref.removeprefix("refs/heads/")
    is_default_branch = normalized_ref == default_branch
    force_full = is_default_branch or not has_base_sha or bool(job_selectors)
    if not force_full:
        if changed_files is None or any_path_matches(changed_files, full_run_paths):
            force_full = True

    partitions_doc = None
    linux_jobs = []
    windows_jobs = []
    pending_contexts = []
    skipped_contexts = []

    if gate_enabled:
        pending_contexts.append("ci/gate")
    if has_dep_guard:
        pending_contexts.append("ci/dep-guard")

    for job in cfg.get("job") or []:
        job_id = str(job["id"]).strip()
        runs_on = str(job["runs_on"]).strip()
        job_suites = job.get("suite") or default_suites_for_runner(runs_on)
        if not job_selectors:
            if suite not in job_suites:
                continue
        elif suite != "all" and suite not in job_suites:
            continue

        is_windows = runs_on.lower().startswith("windows")
        job_paths = [str(p) for p in (job.get("paths") or []) if str(p).strip()]
        extra_cache_fields = resolve_extra_caches(job.get("extra_cache") or [])

        shared_key = resolve_cache_shared_key(
            repo_hash, job_id, str(job.get("cache_shared_key") or "")
        )
        save_cache = resolve_save_cache(
            ref, default_branch, save_cache_branches, job.get("save_cache")
        )

        artifacts = _normalize_str_list(job.get("artifacts"))
        artifacts_on_failure = _normalize_str_list(job.get("artifacts_on_failure"))

        base_entry = {
            "id": job_id,
            "name": str(job.get("name") or job_id),
            "runs_on": runs_on,
            "timeout_minutes": int(job.get("timeout_minutes") or 30),
            "apt_packages": " ".join(job.get("apt_packages") or []),
            "rust_cache": bool(job.get("rust_cache", True)),
            "rust_cache_targets": bool(job.get("rust_cache_targets", True)),
            "cache_shared_key": shared_key,
            "save_cache": save_cache,
            "sccache": bool(job.get("sccache", False)),
            "nextest": bool(job.get("nextest", False)),
            "artifacts": artifacts,
            "artifacts_on_failure": artifacts_on_failure,
            **extra_cache_fields,
            "partition": "",
        }

        entries = []
        if job.get("use_test_partitions", False):
            if partitions_doc is None:
                partitions_doc = partitions_loader() if partitions_loader is not None else {}
            parts = (partitions_doc or {}).get("partition") or [{"name": "default"}]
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

        if job_selectors:
            entries = [e for e in entries if entry_matches_selectors(e, job_selectors)]
            if not entries:
                continue
        elif should_skip_job_for_paths(job_paths, changed_files, force_full):
            for e in entries:
                skipped_contexts.append(f"ci/{e['id']}")
            continue

        for e in entries:
            pending_contexts.append(f"ci/{e['id']}")
            if is_windows:
                windows_jobs.append(e)
            else:
                linux_jobs.append(e)

    return {
        "suite": suite,
        "submodules": submodules_checkout,
        "gate_enabled": gate_enabled,
        "gate_rustfmt": gate_rustfmt,
        "has_dep_guard": has_dep_guard,
        "force_full": force_full,
        "is_adhoc": adhoc,
        "skip_gate": skip_gate,
        "report_status": report_status,
        "test_filter": test_filter,
        "job_selectors": job_selectors,
        "linux_jobs": linux_jobs,
        "windows_jobs": windows_jobs,
        "pending_contexts": pending_contexts if report_status else [],
        "skipped_contexts": skipped_contexts if report_status else [],
    }


def main():
    repo = os.environ["TARGET_REPO"].strip()
    token = os.environ["TARGET_TOKEN"].strip()
    sha = os.environ.get("IN_SHA", "").strip()
    base_sha = os.environ.get("IN_BASE_SHA", "").strip()
    in_ref = os.environ.get("IN_REF", "").strip()
    suite = os.environ.get("IN_SUITE", "").strip() or "all"
    jobs_raw = os.environ.get("IN_JOBS", "").strip()
    test_filter = os.environ.get("IN_TEST_FILTER", "").strip()
    skip_gate_raw = os.environ.get("IN_SKIP_GATE", "").strip()
    report_status_raw = os.environ.get("IN_REPORT_STATUS", "").strip()
    run_url = os.environ["RUN_URL"].strip()
    repo_hash = hashlib.sha256(repo.encode("utf-8")).hexdigest()[:8]

    job_selectors = parse_job_selectors(jobs_raw)
    adhoc = is_adhoc_mode(job_selectors, test_filter)
    prelim_report_status = resolve_report_status(report_status_raw, adhoc)

    detected_default_branch = fetch_default_branch(token, repo)
    ref = in_ref or detected_default_branch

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
        if prelim_report_status:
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
    default_branch = (cfg.get("default_branch") or "").strip() or detected_default_branch
    toolchain = detect_toolchain(token, repo, sha, cfg)

    normalized_ref = ref.removeprefix("refs/heads/")
    need_diff = not job_selectors and normalized_ref != default_branch and bool(base_sha)
    changed_files = fetch_changed_files(token, repo, base_sha, sha) if need_diff else None

    def load_partitions():
        part_raw = fetch_repo_text(token, repo, ".pengj-templates/test-partitions.toml", sha)
        return tomllib.loads(part_raw) if part_raw else {}

    plan = resolve_plan(
        cfg,
        repo_hash=repo_hash,
        ref=ref,
        default_branch=default_branch,
        suite=suite,
        jobs_raw=jobs_raw,
        test_filter=test_filter,
        skip_gate_raw=skip_gate_raw,
        report_status_raw=report_status_raw,
        changed_files=changed_files,
        has_base_sha=bool(base_sha),
        partitions_loader=load_partitions,
    )

    if plan["report_status"]:
        post_status(
            token,
            repo,
            sha,
            "success",
            "ci/proxy-dispatch",
            f"Dispatched ({plan['suite']})",
            run_url,
        )
        for ctx in plan["pending_contexts"]:
            post_status(token, repo, sha, "pending", ctx, "Queued in cloud CI worker", run_url)
        for ctx in plan["skipped_contexts"]:
            post_status(token, repo, sha, "success", ctx, "Skipped (no matching path changes)", run_url)

    linux_jobs = plan["linux_jobs"]
    windows_jobs = plan["windows_jobs"]

    if job_selectors and not linux_jobs and not windows_jobs:
        print(f"Warn: jobs filter {job_selectors} matched 0 jobs.", file=sys.stderr)

    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"sha={sha}\n")
        out.write(f"base_sha={base_sha}\n")
        out.write(f"ref={ref}\n")
        out.write(f"default_branch={default_branch}\n")
        out.write(f"suite={plan['suite']}\n")
        out.write(f"toolchain={toolchain}\n")
        out.write(f"submodules={plan['submodules']}\n")
        out.write(f"repo_hash={repo_hash}\n")
        out.write(f"gate_enabled={'true' if plan['gate_enabled'] else 'false'}\n")
        out.write(f"gate_rustfmt={'true' if plan['gate_rustfmt'] else 'false'}\n")
        out.write(f"has_dep_guard={'true' if plan['has_dep_guard'] else 'false'}\n")
        out.write(f"report_status={'true' if plan['report_status'] else 'false'}\n")
        out.write(f"is_adhoc={'true' if plan['is_adhoc'] else 'false'}\n")
        out.write(f"test_filter={plan['test_filter']}\n")
        out.write(f"linux_count={len(linux_jobs)}\n")
        out.write(f"windows_count={len(windows_jobs)}\n")
        out.write(f"linux_matrix={json.dumps(linux_jobs, separators=(',', ':'))}\n")
        out.write(f"windows_matrix={json.dumps(windows_jobs, separators=(',', ':'))}\n")
        out.write(f"run_url={run_url}\n")

    print(
        f"Resolved {repo}@{sha[:8]} ref={ref} default_branch={default_branch} "
        f"suite={plan['suite']} toolchain={toolchain} submodules={plan['submodules']} "
        f"adhoc={plan['is_adhoc']} report_status={plan['report_status']} "
        f"skip_gate={plan['skip_gate']} jobs={job_selectors or '-'} "
        f"test_filter={plan['test_filter'] or '-'} force_full={plan['force_full']} "
        f"linux={len(linux_jobs)} windows={len(windows_jobs)} "
        f"skipped={len(plan['skipped_contexts'])}"
    )


if __name__ == "__main__":
    main()
