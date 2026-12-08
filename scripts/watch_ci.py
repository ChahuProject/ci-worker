#!/usr/bin/env python3
"""Poll target repository open PRs, PR `/ci` comment commands, and default branch HEAD."""
import json
import os
import shlex
import sys
import urllib.error
import urllib.request

SKIP_BRANCH_PREFIXES = ("proto/", "experiment/")
SKIP_LABEL = "skip-ci"
ALLOWED_COMMENT_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


def should_skip_pr(pr: dict) -> tuple[bool, str]:
    """Return (True, reason) if a PR should be skipped by auto-watcher."""
    if pr.get("draft"):
        return True, "draft PR"

    head_ref = str((pr.get("head") or {}).get("ref") or "").strip()
    for prefix in SKIP_BRANCH_PREFIXES:
        if head_ref.startswith(prefix):
            return True, f"branch prefix '{prefix}'"

    labels = pr.get("labels") or []
    for lbl in labels:
        if isinstance(lbl, dict):
            name = str(lbl.get("name") or "").strip().lower()
        else:
            name = str(lbl or "").strip().lower()
        if name == SKIP_LABEL:
            return True, f"label '{SKIP_LABEL}'"

    return False, ""


def filter_pr_candidates(prs: list[dict]) -> tuple[list[dict], list[tuple[str, str, str]]]:
    """Convert open PR payloads into CI candidates, returning (candidates, skipped_info)."""
    candidates: list[dict] = []
    skipped: list[tuple[str, str, str]] = []
    for pr in prs or []:
        pr_number = str(pr.get("number") or "")
        head = pr.get("head") or {}
        base = pr.get("base") or {}
        head_ref = str(head.get("ref") or "").strip()

        skip, reason = should_skip_pr(pr)
        if skip:
            skipped.append((pr_number, head_ref, reason))
            continue

        candidates.append(
            {
                "sha": head["sha"],
                "base_sha": base["sha"],
                "ref": head_ref,
                "pr_number": pr_number,
            }
        )
    return candidates, skipped


def is_authorized_commenter(comment: dict) -> bool:
    """Return True iff comment author_association is OWNER, MEMBER, or COLLABORATOR."""
    assoc = str(comment.get("author_association") or "").strip().upper()
    return assoc in ALLOWED_COMMENT_ASSOCIATIONS


def has_eyes_reaction(comment: dict, reactions: list[dict] | None = None) -> bool:
    """Return True if the comment already has an `eyes` reaction."""
    summary = comment.get("reactions")
    if isinstance(summary, dict) and "eyes" in summary:
        try:
            if int(summary.get("eyes") or 0) > 0:
                return True
        except (TypeError, ValueError):
            pass
    if reactions is not None:
        return any(str(r.get("content") or "").strip() == "eyes" for r in reactions)
    return False


def parse_ci_comment_command(body: str | None) -> dict | None:
    """Parse the first valid `/ci ...` command line in a PR comment body.

    Supported commands:
    - `/ci all`
    - `/ci run <job1,job2>`
    - `/ci filter <nextest_expr>`
    - `/ci task <task_id> [k=v ...]`
    """
    if not body:
        return None
    in_fence = False
    for raw_line in str(body).splitlines():
        line = raw_line.strip()
        if line.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not line or line.startswith(">"):
            continue
        if not (line == "/ci" or line.startswith("/ci ") or line.startswith("/ci\t")):
            continue

        rest = line[3:].strip()
        if not rest:
            continue
        parts = rest.split(None, 1)
        subcmd = parts[0].lower()
        arg_str = parts[1].strip() if len(parts) > 1 else ""

        if subcmd == "all" and not arg_str:
            return {"kind": "all"}

        if subcmd == "run" and arg_str:
            jobs: list[str] = []
            seen: set[str] = set()
            for tok in arg_str.replace(",", " ").split():
                item = tok.strip().removeprefix("ci/")
                if item and item not in seen:
                    seen.add(item)
                    jobs.append(item)
            if jobs:
                return {"kind": "run", "jobs": ",".join(jobs)}
            continue

        if subcmd == "filter" and arg_str:
            expr = arg_str.strip()
            if len(expr) >= 2 and expr[0] == expr[-1] and expr[0] in ("'", '"'):
                expr = expr[1:-1].strip()
            if expr:
                return {"kind": "filter", "test_filter": expr}
            continue

        if subcmd == "task" and arg_str:
            try:
                tokens = shlex.split(arg_str)
            except ValueError:
                continue
            if not tokens:
                continue
            task_id = tokens[0].strip()
            if not task_id or "=" in task_id:
                continue
            params: dict[str, str] = {}
            valid = True
            for tok in tokens[1:]:
                if "=" not in tok:
                    valid = False
                    break
                k, v = tok.split("=", 1)
                k = k.strip()
                if not k:
                    valid = False
                    break
                params[k] = v
            if valid:
                return {"kind": "task", "task": task_id, "params": params}
            continue

    return None


