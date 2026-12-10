#!/usr/bin/env python3
"""Zero-dependency CLI client for driving ci-worker Warm DevBox Pool & live-desktop sessions.

Discovers ephemeral session handshakes from TARGET_REPO's private draft release
(`ci-live-sessions`) using GH_TOKEN / ~/.config/gh_token, and drives Linux & Windows
workers via github-relay (default) or cloudflared HTTPS tunnel.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SESSION_RELEASE_TAG = "ci-live-sessions"
UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"


class _NoAuthRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return urllib.request.Request(newurl, headers={"User-Agent": UA})


def load_gh_token() -> str:
    tok = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if tok.strip():
        return tok.strip()
    path = os.path.expanduser("~/.config/gh_token")
    if os.path.exists(path):
        return open(path, encoding="utf-8").read().strip()
    raise RuntimeError("No GitHub token found in GH_TOKEN, GITHUB_TOKEN, or ~/.config/gh_token")


def _gh_json_conditional(
    method: str,
    url: str,
    token: str,
    *,
    etag: str | None = None,
    body: bytes | None = None,
    content_type: str = "application/json",
) -> tuple[int, dict | list | None, str | None]:
    """GitHub REST API call supporting If-None-Match (304 costs 0 primary rate limit)."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": UA,
    }
    if etag and method.upper() == "GET":
        headers["If-None-Match"] = etag
    if body is not None:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            new_etag = resp.headers.get("ETag") or etag
            data = json.loads(raw.decode("utf-8")) if raw else None
            return resp.status, data, new_etag
    except urllib.error.HTTPError as err:
        if err.code == 304:
            new_etag = (err.headers.get("ETag") if err.headers else None) or etag
            return 304, None, new_etag
        raise


def _gh_json(
    method: str,
    url: str,
    token: str,
    *,
    body: bytes | None = None,
    content_type: str = "application/json",
) -> dict | list | None:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": UA,
    }
    if body is not None:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
        return json.loads(raw.decode("utf-8")) if raw else None


def _download_asset_json(asset_url: str, token: str) -> dict:
    dl_req = urllib.request.Request(
        asset_url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/octet-stream",
            "User-Agent": UA,
        },
    )
    opener = urllib.request.build_opener(_NoAuthRedirect())
    with opener.open(dl_req, timeout=20) as dl_resp:
        return json.loads(dl_resp.read().decode("utf-8"))


def _iter_session_draft_releases(releases: list[dict] | None) -> list[dict]:
    matched = [
        r for r in (releases or [])
        if r.get("tag_name") == SESSION_RELEASE_TAG and r.get("draft")
    ]
    matched.sort(key=lambda r: int(r.get("id") or 0))
    return matched


def list_pool_sessions(repo: str, token: str) -> list[dict]:
    """List all active session-*.json handshakes across all ci-live-sessions draft releases."""
    releases = _gh_json("GET", f"https://api.github.com/repos/{repo}/releases?per_page=100", token) or []
    matched_rels = _iter_session_draft_releases(releases)
    if not matched_rels:
        return []
    by_run_id: dict[str, dict] = {}
    for rel in matched_rels:
        for asset in rel.get("assets") or []:
            name = str(asset.get("name") or "")
            if name.startswith("session-") and name.endswith(".json"):
                try:
                    hs = _download_asset_json(asset["url"], token)
                except Exception:
                    continue
                if not isinstance(hs, dict):
                    continue
                rid = str(hs.get("run_id") or name[len("session-"):-len(".json")])
                prev = by_run_id.get(rid)
                if prev is None or int(hs.get("updated_at") or hs.get("created_at") or 0) >= int(
                    prev.get("updated_at") or prev.get("created_at") or 0
                ):
                    by_run_id[rid] = hs
    sessions = list(by_run_id.values())
    sessions.sort(key=lambda s: int(s.get("created_at") or 0), reverse=True)
    return sessions


def fetch_handshake(repo: str, run_id: str, token: str) -> dict | None:
    releases = _gh_json("GET", f"https://api.github.com/repos/{repo}/releases?per_page=100", token) or []
    target_name = f"session-{run_id}.json"
    best: dict | None = None
    for rel in _iter_session_draft_releases(releases):
        for asset in rel.get("assets") or []:
            if asset.get("name") == target_name:
                try:
                    hs = _download_asset_json(asset["url"], token)
                except Exception:
                    continue
                if isinstance(hs, dict):
                    if best is None or int(hs.get("updated_at") or 0) >= int(best.get("updated_at") or 0):
                        best = hs
    return best


