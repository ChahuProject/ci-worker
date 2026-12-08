#!/usr/bin/env python3
"""Zero-dependency CLI client for driving a running ci-worker live-desktop session.

Discovers the ephemeral session handshake from TARGET_REPO's private draft release
(`ci-live-sessions`) using GH_TOKEN / ~/.config/gh_token, then talks directly to
the live Windows runner bridge over HTTPS.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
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


def fetch_handshake(repo: str, run_id: str, token: str) -> dict | None:
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/releases?per_page=30",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": UA,
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        releases = json.loads(resp.read().decode("utf-8"))
    target_name = f"session-{run_id}.json"
    for rel in releases:
        if rel.get("tag_name") == SESSION_RELEASE_TAG and rel.get("draft"):
            for asset in rel.get("assets") or []:
                if asset.get("name") == target_name:
                    dl_req = urllib.request.Request(
                        asset["url"],
                        headers={
                            "Authorization": f"Bearer {token}",
                            "Accept": "application/octet-stream",
                            "User-Agent": UA,
                        },
                    )
                    opener = urllib.request.build_opener(_NoAuthRedirect())
                    with opener.open(dl_req, timeout=20) as dl_resp:
                        return json.loads(dl_resp.read().decode("utf-8"))
    return None


def wait_for_handshake(repo: str, run_id: str, token: str, timeout_sec: int = 180) -> dict:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        hs = fetch_handshake(repo, run_id, token)
        if hs:
            return hs
        time.sleep(4)
    raise TimeoutError(f"Timed out waiting for session-{run_id}.json on {repo}")


import secrets


def _gh_json(method: str, url: str, token: str, *, body: bytes | None = None, content_type: str = "application/json") -> dict | list | None:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": UA,
    }
    if body is not None:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
        return json.loads(raw.decode("utf-8")) if raw else None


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
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read(), resp.headers.get("Content-Type", "")

    # github-relay transport via TARGET_REPO's private draft release `ci-live-sessions`
    run_id = str(handshake["run_id"])
    req_id = f"{int(time.time() * 1000)}-{secrets.token_hex(3)}"
    releases = _gh_json("GET", f"https://api.github.com/repos/{repo}/releases?per_page=30", gh_token) or []
    rel = next((r for r in releases if r.get("tag_name") == SESSION_RELEASE_TAG and r.get("draft")), None)
    if not rel:
        raise RuntimeError(f"Draft release '{SESSION_RELEASE_TAG}' not found on {repo}")
    rel_id = rel["id"]
    upload_base = str(rel["upload_url"]).split("{", 1)[0]
    cmd_asset_name = f"cmd-{run_id}-{req_id}.json"
    cmd_body = json.dumps(
        {"method": method, "path": path, "payload": payload, "timeout": timeout},
        ensure_ascii=False,
    ).encode("utf-8")
    _gh_json(
        "POST",
        f"{upload_base}?name={urllib.parse.quote(cmd_asset_name)}",
        gh_token,
        body=cmd_body,
        content_type="application/json",
    )

    resp_prefix = f"resp-{run_id}-{req_id}."
    deadline = time.time() + timeout + 30
    while time.time() < deadline:
        time.sleep(1.5)
        assets = _gh_json(
            "GET",
            f"https://api.github.com/repos/{repo}/releases/{rel_id}/assets?per_page=100",
            gh_token,
        ) or []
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
    parser = argparse.ArgumentParser(description="Control a running ci-worker live-desktop session.")
    parser.add_argument("--repo", required=True, help="Target private repo (owner/repo)")
    parser.add_argument("--run-id", required=True, help="GitHub Actions run ID of live-desktop.yml")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_wait = sub.add_parser("wait", help="Wait until the live-desktop session handshake is ready")
    p_wait.add_argument("--timeout", type=int, default=180)

    sub.add_parser("status", help="Query session status, screens, and running apps")

    p_shot = sub.add_parser("screenshot", help="Capture a live desktop/display/window PNG screenshot")
    p_shot.add_argument("-o", "--out", required=True, help="Output PNG path")
    p_shot.add_argument("--mode", default="desktop", help="desktop | display1 | display2 | window")
    p_shot.add_argument("--hwnd", type=int, default=None)

    p_uia = sub.add_parser("uia", help="Dump Windows UI Automation control tree for a window")
    p_uia.add_argument("--hwnd", type=int, default=None)
    p_uia.add_argument("--max-depth", type=int, default=5)
    p_uia.add_argument("--max-nodes", type=int, default=200)

    p_burst = sub.add_parser("burst-shot", help="Capture a rapid sequence of PNG frames into a directory")
    p_burst.add_argument("-o", "--out-dir", required=True, help="Directory to write frame_XX.png files")
    p_burst.add_argument("--mode", default="desktop", help="desktop | display1 | display2 | window")
    p_burst.add_argument("--hwnd", type=int, default=None)
    p_burst.add_argument("--count", type=int, default=5)
    p_burst.add_argument("--interval-ms", type=int, default=250)

    p_win = sub.add_parser("window", help="Inspect or manipulate real Win32 windows")
    p_win.add_argument("action", choices=["list", "focus", "maximize", "restore", "minimize", "move", "close"])
    p_win.add_argument("--hwnd", type=int, default=0)
    p_win.add_argument("--x", type=int, default=0)
    p_win.add_argument("--y", type=int, default=0)
    p_win.add_argument("--width", type=int, default=0)
    p_win.add_argument("--height", type=int, default=0)

    p_in = sub.add_parser("input", help="Send mouse or keyboard input")
    p_in.add_argument("action", choices=["move", "click", "double_click", "right_click", "wheel", "keys"])
    p_in.add_argument("--x", type=int, default=0)
    p_in.add_argument("--y", type=int, default=0)
    p_in.add_argument("--delta", type=int, default=0)
    p_in.add_argument("--keys", default="")

    p_app = sub.add_parser("app", help="Start, inspect logs, or stop a managed GUI app")
    p_app.add_argument("action", choices=["start", "logs", "stop"])
    p_app.add_argument("--app-id", default="")
    p_app.add_argument("--cmd", dest="app_cmd", default="")
    p_app.add_argument("--cwd", default="")

    p_exec = sub.add_parser("exec", help="Execute a command inside the hot runner workspace")
    p_exec.add_argument("command", help="PowerShell command to run")
    p_exec.add_argument("--timeout", type=int, default=180)

    p_sync = sub.add_parser("git-sync", help="Fetch and checkout a new ref/SHA inside the hot workspace")
    p_sync.add_argument("--ref", required=True)

    sub.add_parser("shutdown", help="Cleanly terminate the live-desktop session")

    args = parser.parse_args(argv)
    gh_token = load_gh_token()

    if args.cmd == "wait":
        hs = wait_for_handshake(args.repo, args.run_id, gh_token, timeout_sec=args.timeout)
        print(json.dumps({"ok": True, "session_id": hs["session_id"], "run_id": hs["run_id"], "sha": hs.get("sha")}))
        return 0

    hs = fetch_handshake(args.repo, args.run_id, gh_token)
    if not hs:
        raise RuntimeError(f"Session handshake session-{args.run_id}.json not found on {args.repo}")

    if args.cmd == "status":
        raw, _ = call_bridge(hs, "GET", "/status", repo=args.repo, gh_token=gh_token)
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "screenshot":
        params = {"mode": args.mode}
        if args.hwnd is not None:
            params["hwnd"] = str(args.hwnd)
        raw, _ = call_bridge(hs, "GET", f"/screenshot?{urllib.parse.urlencode(params)}", repo=args.repo, gh_token=gh_token)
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
            summary.append({"index": idx, "path": out_path, "bytes": f["bytes"], "changed_from_prev": f["changed_from_prev"]})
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
        raw, _ = call_bridge(
            hs,
            "POST",
            "/input",
            repo=args.repo,
            gh_token=gh_token,
            payload={
                "action": args.action,
                "x": args.x,
                "y": args.y,
                "delta": args.delta,
                "keys": args.keys,
            },
        )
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

    if args.cmd == "exec":
        raw, _ = call_bridge(
            hs,
            "POST",
            "/exec",
            repo=args.repo,
            gh_token=gh_token,
            payload={"cmd": args.command, "timeout_sec": args.timeout},
            timeout=args.timeout + 30,
        )
        print(raw.decode("utf-8"))
        return 0

    if args.cmd == "git-sync":
        raw, _ = call_bridge(hs, "POST", "/git-sync", repo=args.repo, gh_token=gh_token, payload={"ref": args.ref})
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