def build_comment_dispatch(pr: dict, cmd: dict) -> tuple[str, dict]:
    """Build (workflow_filename, dispatch_inputs) for a parsed `/ci` comment command."""
    head = pr.get("head") or {}
    base = pr.get("base") or {}
    sha = str(head.get("sha") or "")
    base_sha = str(base.get("sha") or "")
    head_ref = str(head.get("ref") or "").strip()
    pr_number = str(pr.get("number") or "")

    kind = cmd["kind"]
    if kind == "task":
        return (
            "task-run.yml",
            {
                "task": cmd["task"],
                "params": json.dumps(cmd.get("params") or {}, separators=(",", ":")),
                "sha": sha,
                "ref": head_ref,
            },
        )

    inputs = {
        "sha": sha,
        "base_sha": base_sha,
        "ref": head_ref,
        "pr_number": pr_number,
        "suite": "all",
    }
    if kind == "run":
        inputs["jobs"] = cmd["jobs"]
    elif kind == "filter":
        inputs["test_filter"] = cmd["test_filter"]
    return ("ci-run.yml", inputs)


def process_pr_comment_commands(
    *,
    target_repo: str,
    worker_repo: str,
    prs: list[dict],
    api_call,
) -> list[dict]:
    """Scan open PR comments for authorized `/ci` commands, deduplicate with `eyes`, and dispatch."""
    dispatched_cmds: list[dict] = []
    for pr in prs or []:
        pr_number = pr.get("number")
        if not pr_number:
            continue
        try:
            _, comments = api_call(
                "GET",
                f"https://api.github.com/repos/{target_repo}/issues/{pr_number}/comments?per_page=30",
                None,
            )
        except Exception as exc:
            print(f"Warn: failed to fetch comments for PR #{pr_number}: {exc}", file=sys.stderr)
            continue

        if not isinstance(comments, list) or not comments:
            continue

        for comment in comments[-15:]:
            cmd = parse_ci_comment_command(comment.get("body"))
            if cmd is None:
                continue
            comment_id = comment.get("id")
            if not is_authorized_commenter(comment):
                assoc = comment.get("author_association") or "NONE"
                print(
                    f"Ignored unauthorized /ci comment #{comment_id} on PR #{pr_number} "
                    f"(author_association={assoc})"
                )
                continue

            reactions = None
            if not isinstance(comment.get("reactions"), dict) or "eyes" not in comment.get("reactions", {}):
                try:
                    _, reactions = api_call(
                        "GET",
                        f"https://api.github.com/repos/{target_repo}/issues/comments/{comment_id}/reactions?per_page=30",
                        None,
                    )
                except Exception:
                    reactions = []

            if has_eyes_reaction(comment, reactions):
                continue

            # Mark comment with `eyes` first to avoid duplicate dispatch on retries.
            try:
                api_call(
                    "POST",
                    f"https://api.github.com/repos/{target_repo}/issues/comments/{comment_id}/reactions",
                    {"content": "eyes"},
                )
            except Exception as exc:
                print(
                    f"Warn: failed to add eyes reaction to comment #{comment_id} on PR #{pr_number}: {exc}",
                    file=sys.stderr,
                )
                continue

            wf_file, inputs = build_comment_dispatch(pr, cmd)
            st, _ = api_call(
                "POST",
                f"https://api.github.com/repos/{worker_repo}/actions/workflows/{wf_file}/dispatches",
                {"ref": "main", "inputs": inputs},
            )
            print(
                f"Dispatched {wf_file} from PR #{pr_number} comment #{comment_id} "
                f"(kind={cmd['kind']}): HTTP {st}"
            )
            dispatched_cmds.append(
                {
                    "pr_number": str(pr_number),
                    "comment_id": comment_id,
                    "workflow": wf_file,
                    "command": cmd,
                    "inputs": inputs,
                }
            )
    return dispatched_cmds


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
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read().decode("utf-8")
        return r.status, json.loads(raw) if raw.strip() else {}