def wait_for_handshake(repo: str, run_id: str, token: str, timeout_sec: int = 180) -> dict:
    deadline = time.time() + timeout_sec
    releases_url = f"https://api.github.com/repos/{repo}/releases?per_page=100"
    target_name = f"session-{run_id}.json"
    etag: str | None = None
    while time.time() < deadline:
        status, releases, etag = _gh_json_conditional("GET", releases_url, token, etag=etag)
        if status != 304 and releases:
            for rel in _iter_session_draft_releases(releases):
                for asset in rel.get("assets") or []:
                    if asset.get("name") == target_name:
                        return _download_asset_json(asset["url"], token)
        time.sleep(4)
    raise TimeoutError(f"Timed out waiting for session-{run_id}.json on {repo}")


def call_bridge(
    handshake: dict,
    method: str,
    path: str,
    *,
    repo: str = "",
    gh_token: str = "",
    payload: dict | None = None,
    timeout: int = 120,
) -> tuple[bytes, str]:
    transport = (handshake.get("transport") or ("cloudflared" if handshake.get("url") else "github-relay")).lower()
    if transport == "cloudflared":
        url = handshake["url"].rstrip("/") + path
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {
            "Authorization": f"Bearer {handshake['token']}",
            "User-Agent": UA,
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_resp = resp.read()
                ct_resp = resp.headers.get("Content-Type", "")
                if ct_resp.lower().startswith("image/"):
                    return raw_resp, ct_resp
                is_valid_json = False
                if raw_resp:
                    try:
                        parsed = json.loads(raw_resp.decode("utf-8", errors="replace"))
                        is_valid_json = isinstance(parsed, dict) and "ok" in parsed
                    except Exception:
                        is_valid_json = False
                if is_valid_json:
                    return raw_resp, ct_resp
                if handshake.get("relay_fallback", True) and repo and gh_token:
                    print(
                        "Warn: cloudflared returned empty/non-JSON response; falling back to github-relay.",
                        file=sys.stderr,
                    )
                else:
                    return raw_resp, ct_resp
        except urllib.error.HTTPError as err:
            body = err.read()
            is_bridge_json = False
            try:
                parsed = json.loads(body.decode("utf-8", errors="replace"))
                is_bridge_json = isinstance(parsed, dict) and "ok" in parsed
            except Exception:
                is_bridge_json = False
            if is_bridge_json:
                return body, "application/json"
            if handshake.get("relay_fallback", True) and repo and gh_token:
                print(
                    f"Warn: cloudflared blocked/unavailable (HTTP {err.code}); falling back to github-relay.",
                    file=sys.stderr,
                )
            else:
                return body, "application/json"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if handshake.get("relay_fallback", True) and repo and gh_token:
                print(
                    f"Warn: cloudflared unreachable ({exc}); falling back to github-relay.",
                    file=sys.stderr,
                )
            else:
                raise

    run_id = str(handshake["run_id"])
    req_id = f"{int(time.time() * 1000)}-{secrets.token_hex(3)}"
    rel_id = handshake.get("release_id")
    upload_base = str(handshake.get("upload_base") or "").strip()

    def _resolve_relay_release() -> tuple[int, str]:
        releases = _gh_json("GET", f"https://api.github.com/repos/{repo}/releases?per_page=100", gh_token) or []
        matched = _iter_session_draft_releases(releases)
        for rel in matched:
            for asset in rel.get("assets") or []:
                if asset.get("name") == f"session-{run_id}.json":
                    return rel["id"], str(rel["upload_url"]).split("{", 1)[0]
        if matched:
            return matched[0]["id"], str(matched[0]["upload_url"]).split("{", 1)[0]
        raise RuntimeError(f"Draft release '{SESSION_RELEASE_TAG}' not found on {repo}")

    if not rel_id or not upload_base:
        rel_id, upload_base = _resolve_relay_release()
    cmd_asset_name = f"cmd-{run_id}-{req_id}.json"
    cmd_body = json.dumps(
        {"method": method, "path": path, "payload": payload, "timeout": timeout},
        ensure_ascii=False,
    ).encode("utf-8")
    try:
        _gh_json(
            "POST",
            f"{upload_base}?name={urllib.parse.quote(cmd_asset_name)}",
            gh_token,
            body=cmd_body,
            content_type="application/json",
        )
    except urllib.error.HTTPError as post_err:
        if post_err.code == 404:
            rel_id, upload_base = _resolve_relay_release()
            _gh_json(
                "POST",
                f"{upload_base}?name={urllib.parse.quote(cmd_asset_name)}",
                gh_token,
                body=cmd_body,
                content_type="application/json",
            )
        else:
            raise

    resp_prefix = f"resp-{run_id}-{req_id}."
    assets_url = f"https://api.github.com/repos/{repo}/releases/{rel_id}/assets?per_page=100"
    etag: str | None = None
    deadline = time.time() + timeout + 30
    while time.time() < deadline:
        time.sleep(1.5)
        status, data, etag = _gh_json_conditional("GET", assets_url, gh_token, etag=etag)
        if status == 304:
            continue
        assets = data or []
        hit = next((a for a in assets if str(a.get("name") or "").startswith(resp_prefix)), None)
        if hit:
            dl_req = urllib.request.Request(
                hit["url"],
                headers={
                    "Authorization": f"Bearer {gh_token}",
                    "Accept": "application/octet-stream",
                    "User-Agent": UA,
                },
            )
            opener = urllib.request.build_opener(_NoAuthRedirect())
            try:
                with opener.open(dl_req, timeout=60) as dl_resp:
                    raw = dl_resp.read()
            finally:
                try:
                    _gh_json("DELETE", f"https://api.github.com/repos/{repo}/releases/assets/{hit['id']}", gh_token)
                except Exception:
                    pass
            ct = "image/png" if str(hit["name"]).endswith(".png") else "application/json"
            return raw, ct
    raise TimeoutError(f"Timed out waiting for relay response {resp_prefix}* on {repo}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Control ci-worker Warm DevBox Pool & live-desktop sessions.")
    parser.add_argument("--repo", required=True, help="Target repo (owner/repo)")
    parser.add_argument("--run-id", default="", help="GitHub Actions run ID (optional for pool-list / auto acquire)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # Pool management commands
    p_plist = sub.add_parser("pool-list", help="List all alive workers in the Warm DevBox Pool")
    p_plist.add_argument("--os", dest="os_mode", default="", choices=["", "linux", "windows"])
    p_plist.add_argument("--desktop", default="", choices=["", "true", "false"])
    p_plist.add_argument("--state", default="", choices=["", "idle", "leased", "draining"])

    p_acq = sub.add_parser("acquire", help="Atomically acquire a lease on an idle worker")
    p_acq.add_argument("--owner", required=True, help="Lease owner identifier (e.g. agent/task ID)")
    p_acq.add_argument("--ttl", type=int, default=1800, help="Lease TTL in seconds (default 1800)")
    p_acq.add_argument("--os", dest="os_mode", default="", choices=["", "linux", "windows"])
    p_acq.add_argument("--desktop", default="", choices=["", "true", "false"])

    p_rel = sub.add_parser("release", help="Release worker lease, clean source preserving target/, return to idle")
    p_rel.add_argument("--owner", default="")
    p_rel.add_argument("--force", action="store_true")
    p_rel.add_argument("--no-clean", action="store_true")

    p_idle = sub.add_parser("set-idle-timeout", help="Adjust worker idle auto-shutdown timeout")
    p_idle.add_argument("--minutes", type=int, required=True)

    # Session & status
    p_wait = sub.add_parser("wait", help="Wait until a session handshake is ready")
    p_wait.add_argument("--timeout", type=int, default=180)

    sub.add_parser("status", help="Query session status, pool state, screens, and running apps")

    # Exec primitives
    p_exec = sub.add_parser("exec", help="Execute a command inside the hot runner workspace")
    p_exec.add_argument("command", help="Command to run (bash on Linux, PowerShell on Windows)")
    p_exec.add_argument("--timeout", type=int, default=180)
    p_exec.add_argument("--cwd", default="")
    p_exec.add_argument("--max-bytes", type=int, default=32768)
    p_exec.add_argument("--offset", type=int, default=None)

    p_ekill = sub.add_parser("exec-kill", help="Kill an active running exec process")
    p_ekill.add_argument("--exec-id", default="")

    p_epage = sub.add_parser("exec-page", help="Paginate stored output of a completed exec")
    p_epage.add_argument("--exec-id", required=True)
    p_epage.add_argument("--stream", default="stdout", choices=["stdout", "stderr"])
    p_epage.add_argument("--offset", type=int, default=0)
    p_epage.add_argument("--limit", type=int, default=32768)

    # Sync primitives
    p_sync = sub.add_parser("sync", help="Workspace git sync (git_ref | apply_patch | merge_main | status)")
    p_sync.add_argument("action", choices=["git_ref", "apply_patch", "merge_main", "status"])
    p_sync.add_argument("--ref", default="")
    p_sync.add_argument("--base-ref", default="main")
    p_sync.add_argument("--patch-file", default="")
    p_sync.add_argument("--check-only", action="store_true")

    p_gsync = sub.add_parser("git-sync", help="Legacy alias: fetch and checkout a new ref/SHA")
    p_gsync.add_argument("--ref", required=True)

    # FS primitives
    p_fs = sub.add_parser("fs", help="Workspace-confined file operations (read | write | list | delete | artifact)")
    p_fs.add_argument("action", choices=["read", "write", "list", "delete", "artifact"])
    p_fs.add_argument("--path", default="")
    p_fs.add_argument("--file", dest="local_file", default="", help="Local file path for write input or artifact output")
    p_fs.add_argument("--content", default="")

    # Desktop primitives (cross-platform Linux + Windows)
    p_shot = sub.add_parser("screenshot", help="Capture a live desktop/display/window PNG screenshot")
    p_shot.add_argument("-o", "--out", required=True, help="Output PNG path")
    p_shot.add_argument("--mode", default="desktop", help="desktop | display1 | display2 | window")
    p_shot.add_argument("--hwnd", default=None)

    p_uia = sub.add_parser("uia", help="Dump Windows UI Automation control tree for a window")
    p_uia.add_argument("--hwnd", type=int, default=None)
    p_uia.add_argument("--max-depth", type=int, default=5)
    p_uia.add_argument("--max-nodes", type=int, default=200)

    p_burst = sub.add_parser("burst-shot", help="Capture a rapid sequence of PNG frames into a directory")
    p_burst.add_argument("-o", "--out-dir", required=True, help="Directory to write frame_XX.png files")
    p_burst.add_argument("--mode", default="desktop", help="desktop | display1 | display2 | window")
    p_burst.add_argument("--hwnd", default=None)
    p_burst.add_argument("--count", type=int, default=5)
    p_burst.add_argument("--interval-ms", type=int, default=250)

    p_win = sub.add_parser("window", help="Inspect or manipulate desktop windows (Linux & Windows)")
    p_win.add_argument("action", choices=["list", "focus", "maximize", "restore", "minimize", "move", "close"])
    p_win.add_argument("--hwnd", default="0")
    p_win.add_argument("--x", type=int, default=0)
    p_win.add_argument("--y", type=int, default=0)
    p_win.add_argument("--width", type=int, default=0)
    p_win.add_argument("--height", type=int, default=0)

    p_in = sub.add_parser("input", help="Send mouse or keyboard input (Linux & Windows)")
    p_in.add_argument("action", choices=["move", "click", "double_click", "right_click", "drag", "wheel", "keys"])
    p_in.add_argument("--x", type=int, default=0)
    p_in.add_argument("--y", type=int, default=0)
    p_in.add_argument("--to-x", type=int, default=None)
    p_in.add_argument("--to-y", type=int, default=None)
    p_in.add_argument("--delta", type=int, default=0)
    p_in.add_argument("--keys", default="")
    p_in.add_argument("--key-combo", default="")

    p_app = sub.add_parser("app", help="Start, inspect logs, or stop a managed GUI app")
    p_app.add_argument("action", choices=["start", "logs", "stop"])
    p_app.add_argument("--app-id", default="")
    p_app.add_argument("--cmd", dest="app_cmd", default="")
    p_app.add_argument("--cwd", default="")

    sub.add_parser("shutdown", help="Cleanly terminate the live-devbox session")

    args = parser.parse_args(argv)
    repo_name = args.repo.split("/", 1)[-1].strip().lower()
    if repo_name == "ci-worker" or repo_name.startswith("ci-worker-"):
        print(
            f"Error: --repo must be the target repository (e.g. DuntingProject/dunting), "
            f"not the ci-worker proxy repository ({args.repo}).",
            file=sys.stderr,
        )
        return 2
    gh_token = load_gh_token()

    if args.cmd == "pool-list":
        sessions = list_pool_sessions(args.repo, gh_token)
        filtered = []
        for s in sessions:
            caps = s.get("capabilities") or {}
            if args.os_mode and caps.get("os") != args.os_mode:
                continue
            if args.desktop != "":
                want_desktop = args.desktop == "true"
                if bool(caps.get("desktop")) != want_desktop:
                    continue
            if args.state and s.get("pool_state") != args.state:
                continue
            filtered.append(
                {
                    "run_id": s.get("run_id"),
                    "session_id": s.get("session_id"),
                    "pool_state": s.get("pool_state", "idle"),
                    "capabilities": caps,
                    "lease_owner": s.get("lease_owner", ""),
                    "lease_expires_at": s.get("lease_expires_at", 0),
                    "max_duration_reached": bool(s.get("max_duration_reached", False)),
                    "created_at": s.get("created_at"),
                }
            )
        print(json.dumps({"ok": True, "count": len(filtered), "workers": filtered}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "acquire":
        req_caps: dict = {}
        if args.os_mode:
            req_caps["os"] = args.os_mode
        if args.desktop != "":
            req_caps["desktop"] = args.desktop == "true"
        payload = {"owner": args.owner, "lease_ttl_sec": args.ttl, "capabilities": req_caps}
        candidates = []
        if args.run_id:
            hs = fetch_handshake(args.repo, args.run_id, gh_token)
            if hs:
                candidates.append(hs)
        else:
            for s in list_pool_sessions(args.repo, gh_token):
                if s.get("pool_state", "idle") == "idle" and not s.get("max_duration_reached"):
                    caps = s.get("capabilities") or {}
                    if args.os_mode and caps.get("os") != args.os_mode:
                        continue
                    if args.desktop != "" and bool(caps.get("desktop")) != (args.desktop == "true"):
                        continue
                    candidates.append(s)
        for hs in candidates:
            raw, _ = call_bridge(hs, "POST", "/pool/acquire", repo=args.repo, gh_token=gh_token, payload=payload)
            res = json.loads(raw.decode("utf-8"))
            if res.get("ok"):
                res["run_id"] = hs.get("run_id")
                print(json.dumps(res, ensure_ascii=False))
                return 0
        print(json.dumps({"ok": False, "error": "No matching idle worker available to acquire."}))
        return 1

    if not args.run_id:
        raise ValueError("--run-id is required for this subcommand.")

    if args.cmd == "wait":
        hs = wait_for_handshake(args.repo, args.run_id, gh_token, timeout_sec=args.timeout)
        print(
            json.dumps(
                {
                    "ok": True,
                    "session_id": hs["session_id"],
                    "run_id": hs["run_id"],
                    "sha": hs.get("sha"),
                    "pool_state": hs.get("pool_state", "idle"),
                    "capabilities": hs.get("capabilities", {}),
                }
            )
        )
        return 0

    hs = fetch_handshake(args.repo, args.run_id, gh_token)
    if not hs:
        raise RuntimeError(f"Session handshake session-{args.run_id}.json not found on {args.repo}")

    if args.cmd == "status":
        raw, _ = call_bridge(hs, "GET", "/status", repo=args.repo, gh_token=gh_token)
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "release":
        raw, _ = call_bridge(
            hs,
            "POST",
            "/pool/release",
            repo=args.repo,
            gh_token=gh_token,
            payload={"owner": args.owner, "force": args.force, "clean": not args.no_clean},
        )
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "set-idle-timeout":
        raw, _ = call_bridge(
            hs,
            "POST",
            "/pool/set-idle-timeout",
            repo=args.repo,
            gh_token=gh_token,
            payload={"idle_timeout_minutes": args.minutes},
        )
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "exec":
        payload = {
            "cmd": args.command,
            "timeout_sec": args.timeout,
            "cwd": args.cwd,
            "max_bytes": args.max_bytes,
        }
        if args.offset is not None:
            payload["offset"] = args.offset
        raw, _ = call_bridge(
            hs,
            "POST",
            "/exec",
            repo=args.repo,
            gh_token=gh_token,
            payload=payload,
            timeout=args.timeout + 30,
        )
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "exec-kill":
        raw, _ = call_bridge(
            hs, "POST", "/exec/kill", repo=args.repo, gh_token=gh_token, payload={"exec_id": args.exec_id}
        )
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "exec-page":
        params = urllib.parse.urlencode(
            {"exec_id": args.exec_id, "stream": args.stream, "offset": args.offset, "limit": args.limit}
        )
        raw, _ = call_bridge(hs, "GET", f"/exec/output?{params}", repo=args.repo, gh_token=gh_token)
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "sync":
        payload = {"action": args.action, "ref": args.ref, "base_ref": args.base_ref, "check_only": args.check_only}
        if args.patch_file:
            with open(args.patch_file, "rb") as fh:
                payload["patch_b64"] = base64.b64encode(fh.read()).decode("ascii")
        raw, _ = call_bridge(hs, "POST", "/sync", repo=args.repo, gh_token=gh_token, payload=payload)
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "git-sync":
        raw, _ = call_bridge(hs, "POST", "/git-sync", repo=args.repo, gh_token=gh_token, payload={"ref": args.ref})
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "fs":
        payload = {"action": args.action, "path": args.path}
        if args.action == "write":
            if args.local_file:
                with open(args.local_file, "rb") as fh:
                    payload["content_b64"] = base64.b64encode(fh.read()).decode("ascii")
            else:
                payload["content"] = args.content
        raw, _ = call_bridge(hs, "POST", "/fs", repo=args.repo, gh_token=gh_token, payload=payload)
        if args.action == "artifact" and args.local_file:
            res = json.loads(raw.decode("utf-8"))
            if res.get("ok") and res.get("content_b64"):
                with open(args.local_file, "wb") as fh:
                    fh.write(base64.b64decode(res["content_b64"]))
                res.pop("content_b64", None)
                res["saved_to"] = args.local_file
            print(json.dumps(res, ensure_ascii=False))
            return 0
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "screenshot":
        params = {"mode": args.mode}
        if args.hwnd is not None:
            params["hwnd"] = str(args.hwnd)
        raw, _ = call_bridge(
            hs, "GET", f"/screenshot?{urllib.parse.urlencode(params)}", repo=args.repo, gh_token=gh_token
        )
        with open(args.out, "wb") as fh:
            fh.write(raw)
        print(json.dumps({"ok": True, "out": args.out, "bytes": len(raw)}))
        return 0

    if args.cmd == "uia":
        params = {"max_depth": str(args.max_depth), "max_nodes": str(args.max_nodes)}
        if args.hwnd is not None:
            params["hwnd"] = str(args.hwnd)
        raw, _ = call_bridge(hs, "GET", f"/uia?{urllib.parse.urlencode(params)}", repo=args.repo, gh_token=gh_token)
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "burst-shot":
        raw, _ = call_bridge(
            hs,
            "POST",
            "/burst-shot",
            repo=args.repo,
            gh_token=gh_token,
            payload={
                "mode": args.mode,
                "hwnd": args.hwnd,
                "count": args.count,
                "interval_ms": args.interval_ms,
            },
            timeout=180,
        )
        res = json.loads(raw.decode("utf-8"))
        os.makedirs(args.out_dir, exist_ok=True)
        summary = []
        for f in res.get("frames") or []:
            idx = f["index"]
            out_path = os.path.join(args.out_dir, f"frame_{idx:02d}.png")
            with open(out_path, "wb") as fh:
                fh.write(base64.b64decode(f["png_b64"]))
            summary.append(
                {"index": idx, "path": out_path, "bytes": f["bytes"], "changed_from_prev": f["changed_from_prev"]}
            )
        print(json.dumps({"ok": True, "count": len(summary), "frames": summary}, ensure_ascii=False))
        return 0

    if args.cmd == "window":
        raw, _ = call_bridge(
            hs,
            "POST",
            "/window",
            repo=args.repo,
            gh_token=gh_token,
            payload={
                "action": args.action,
                "hwnd": args.hwnd,
                "x": args.x,
                "y": args.y,
                "width": args.width,
                "height": args.height,
            },
        )
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "input":
        payload = {
            "action": args.action,
            "x": args.x,
            "y": args.y,
            "delta": args.delta,
            "keys": args.keys,
            "key_combo": args.key_combo,
        }
        if args.to_x is not None:
            payload["to_x"] = args.to_x
        if args.to_y is not None:
            payload["to_y"] = args.to_y
        raw, _ = call_bridge(hs, "POST", "/input", repo=args.repo, gh_token=gh_token, payload=payload)
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "app":
        raw, _ = call_bridge(
            hs,
            "POST",
            "/app",
            repo=args.repo,
            gh_token=gh_token,
            payload={
                "action": args.action,
                "app_id": args.app_id,
                "cmd": args.app_cmd,
                "cwd": args.cwd,
            },
        )
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "shutdown":
        raw, _ = call_bridge(hs, "POST", "/shutdown", repo=args.repo, gh_token=gh_token, payload={})
        print(raw.decode("utf-8"))
        return 0

    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