def main():
    target_repo = os.environ.get("TARGET_REPO", "").strip()
    token = os.environ.get("TARGET_TOKEN", "").strip()
    worker_repo = os.environ["WORKER_REPO"]

    if not target_repo or not token:
        print("TARGET_REPO or TARGET_TOKEN secret is not configured yet. Skipping.")
        sys.exit(0)

    _, prs = gh(token, "GET", f"https://api.github.com/repos/{target_repo}/pulls?state=open&per_page=20")
    candidates, skipped = filter_pr_candidates(prs)
    for pr_num, head_ref, reason in skipped:
        print(f"Skipped PR #{pr_num} (ref={head_ref}): {reason}")

    # Process explicit `/ci` PR comment commands (works even on draft/skip-ci PRs).
    comment_dispatches = process_pr_comment_commands(
        target_repo=target_repo,
        worker_repo=worker_repo,
        prs=prs,
        api_call=lambda method, url, body: gh(token, method, url, body),
    )

    try:
        default_branch = os.environ.get("TARGET_DEFAULT_BRANCH", "").strip()
        if not default_branch:
            _, repo_info = gh(token, "GET", f"https://api.github.com/repos/{target_repo}")
            default_branch = (repo_info.get("default_branch") or "main").strip()
        _, main_commit = gh(token, "GET", f"https://api.github.com/repos/{target_repo}/commits/{default_branch}")
        parents = main_commit.get("parents") or []
        candidates.append(
            {
                "sha": main_commit["sha"],
                "base_sha": parents[0]["sha"] if parents else "",
                "ref": default_branch,
                "pr_number": "",
            }
        )
    except urllib.error.HTTPError as e:
        print(f"Could not inspect default branch: {e.code}")

    seen_shas = set()
    dispatched = 0
    for c in candidates:
        sha = c["sha"]
        if sha in seen_shas:
            continue
        seen_shas.add(sha)

        _, statuses = gh(token, "GET", f"https://api.github.com/repos/{target_repo}/commits/{sha}/statuses?per_page=30")
        contexts = {s.get("context") for s in statuses}
        if contexts & {"ci/proxy-dispatch", "ci/gate"}:
            continue

        gh(
            token,
            "POST",
            f"https://api.github.com/repos/{target_repo}/statuses/{sha}",
            {
                "state": "success",
                "context": "ci/proxy-dispatch",
                "description": "Dispatched to cloud CI worker",
                "target_url": f"https://github.com/{worker_repo}/actions/workflows/ci-run.yml",
            },
        )

        st, _ = gh(
            token,
            "POST",
            f"https://api.github.com/repos/{worker_repo}/actions/workflows/ci-run.yml/dispatches",
            {
                "ref": "main",
                "inputs": {
                    "sha": sha,
                    "base_sha": c["base_sha"],
                    "ref": c["ref"],
                    "pr_number": c["pr_number"],
                    "suite": "all",
                },
            },
        )
        print(f"Dispatched CI for {sha[:8]} (ref={c['ref']}, pr={c['pr_number'] or '-'}): HTTP {st}")
        dispatched += 1

    print(
        f"Poll complete. Checked {len(seen_shas)} commit(s), "
        f"skipped {len(skipped)} PR(s), dispatched {dispatched}, "
        f"comment_commands={len(comment_dispatches)}."
    )


if __name__ == "__main__":
    main()
